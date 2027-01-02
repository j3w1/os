"""What remains of family P's tests (#403), mocked: the native Orca helpers, the CE relay courier, Pod's readiness
contract as data, the sandbox boundary of the remnant module and the provider processes the roles read.

A fake Orca keeps native state (terminals, Runs, relay requests, mailbox rows and receipts keyed by retry id), so
the tests can lose a reply after its effect, crash or stall a relay and have Orca refuse, and check that a message
lands at most once. OS no longer starts or messages a Pod objective; nothing leaves the process."""
import contextlib
import json
import shlex
import os
import pathlib
import stat
import time
import unittest
import uuid
from unittest.mock import patch

import support  # noqa: F401
import om_admin as adm
import om_admin_fam_pod as fam
import om_admin_store as st
import om_core
import om_hermes_broker as hb
from test_admin import AdminCase

POD_022 = pathlib.Path(__file__).resolve().parent / 'fixtures/pod-022'

RUN = 'run_00000000beef'
FAKE_KEY = 'sk-' + 'A' * 40
OWNER = {'login': 'j3w1', 'github_id': 1000001}
#: What the relay answers for ingress.get: the owner's latest Telegram message (no text, its digest).
MESSAGE = {'update_id': 900, 'message_id': 77, 'date': 1790000000, 'text_sha256': 'a' * 64, 'reply_to': None}


def ready(case, **policy):
    """Readiness: the store records setup and the accepted policy names the owner (host admin setup).
    The relay confirms the owner's latest Telegram message, so a request may name it as its source."""
    adm.POLICY.write_text(json.dumps({'owner': OWNER, **policy}))         # AdminCase points POLICY at its tmp
    case.store.update_state(lambda s: s.update(setup={'at': '2026-10-05T00:00:00+00:00', 'by': 'owner',
                                                      'journal': 'j-test', 'release': '4.0.0'}, mode='normal'))
    case.admin.refresh_policy()
    inner = case.admin.relay

    def relay(req):
        reply = inner(req)
        return {'ok': True, 'message': dict(MESSAGE)} if req.get('op') == 'ingress.get' else reply
    case.admin.relay = relay


def ok(result, rc=0):
    return rc, json.dumps({'id': 'r', 'ok': True, 'result': result, '_meta': {'runtimeId': 'rt-1'}}).encode(), b''


def err(code, message='refused', rc=1):
    return rc, json.dumps({'id': 'local', 'ok': False, 'error': {'code': code, 'message': message},
                           '_meta': {'runtimeId': None}}).encode(), b''


run_row = support.orca_run_row      # #358: the full run-list row shape


def opt(argv, name):
    return argv[argv.index(name) + 1] if name in argv else None


class FakeNative:
    """Orca 1.4 and Pod 0.7 as the start sees them, with switches for outages, lost replies and refusals."""

    def __init__(self, home):
        self.home = home
        self.calls = []
        self.timeouts = []
        self.bounded_reads = []
        self.terminals, self.runs, self.receipts, self.delivered, self.reports = [], [], {}, [], {}
        self.metadata = {}
        self.fail = {}             # command -> 'outage' | 'lost' | (rc, out, err), or a list of those, one per call
        self.hooks = {}            # command -> callable run before the command
        self.wait = {'satisfied': True, 'status': 'idle'}
        self.objective_reads = []
        self.run_id, self.objective_name = RUN, 'pod-fix-d8'   # what the next coordinator binds and records
        self.bind_after = 0        # run-list reads after a delivered prompt before the coordinator binds a Run
        self.pod_records = True    # Pod records the objective in that worktree when the Run binds
        self.unplaced = False      # ...as Pod 0.9 answers a non-owner when the coordinator binds no worktree
        self.pending = None
        self.launch_kind = 'terminal'
        # `pod config --json` as Pod 0.22.0 printed it live (tests/fixtures/pod-022/config.json), with these routes
        self.eligible = dict(json.loads((POD_022 / 'config.json').read_bytes()), enabled=[
            agent + '/' + model + '/' + effort for agent, model in (('claude', 'claude-opus-5-5'), ('codex', 'gpt-6.1-sol'))
            for effort in ('high', 'max')])
        self.n = 0
        # PES #122: CE's relay terminals, simulated. A terminal created with the relay command reads CE's request
        # and acts by relay_mode, exiting with om_hermes_relay's code: send (posts it under its own handle and pane,
        # 0), foreign (another sender posts under its subject, 0), silent (Orca refused every attempt, 11), refuse
        # (the relay refused before contacting Orca, 10), timeout (no answer: nothing landed yet, 4), crash (Python's
        # own exit 1), phantom (exit 0, yet nothing in Orca), running (still running, nothing posted yet). Orca's retry ids are global (4.3.31): a request id already used by another
        # sender or with other input is refused request_mismatch and posts nothing.
        self.relay_root = None
        self.relay_mode = 'send'
        # PES #138: Orca's active supervised workers (orchestration worker-list), and how its whole terminal list (no
        # --worktree) answers: None as Orca does, or 'outage', 'truncated', 'omitted' (another host left out).
        self.workers, self.full_list = [], None
        self.visual_layouts = None  # None builds Orca's per-worktree topology from the live rows; a list overrides it
        self.relay_argv, self.requests = [], {}
        self.mailbox, self.posted, self.seq = {}, [], 0
        self.retries, self.pending_requests = {}, set()   # retry id -> the message it posted; ids Orca holds pending
        self.doctor = {'version': '0.10.2', 'message_route': {
            'administrator_relay': 'available', 'conditional_send': 'unavailable', 'administrator_sender': 'unavailable',
            'relay_address': 'run:<run id>', 'relay_sender': "the administrator's own Orca terminal, bound to no Run"}}

    @staticmethod
    def key(argv):
        if argv[0] == 'omctl':
            return 'tasks add'
        if argv[0] == '/bin/sh' and argv[3] == 'om-pod':
            return 'pod ' + argv[5]
        if argv[0] == 'git':
            return 'git branches'
        if argv[1:] == ['status', '--json']:
            return 'status'
        return ' '.join(argv[1:3])

    def __call__(self, argv, props, env=None, *, stdin=None, timeout=60, kind='observe', cwd=None,
                 bounded_read=False):
        key = self.key(argv)
        self.calls.append((key, list(argv), kind, cwd))
        self.timeouts.append((key, timeout))
        self.bounded_reads.append((key, bounded_read))
        if key in self.hooks:
            self.hooks[key]()
        f = self.fail.get(key)
        if isinstance(f, list):
            f = f.pop(0) if f else None
        if f == 'outage':
            return err('runtime_unavailable', 'Orca is not running')
        if isinstance(f, tuple):
            return f
        out = getattr(self, key.replace(' ', '_').replace('-', '_'))(argv)
        if f == 'lost':
            return 1, b'', b'transport closed after the request'
        return out

    def writes(self):
        return [c[0] for c in self.calls if c[2] == 'task']

    def count(self, key):
        return sum(1 for c in self.calls if c[0] == key)

    def status(self, argv):
        return ok({'runtime': {'appVersion': '1.4.229', 'runtimeId': 'rt-1', 'reachable': True}})

    def tasks_add(self, argv):
        project, task = argv[3], argv[4]
        branch = opt(argv, '--branch') or opt(argv, '--branch-prefix') + '/' + task
        admin = self.home / 'dev' / project / '.git/worktrees' / task
        wt = self.home / 'worktrees' / project / task
        admin.mkdir(parents=True)
        wt.mkdir(parents=True)
        (wt / '.git').write_text('gitdir: ' + str(admin) + '\n')
        (admin / 'gitdir').write_text(str(wt / '.git') + '\n')
        (admin / 'HEAD').write_text('ref: refs/heads/' + branch + '\n')
        (admin / 'commondir').write_text('../..\n')
        return 0, b'', b''

    def git_branches(self, argv):
        return 0, b'', b''

    def pod_config(self, argv):
        return 0, json.dumps(self.eligible).encode(), b''

    def agent_launch(self, argv):
        route = {key: opt(argv, '--' + key) for key in ('agent', 'model', 'effort')}
        self.terminal_create(['orca', 'terminal', 'create', '--worktree', opt(argv, '--worktree'),
                              '--command', route['agent']])
        row = self.terminals[-1]
        row['agentIdentity'] = route['agent']
        result = {'outcome': {'kind': self.launch_kind, 'handle': row['handle'], 'paneKey': row['paneKey']},
                  'worktreeId': 'pod::' + row['worktreePath'],
                  'receipt': {'mode': self.launch_kind, 'preferred': 'terminal', 'reason': 'user_default',
                              'detail': 'Started the selected agent surface.'},
                  'operationId': '1790000000000-00000000000000000000000000000000'}
        if self.launch_kind == 'structured':
            self.terminals.remove(row)
        return ok(result)

    def repo_list(self, argv):
        return ok({'repos': [{'id': p.name, 'path': str(p)} for p in (self.home / 'dev').iterdir()]})

    def worktree_list(self, argv):
        project = opt(argv, '--repo').removeprefix('id:')
        rows = []
        root = self.home / 'worktrees' / project
        for wt in root.iterdir() if root.exists() else []:
            admin = self.home / 'dev' / project / '.git/worktrees' / wt.name
            if (admin / 'HEAD').is_file():
                rows.append({'id': wt.name, 'repoId': project, 'hostId': 'local', 'path': str(wt),
                             'branch': (admin / 'HEAD').read_text().strip().removeprefix('ref: ')})
        return ok({'worktrees': rows, 'totalCount': len(rows), 'truncated': False,
                   'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}})

    def worktree_set(self, argv):
        path = opt(argv, '--worktree').removeprefix('path:')
        if not pathlib.Path(path).is_dir():
            return err('selector_not_found', 'Worktree is not registered.')
        self.metadata[path] = {key: opt(argv, flag) for key, flag in (
            ('displayName', '--display-name'), ('comment', '--comment'),
            ('workspaceStatus', '--workspace-status'), ('issue', '--issue'))}
        return ok({'worktree': {'path': path, **self.metadata[path]}})

    def terminal_list(self, argv):
        # As Orca's list: a terminal that exited is left out; only its show still answers (D4329-02).
        where = (opt(argv, '--worktree') or '')[len('path:'):] or None
        if where is None and self.full_list == 'outage':
            return err('runtime_unavailable', 'Orca is not running')
        rows = [dict(t, preview='export OPENAI_API_KEY=' + FAKE_KEY) for t in self.terminals
                if (where is None or t['worktreePath'] == where) and not t.get('exited')]
        result = {'terminals': rows, 'totalCount': len(rows), 'truncated': False,
                  'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
        if where is None and self.full_list == 'truncated':
            result.update(truncated=True, totalCount=len(rows) + 1)
        if where is None and self.full_list == 'omitted':
            result['hostScope'] = {'hostIds': ['local'], 'omittedHostIds': ['laptop-1']}
        if '--include-visual-layouts' in argv and self.full_list != 'no-layouts':
            layouts = {}
            for row in rows:
                if not row.get('tabId'):
                    continue
                layout = layouts.setdefault(row['worktreePath'], {'worktreePath': row['worktreePath'],
                    'worktreeId': 'pod::' + row['worktreePath'],
                    'root': {'type': 'group', 'groupId': 'headless-terminals:' + row['worktreePath'], 'tabs': []}})
                tabs = layout['root']['tabs']
                tab = next((t for t in tabs if t['tabId'] == row['tabId']), None)
                pane = dict(type='terminal', **{k: row.get(k) for k in ('handle', 'tabId', 'leafId', 'connected')})
                if tab is None:
                    tabs.append({'tabId': row['tabId'], 'activeLeafId': row.get('leafId'), 'panes': pane})
                else:
                    tab['panes'] = {'type': 'pane-split', 'direction': 'vertical', 'first': tab['panes'], 'second': pane}
            result['visualLayouts'] = self.visual_layouts if self.visual_layouts is not None else list(layouts.values())
        return ok(result)

    def orchestration_worker_list(self, argv):
        if self.workers is None:
            return err('runtime_unavailable', 'Orca is not running')
        # #358: Orca's full record always carries its page (tests/fixtures/orca-orchestration-1.4.251.json).
        workers = [dict(w) for w in self.workers]
        return ok({'workers': workers, 'scope': {'source': 'all'}, 'truncated': False,
                   'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}, 'nextCursor': None,
                   'page': support.orca_worker_page(workers, limit=int(opt(argv, '--limit') or 100))})

    def terminal_create(self, argv):
        self.n += 1
        row = {'handle': 'term_' + str(self.n), 'title': opt(argv, '--title'), 'connected': True, 'writable': True,
               'incarnationId': 'incarnation-' + str(self.n), 'tabId': 'tab-' + str(self.n), 'leafId': 'pane-' + str(self.n),
               'paneKey': 'tab-' + str(self.n) + ':pane-' + str(self.n),
               'worktreePath': opt(argv, '--worktree')[len('path:'):], 'command': opt(argv, '--command')}
        self.terminals.append(row)
        command = row['command'] or ''
        import om_coordinator_launch
        flags = shlex.split(command)
        if flags[:len(om_coordinator_launch.COMMAND)] == list(om_coordinator_launch.COMMAND):
            flags = flags[len(om_coordinator_launch.COMMAND):]
        if flags and flags[0] in ('codex', 'claude'):
            row['agentIdentity'] = flags[0]
            row['model'] = opt(flags, '--model')
            row['effort'] = next((part.partition('=')[2].strip('"') for part in flags
                                  if part.startswith('model_reasoning_effort=')), opt(flags, '--effort'))
            row['session'] = opt(flags, '--session-id') or str(uuid.uuid5(fam.NAMESPACE, row['handle']))
            if row['model'] is None:
                # A legacy admitted argv keeps no requested model. Its fake native UI has its own defaults.
                row['native_default_route'] = {'model': 'gpt-6.1-sol', 'effort': 'max'}
            dotgit = pathlib.Path(row['worktreePath']) / '.git'
            if dotgit.is_file():
                admin = pathlib.Path(dotgit.read_text().strip()[8:])
                row.update(branch=(admin / 'HEAD').read_text().strip().removeprefix('ref: '), executionHostId='local')
        if command.startswith(fam.RELAY_COMMAND):
            self.relay(row, command[len(fam.RELAY_COMMAND):])
        return ok({'terminal': {'handle': row['handle'], 'title': row['title'], 'paneKey': row['paneKey'],
                                'incarnationId': row['incarnationId']}})

    def terminal_rename(self, argv):
        row = next(row for row in self.terminals if row['handle'] == opt(argv, '--terminal'))
        row['title'] = opt(argv, '--title')
        return ok({'terminal': {'handle': row['handle'], 'title': row['title']}})

    def relay(self, row, op):
        """What the relay command does inside its own pane: it reads CE's request and sends only that, under the
        pane's own identity (om_hermes_relay.argv_of: never --from). A revoked request is refused, and the relay's
        own account in the owner's cache says why. As in Orca, the running command replaces the pane's title."""
        row['title'] = 'exec'
        path = self.relay_root / (op + '.json')
        if not path.exists():
            row.update(exited=True, connected=False, exit_code=10)
            self.account(op, {'status': 'refused', 'code': 'relay_request_unreadable'})
            return
        request = self.requests[op] = json.loads(path.read_text())
        self.relay_argv.append(relay_cmd.argv_of(request))
        row['exited'] = self.relay_mode != 'running'
        row['connected'] = self.relay_mode == 'running'
        row['exit_code'] = {'send': 0, 'foreign': 0, 'silent': 11, 'refuse': 10, 'timeout': 4, 'crash': 1,
                            'phantom': 0}.get(self.relay_mode)
        if self.relay_mode == 'send':
            if self.post(request, row['handle'], row['paneKey']) is None:
                row['exit_code'] = 4                  # request_mismatch: an earlier send of this id reached Orca
        elif self.relay_mode == 'foreign':
            self.post(request, 'term_other', 'tab-other:pane-other')
        elif self.relay_mode == 'silent':
            self.account(op, {'status': 'refused_by_orca', 'answer': {'ok': False, 'error': {'code': 'run_not_found'}}})
        elif self.relay_mode == 'refuse':
            self.account(op, {'status': 'refused', 'code': 'relay_identity_missing'})

    def account(self, op, value):
        folder = self.home / '.cache/om/hermes-relay'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (op + '.json')).write_text(json.dumps(dict(value, v=1, op=op)))

    def post(self, request, handle, pane):
        """Orca's send: once per retry id, ever. The same sender and input replays (no new row); anyone else is
        refused request_mismatch. None when nothing was posted."""
        rid = request.get('retry_request')
        if rid in self.retries:
            first = self.retries[rid]
            return first if (first['from_handle'], first['body']) == (handle, request['body']) else None
        self.seq += 1
        message = {'id': 'msg_' + str(self.seq), 'from_handle': handle, 'to_handle': request['to'],
                   'run_id': request['to'][len('run:'):], 'subject': request['subject'], 'body': request['body'],
                   'read': 0, 'sender_pane_key': pane, 'sequence': self.seq, 'retry_request': request['retry_request']}
        self.mailbox.setdefault(request['to'], []).append(message)
        self.posted.append(message)
        if rid:
            self.retries[rid] = message
        return message

    def terminal_show(self, argv):
        row = next((t for t in self.terminals if t['handle'] == opt(argv, '--terminal')), None)
        if row is None:
            return err('terminal_handle_stale', 'that handle belongs to no live terminal')
        shown = {key: row.get(key) for key in ('handle', 'title', 'connected', 'incarnationId', 'worktreePath', 'tabId',
                                               'leafId', 'branch', 'executionHostId', 'agentIdentity', 'writable')}
        if row.get('exited'):
            shown['exitCause'] = ({'kind': 'exited', 'exitCode': row['exit_code']} if row.get('exit_code') is not None
                                  else {'kind': 'signal'})
        return ok({'terminal': shown})

    def terminal_read(self, argv):
        row = next(t for t in self.terminals if t['handle'] == opt(argv, '--terminal'))
        display = row.get('native_default_route') or row
        rows = (['Mocked conversation.', '─' * 20, '❯', '─' * 20, 'Lead']
                if row.get('agentIdentity') == 'claude' else
                ['Mocked conversation.', '', '\u203a Ask Codex to do anything', '',
                 '  ' + display['model'] + ' ' + display['effort'] + ' \u00b7 ' + row['session'], '  ? for shortcuts'])
        return ok({'terminal': {'handle': row['handle'], 'source': 'screen', 'limited': False, 'truncated': True,
            'tail': rows, 'returnedLineCount': len(rows),
            'tailRows': [{'wrapped': False, 'trailingSpaces': 0} for _ in rows]}})

    def orchestration_inbox(self, argv):
        rows = self.mailbox.get(opt(argv, '--terminal'), [])[:int(opt(argv, '--limit'))]
        return ok({'messages': [dict(r) for r in rows], 'count': len(rows)})

    def pod_doctor(self, argv):
        return (0, json.dumps(self.doctor).encode(), b'') if self.doctor is not None else (1, b'', b'pod: not found')

    def terminal_close(self, argv):
        """One pane, or with --tab every pane of its tab, as Orca's own help says."""
        handle = opt(argv, '--terminal')
        tab = next((t.get('tabId') for t in self.terminals if t['handle'] == handle), None)
        self.terminals[:] = [t for t in self.terminals if t['handle'] != handle
                             and not ('--tab' in argv and tab is not None and t.get('tabId') == tab)]
        return ok({'closed': {'handle': handle}})

    def terminal_wait(self, argv):
        if opt(argv, '--for') == 'exit':
            row = next((t for t in self.terminals if t['handle'] == opt(argv, '--terminal')), None)
            if row is None:
                return err('terminal_handle_stale', 'that handle belongs to no live terminal')
            done = bool(row.get('exited'))
            return ok({'wait': {'handle': row['handle'], 'condition': 'exit', 'satisfied': done,
                                'status': 'exited' if done else 'running',
                                **({'exitCode': row.get('exit_code')} if done else {})}}, rc=0 if done else 1)
        wait = dict(self.wait, handle=opt(argv, '--terminal'), condition='tui-idle')
        return ok({'wait': wait}, rc=0 if wait.get('satisfied') else 1)

    def terminal_send(self, argv):
        handle, text, rid = opt(argv, '--terminal'), opt(argv, '--text'), opt(argv, '--retry-request')
        if rid in self.receipts:
            return self.receipts[rid]          # Orca replays the recorded receipt: nothing is typed again
        self.delivered.append((handle, text, rid))
        self.receipts[rid] = ok({'send': {'accepted': True, 'handle': handle, 'bytesWritten': len(text),
                                          'prompt': {'requestId': rid, 'stages': ['input_accepted', 'turn_started'],
                                                     'provider': 'claude', 'observation': 'turn_started'}}})
        if text.startswith(('/pod ', '$pod ')):
            self.pending = [handle, self.bind_after]
        return self.receipts[rid]

    def orchestration_run_list(self, argv):
        if self.pending:
            if self.pending[1] <= 0:
                handle = self.pending[0]
                self.runs.append({'id': self.run_id, 'objective': 'Fix D8', 'coordinator_handle': handle, 'consumer_generation': 0,
                                  'created_at': '2026-10-03T14:00:00Z'})
                if self.pod_records:
                    self.record_unplaced_pod() if self.unplaced else self.record_pod(handle)
                self.pending = None
            else:
                self.pending[1] -= 1
        # #358: every full-record row names its coordinator (null when unbound) and its legacy flag.
        return ok({'runs': [run_row(row) for row in reversed(self.runs)], 'nextCursor': None})

    def record_pod(self, handle):
        where = next(t['worktreePath'] for t in self.terminals if t['handle'] == handle)
        self.reports[self.run_id] = {'schema': 'pod-cli/v4', 'status': 'observed', 'run': self.run_id,
                             'objective': self.objective_name, 'selected_worktree': {'path': where}, 'blocker': None,
                             'next_safe_action': 'wait for the exact outstanding assignment result',
                             'preferences': {'path': '/home/j3w1/.config/pod/config.yaml'}}

    def record_unplaced_pod(self, closed=False):
        """Pod 0.9's answer to CE, a non-owner reader, as observed live: no checkpoint worktree when the
        coordinator binds none, and its owner-handoff blocker in place of the objective's own. A closed one lists
        its (settled) assignments and no retained terminal, as Pod's status always does (A115)."""
        self.reports[self.run_id] = {'schema': 'pod-cli/v5', 'status': 'observed', 'run': self.run_id,
                             'objective': self.objective_name, 'selected_worktree': None, 'blocker': 'handoff_unavailable',
                             'owner_handoff': {'status': 'handoff_unavailable',
                                               'condition': 'objective_closed' if closed else 'caller_not_live'},
                             'obligations': {'closure': {'report': {'status': 'closed'}, 'revision': 1, 'seq': 3}
                                             if closed else None},
                             'next_safe_action': 'Continue from the original pane, or start a successor objective.'}
        if closed:
            self.reports[self.run_id].update(assignments={'active': [], 'settled': [], 'unverified': []},
                                             retained_terminals=[])

    def orchestration_run_show(self, argv):
        row = next((r for r in self.runs if r['id'] == opt(argv, '--id')), None)
        return ok({'run': row}) if row else err('run_not_found')

    def orchestration_request_show(self, argv):
        rid = opt(argv, '--request')
        state = ('completed' if rid in self.receipts or rid in self.retries else
                 'pending' if rid in self.pending_requests else 'absent')
        return ok({'requestId': rid, 'state': state})

    def pod_status(self, argv):
        objective = opt(argv, '--objective')
        if objective is not None:
            self.objective_reads.append(objective)
            found = [r for r in self.reports.values() if r.get('objective') == objective]
            if not found:
                return 1, json.dumps({'schema': 'pod-cli/v5', 'status': 'blocked', 'blocker': 'objective_unknown'}).encode(), b''
            return 0, json.dumps(found[0]).encode(), b''
        run = opt(argv, '--run')
        report = self.reports.get(run, {'schema': 'pod-cli/v4', 'status': 'observed', 'run': run, 'objective': None,
                                        'blocker': None, 'next_safe_action': 'inspect native Run'})
        return (0 if report['status'] == 'observed' else 1), json.dumps(report).encode(), b''


class PodCase(AdminCase):
    """Installed-root Admin/Store family fixtures, verified owner sources, and fake Orca and Pod.

    Native typed caller admission is covered separately in test_admin_callers.
    """

    def setUp(self):
        super().setUp()
        ready(self)
        self.home = self.tmp / 'home'
        (self.home / 'dev/pod/.git/worktrees').mkdir(parents=True)
        self.fake = FakeNative(self.home)
        self.fake.relay_root = self.store.root / 'relay'
        self.t = 0
        self.question_seq = 0
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(om_core, 'HOME', self.home))
        stack.enter_context(patch.object(hb, 'HOME', self.home))
        stack.enter_context(patch.object(hb, 'project_props', return_value=['NoNewPrivileges=yes']))
        stack.enter_context(patch.object(hb, 'observe_props', return_value=['NoNewPrivileges=yes']))
        stack.enter_context(patch('om_roles_thin.FOOTER_CONFIRM_SECONDS', 0))

    def tick(self, seconds):
        self.t += seconds

    def seconds(self):
        return self.t


# ---------- the native helpers' pure parts ----------

class NativeHelperTests(unittest.TestCase):

    def test_retry_ids_are_keyed_by_operation_and_terminal_in_orcas_uuid_shape(self):
        rid = fam.request_id('op-0123456789ab', 'prompt', 'term_1')
        self.assertRegex(rid, r'\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z')
        self.assertEqual(rid, fam.request_id('op-0123456789ab', 'prompt', 'term_1'))
        self.assertNotEqual(rid, fam.request_id('op-0123456789ab', 'prompt', 'term_2'))
        self.assertNotEqual(rid, fam.request_id('op-0123456789ac', 'prompt', 'term_1'))
        self.assertNotEqual(rid, fam.request_id('op-0123456789ab', 'message', 'term_1'))

    def test_no_envelope_is_an_outage_and_a_coded_answer_is_orcas_own(self):
        self.assertEqual(fam.parse_orca(1, b'', b'Failed to start transient service unit')['outage'], True)
        self.assertEqual(fam.parse_orca(0, b'not json', b'')['code'], 'orca_unavailable')
        down = fam.parse_orca(*err('runtime_unavailable'))
        self.assertEqual((down['code'], down['outage']), ('runtime_unavailable', True))
        refused = fam.parse_orca(*err('selector_not_found'))
        self.assertEqual((refused['code'], refused['outage']), ('selector_not_found', False))
        self.assertTrue(fam.parse_orca(*ok({'terminals': []}))['ok'])

    def test_absent_terminal_error_preserves_only_a_proved_native_runtime(self):
        for code in ('terminal_handle_stale', 'terminal_not_found'):
            with self.subTest(code=code):
                envelope = {
                    'ok': False, 'id': 'req-terminal-1', '_meta': {'runtimeId': 'runtime-current'},
                    'error': {'code': code},
                }
                raw = json.dumps(envelope).encode()
                self.assertEqual(fam._reply_runtime(fam.parse_orca(1, raw, b'')), 'runtime-current')
                self.assertIsNone(fam._reply_runtime(fam.parse_orca(0, raw, b'')))
                del envelope['id']
                self.assertIsNone(fam._reply_runtime(fam.parse_orca(1, json.dumps(envelope).encode(), b'')))

    def test_native_orca_budget_deadline_floor_fallback_late_reply_and_cleanup_unknown(self):
        from om_hermes_broker import ReadCleanupUnknown

        def full_refusal(subcmd):
            return (1, json.dumps({
                'ok': False,
                'error': {'code': 'invalid_argument',
                          'message': f'Unknown flag --full for command: orchestration {subcmd}'},
            }).encode(), b'')

        def ok_envelope(result, runtime='rt-compat'):
            return (0, json.dumps({
                'ok': True, 'id': 'req-compat-1', '_meta': {'runtimeId': runtime}, 'result': result,
            }).encode(), b'')

        # 1. Unbudgeted read makes only one --full call (legacy non---full retry retired #439) without touching monotonic,
        #    and classifies an exact --full parse refusal as orca_contract with outage=True.
        unbudgeted_calls = []

        def unbudgeted_runner(argv, _props, _env, **kwargs):
            unbudgeted_calls.append((list(argv), kwargs))
            if '--full' in argv:
                return full_refusal('run-current')
            raise AssertionError('unbudgeted Native.orca must not retry without --full')

        native_unbudgeted = fam.Native('os', run=unbudgeted_runner)
        with patch.object(fam.time, 'monotonic', side_effect=AssertionError('unbudgeted must not read monotonic')):
            reply = native_unbudgeted.orca('orchestration', 'run-current', '--from', 'term_1', timeout=7)
        self.assertFalse(reply['ok'])
        self.assertEqual(reply['code'], 'orca_contract')
        self.assertTrue(reply['outage'])
        self.assertEqual(len(unbudgeted_calls), 1)
        self.assertIn('--full', unbudgeted_calls[0][0])
        self.assertEqual(unbudgeted_calls[0][1]['timeout'], 7)
        self.assertNotIn('deadline', unbudgeted_calls[0][1])
        self.assertNotIn('min_timeout', unbudgeted_calls[0][1])

        # Mutation lane unchanged when unbudgeted; rejects deadline/min_timeout; invalid budget args raise ValueError.
        mut_calls = []

        def mut_runner(argv, _props, _env, **kwargs):
            mut_calls.append((list(argv), kwargs))
            return ok_envelope({'sent': True})

        native_mut = fam.Native('os', run=mut_runner)
        # A mutation builds the project sandbox properties; keep them off the host's /etc/om config.
        with patch.object(fam.time, 'monotonic', side_effect=AssertionError('unbudgeted mutation must not read monotonic')), \
                patch.object(hb, 'project_props', return_value=['NoNewPrivileges=yes']):
            mut_reply = native_mut.orca('orchestration', 'send', '--from', 'term_1', write=True, timeout=15)
        self.assertTrue(mut_reply['ok'])
        self.assertEqual(len(mut_calls), 1)
        self.assertEqual((mut_calls[0][1]['kind'], mut_calls[0][1]['timeout']), ('task', 15))
        for kwargs in (
            {'write': True, 'deadline': 200.0},
            {'write': True, 'min_timeout': 1},
            {'min_timeout': 1},
            {'deadline': float('inf')},
            {'deadline': float('nan')},
            {'deadline': 130.0, 'min_timeout': -1},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                native_mut.orca('orchestration', 'run-current', '--from', 'term_1', **kwargs)

        # 2. Budgeted --full refusal makes only one bounded full read and returns unavailable (no retry),
        #    both near the floor (1.05s) and with ample budget remaining (1.50s -> 1.30s left).
        for start_at, expected_timeout in ((128.95, 1.05), (128.50, 1.50)):
            clock = [start_at]
            calls_refused = []

            def refused_runner(argv, _props, _env, **kwargs):
                calls_refused.append((list(argv), kwargs))
                if '--full' in argv:
                    clock[0] += 0.20
                    return full_refusal('run-current')
                raise AssertionError('budgeted Native.orca must not run legacy compatibility retry')

            native_refused = fam.Native('os', run=refused_runner)
            with self.subTest(start_at=start_at), patch.object(fam.time, 'monotonic', side_effect=lambda: clock[0]):
                reply_refused = native_refused.orca(
                    'orchestration', 'run-current', '--from', 'term_1',
                    timeout=2, bounded_read=True, deadline=130.0, min_timeout=1,
                )
            self.assertFalse(reply_refused['ok'])
            self.assertEqual(reply_refused['code'], 'orca_contract')
            self.assertTrue(reply_refused['outage'])
            self.assertEqual(len(calls_refused), 1)
            self.assertIn('--full', calls_refused[0][0])
            self.assertAlmostEqual(calls_refused[0][1]['timeout'], expected_timeout, places=6)
            self.assertNotIn('deadline', calls_refused[0][1])
            self.assertNotIn('min_timeout', calls_refused[0][1])

        # 3. Below-floor skip (0.85s left < 1s floor) and expired deadline invoke nothing and return unavailable.
        for start_at in (129.15, 130.05):
            calls_skip = []

            def skip_runner(argv, _props, _env, **kwargs):
                calls_skip.append((list(argv), kwargs))
                raise AssertionError('below-floor budgeted read must not launch')

            native_skip = fam.Native('os', run=skip_runner)
            with self.subTest(skip_at=start_at), patch.object(fam.time, 'monotonic', return_value=start_at):
                reply_skip = native_skip.orca(
                    'orchestration', 'run-current', '--from', 'term_1',
                    timeout=2, bounded_read=True, deadline=130.0, min_timeout=1,
                )
            self.assertFalse(reply_skip['ok'])
            self.assertEqual(reply_skip['code'], 'orca_unavailable')
            self.assertEqual(calls_skip, [])

        # 4. Valid budgeted --full read clamps timeout to remaining budget and succeeds before deadline.
        clock = [128.50]
        calls_ok = []

        def ok_runner(argv, _props, _env, **kwargs):
            calls_ok.append((list(argv), kwargs))
            clock[0] += 0.25
            return ok_envelope({'run': {'id': 'run_clamped'}})

        native_ok = fam.Native('os', run=ok_runner)
        with patch.object(fam.time, 'monotonic', side_effect=lambda: clock[0]):
            reply_ok = native_ok.orca(
                'orchestration', 'run-current', '--from', 'term_1',
                timeout=2, bounded_read=True, deadline=130.0, min_timeout=1,
            )
        self.assertTrue(reply_ok['ok'])
        self.assertEqual(reply_ok['result']['run']['id'], 'run_clamped')
        self.assertEqual(len(calls_ok), 1)
        self.assertIn('--full', calls_ok[0][0])
        self.assertAlmostEqual(calls_ok[0][1]['timeout'], 1.50, places=6)

        # 5. Late reply (finishes at or past deadline) is never admitted, even on valid --full JSON.
        clock = [128.50]

        def late_runner(argv, _props, _env, **kwargs):
            clock[0] = 130.20
            return ok_envelope({'run': {'id': 'run_late'}})

        native_late = fam.Native('os', run=late_runner)
        with patch.object(fam.time, 'monotonic', side_effect=lambda: clock[0]):
            reply_late = native_late.orca(
                'orchestration', 'run-current', '--from', 'term_1',
                timeout=2, bounded_read=True, deadline=130.0, min_timeout=1,
            )
        self.assertFalse(reply_late['ok'])
        self.assertEqual(reply_late['code'], 'orca_unavailable')

        # 6. ReadCleanupUnknown propagates even after the deadline is exceeded.
        clock = [128.50]

        def cleanup_runner(argv, _props, _env, **kwargs):
            clock[0] = 130.50
            raise ReadCleanupUnknown('om-observe-late-compat.service')

        native_cu = fam.Native('os', run=cleanup_runner)
        with patch.object(fam.time, 'monotonic', side_effect=lambda: clock[0]), \
                self.assertRaises(ReadCleanupUnknown) as raised:
            native_cu.orca(
                'orchestration', 'run-current', '--from', 'term_1',
                timeout=2, bounded_read=True, deadline=130.0, min_timeout=1,
            )
        self.assertEqual(raised.exception.unit, 'om-observe-late-compat.service')

    def test_439_exact_full_parse_refusal_maps_to_orca_contract_outage_and_send_propagates(self):
        import om_coordinator_launch as cl
        import om_core as c

        def err_reply(code, message):
            return (1, json.dumps({'ok': False, 'error': {'code': code, 'message': message}}).encode(), b'')

        # 1. Exact --full refusal on orchestration send: single --full attempt (no non---full retry),
        #    classified as orca_contract with outage=True, and propagated by send_to_run so no caller
        #    marks delivery final/wake_unproved; because refusal is parse-time, nothing was sent.
        send_calls = []

        def send_full_refusal(argv, _props, _env, **kwargs):
            send_calls.append(list(argv))
            if '--full' in argv:
                return err_reply('invalid_argument', 'Unknown flag --full for command: orchestration send')
            raise AssertionError('send_to_run must not retry without --full')

        native_send = fam.Native('os', run=send_full_refusal)
        with patch.object(hb, 'project_props', return_value=['NoNewPrivileges=yes']):
            outcome = fam.send_to_run(native_send, 'run_439', 'Subj', 'Body', retry_request='req-439-1')
        self.assertEqual(len(send_calls), 1)
        self.assertIn('--full', send_calls[0])
        self.assertEqual(outcome['state'], 'failed')
        self.assertEqual(outcome['code'], 'orca_contract')
        self.assertTrue(outcome.get('outage'))

        # 2. Other invalid_argument replies stay invalid_argument with outage=False (and no outage key on send_to_run).
        for label, words, message in (
            ('other-flag', ('orchestration', 'send', '--to', 'run:run_439'),
             'Unknown flag --bogus for command: orchestration send'),
            ('wrong-subcmd', ('orchestration', 'send', '--to', 'run:run_439'),
             'Unknown flag --full for command: orchestration run-list'),
            ('non-orchestration', ('terminal', 'show', '--terminal', 'term_1'),
             'Unknown flag --full for command: terminal show'),
        ):
            with self.subTest(case=label):
                nat = fam.Native('os', run=lambda argv, _p, _e, **_kw: err_reply('invalid_argument', message))
                res = nat.orca(*words, timeout=5)
                self.assertFalse(res['ok'])
                self.assertEqual(res['code'], 'invalid_argument')
                self.assertFalse(res['outage'])
                if words[:2] == ('orchestration', 'send'):
                    with patch.object(hb, 'project_props', return_value=['NoNewPrivileges=yes']):
                        out = fam.send_to_run(nat, 'run_439', 'Subj', 'Body', retry_request='req-439-2')
                    self.assertEqual(out['code'], 'invalid_argument')
                    self.assertNotIn('outage', out)

        # 3. _orca_caller treats exact --full refusal as OrcaUnanswered (unknown), never MetadataError.
        nat_read = fam.Native(
            'os',
            run=lambda argv, _p, _e, **_kw: err_reply(
                'invalid_argument', 'Unknown flag --full for command: orchestration run-current',
            ),
        )
        caller = cl._orca_caller(nat_read, 'rt-439')
        with self.assertRaises(cl.OrcaUnanswered):
            caller('orchestration', 'run-current', '--from', 'term_1')

        # 4. om_core.orca_run makes only one --full call and never retries without --full.
        seen = []
        refusal = err_reply('invalid_argument', 'Unknown flag --full for command: orchestration run-show')
        out_rc, _, _ = c.orca_run(lambda argv: (seen.append(list(argv)), refusal)[1], 'orca-ide',
                                  ('orchestration', 'run-show', '--id', 'run_439'))
        self.assertEqual(out_rc, 1)
        self.assertEqual(len(seen), 1)
        self.assertIn('--full', seen[0])


# ---------- conditional maintenance reads the start records an earlier release left ----------

class StoredStartTests(PodCase):

    def test_maintenance_cannot_silently_skip_unreadable_om_records(self):
        import om_orca_maintenance as maintenance
        path = self.store.ops / 'op-ffffffffffff.json'
        for contents in ('not json', '{}', '[]'):
            with self.subTest(contents=contents):
                path.write_text(contents)
                risk = maintenance.pod_starts(self.store)
                self.assertIn('records unreadable', ' '.join(risk['unknown']))


# ---------- the CE relay courier ----------

class CourierRelayTests(unittest.TestCase):
    def test_incomplete_run_pagination_never_proves_one_coordinator_binding(self):
        import unittest.mock
        native = unittest.mock.Mock()
        native.orca.return_value = {'ok': True, 'result': {'runs': [{'id': 'one', 'coordinator_handle': 'term_1'}],
                                                         'nextCursor': 'more'}}
        self.assertFalse(fam.bound_runs(native, 'term_1')['ok'])
        native.orca.side_effect = [{'ok': True, 'result': {'runs': [{'id': str(page), 'coordinator_handle': 'term_1'}],
                                                          'nextCursor': str(page)}} for page in range(fam.RUN_PAGES)]
        self.assertFalse(fam.bound_runs(native, 'term_1')['ok'])


# ---------- PES #138: Pod's readiness contract, read as data (the work board's reader) ----------

READINESS_FIXTURES = pathlib.Path(__file__).resolve().parent / 'fixtures/pod-readiness'


def fixture(name, *, run=RUN, objective='pod-fix-d8', worktree='/w/x', handle='term_1') -> dict:
    """A sanitized Pod 0.13.0 `pod status --json` report, as CE (a non-owner reader) gets it, from
    tests/fixtures/pod-readiness, with its placeholders filled."""
    text = (READINESS_FIXTURES / (name + '.json')).read_text()
    for key, value in (('__RUN__', run), ('__OBJECTIVE__', objective), ('__WORKTREE__', worktree), ('__HANDLE__', handle)):
        text = text.replace(key, value)
    return json.loads(text)


class ReadinessTests(unittest.TestCase):
    """Pod's readiness contract (pod-readiness/v1, Pod 0.13.0 R114) read as data: every state, its digest, the
    `retired` meaning, and every reading of a report without readiness (Pod 0.12.0) as before."""

    STATES = {'working': 'working', 'waiting': 'waiting', 'finalizing': 'finalizing', 'closed': 'closed',
              'closed_external': 'closed_external', 'coordinator_lost_claim': 'coordinator_lost',
              'coordinator_lost_handoff': 'coordinator_lost', 'coordinator_lost_blocked': 'coordinator_lost',
              'retired': 'retired', 'continued': 'continued', 'unavailable': 'unavailable'}
    KEYS = {'state', 'summary', 'coordinator_needed', 'acts_next', 'remaining', 'finished', 'next_action', 'records',
            'coordinator', 'waiting_on', 'external', 'recovery', 'reason', 'successor_claim', 'digest'}

    def test_every_readiness_state_is_read_bounded_and_cleaned(self):
        for name, state in self.STATES.items():
            with self.subTest(name):
                ready = fam.readiness(fixture(name))
                self.assertEqual((ready['state'], set(ready)), (state, self.KEYS))
                self.assertRegex(ready['digest'], r'\A[0-9a-f]{64}\Z')
                self.assertTrue(ready['summary'])
        final = fam.readiness(fixture('finalizing'))
        self.assertEqual((final['remaining'], final['acts_next'], final['coordinator_needed'], final['finished']),
                         (['delivery_record', 'report_consumption', 'closure'], 'coordinator', True, False))
        self.assertEqual(final['records'], [
            {'name': 'delivery_record', 'record': 'gov-7f3a9c21d0e4b5a6', 'kind': 'merge', 'state': 'PASS'},
            {'name': 'report_consumption', 'record': 'adm-review-1', 'kind': 'review', 'state': 'settled'}])
        self.assertEqual(final['coordinator'], {'handle': 'term_1', 'run': RUN, 'runs': [RUN], 'generation': None,
                                                'runtime': 'rt-1', 'liveness': 'live'})
        self.assertEqual(final['successor_claim']['condition'], 'predecessor_live')
        lost = fam.readiness(fixture('coordinator_lost_claim'))
        self.assertEqual((lost['recovery']['route'], lost['recovery']['routes']['owner_handoff']['condition'],
                          lost['successor_claim']['status']), ('successor_claim', 'owner_not_lost', 'claim_available'))
        self.assertIsNone(fam.readiness(fixture('coordinator_lost_blocked'))['recovery']['route'])
        self.assertEqual(fam.readiness(fixture('closed_external'))['external'], [{'gate': 'hosted_ci', 'party': 'provider'}])
        self.assertEqual(fam.readiness(fixture('waiting'))['waiting_on'], [
            {'obligation': 'deliver', 'party': 'owner', 'need': 'the owner chooses merge or keep local'}])
        self.assertEqual(fam.readiness(fixture('retired'))['reason'], {'retired_at': '2026-10-12T10:00:00+00:00',
                                                                       'reason': 'delivered history'})
        self.assertEqual(fam.readiness(fixture('continued'))['reason'], {'successor': 'pod-fix-d8-successor',
                                                                         'succession_state': 'successor_open'})
        self.assertEqual((fam.readiness(fixture('unavailable'))['coordinator'],
                          fam.readiness(fixture('unavailable'))['coordinator_needed']), (None, None))

    #: Review R4-REQ-1: closures by evidence whose readiness contradicts the block, or that cannot be read.
    CONTRADICTIONS = {
        'unfinished_finalization': lambda r: r['readiness']['finalization'].update(finished=False, remaining=['closure']),
        'coordinator_still_needed': lambda r: r['readiness'].update(coordinator_needed=True, acts_next='coordinator'),
        'closed_at_disagrees': lambda r: r['readiness']['reason'].update(closed_at='2000-01-01T00:00:00+00:00'),
        'missing_summary': lambda r: r['readiness'].pop('summary'),
        'basis_disagrees_block_malformed': lambda r: (r['readiness']['reason'].update(basis='coordinator'),
                                                      r.update(evidence_closure=['unreadable'])),
        'coordinator_live': lambda r: r['readiness']['coordinator'].update(liveness='live'),
        'closure_record_beside_it': lambda r: r.update(obligations={'closure': {'record': 'x'}}),
    }

    def test_no_readiness_another_contract_or_a_malformed_block_reads_none_and_unknown_fields_are_ignored(self):
        self.assertIsNone(fam.readiness(fixture('pod-0.12.0-closed')), 'Pod 0.12.0 prints no readiness')
        for path, value in ((('contract',), 'pod-readiness/v2'), (('state',), 'done'), (('acts_next',), 'robot'),
                            (('coordinator_needed',), 'yes'), (('summary',), None),
                            (('finalization', 'remaining'), ['nope']), (('finalization', 'remaining'), 'closure'),
                            (('finalization', 'finished'), 'no'), (('finalization', 'records'), ['x']),
                            (('coordinator', 'liveness'), 'maybe'), (('coordinator', 'generation'), True),
                            (('coordinator', 'runs'), 'run_1'), (('waiting_on',), {'x': 1}),
                            (('recovery',), {'route': 'successor_claim', 'routes': []}), (('reason',), 'retired')):
            with self.subTest(path=path, value=value):
                report = fixture('finalizing')
                block = report['readiness']
                for key in path[:-1]:
                    block = block[key]
                block[path[-1]] = value
                self.assertIsNone(fam.readiness(report))
        for report in (dict(fixture('finalizing'), status='blocked'), dict(fixture('finalizing'), readiness=['x']),
                       None, 'observed', {'status': 'observed'}):
            with self.subTest(report=str(report)[:40]):
                self.assertIsNone(fam.readiness(report))
        extra = fixture('finalizing')
        extra['readiness'].update(future_field={'x': 1}, unverified={'code': 'x', 'admissions': 1})
        extra['readiness']['coordinator']['code'] = 'whatever'
        self.assertEqual(fam.readiness(extra), fam.readiness(fixture('finalizing')))
        broken = fixture('finalizing')
        broken['successor_claim'] = {'status': 'maybe'}
        self.assertEqual(fam.readiness(broken)['successor_claim'], None, 'a malformed claim view is no claim')
        self.assertEqual(fam.readiness(broken)['digest'], fam.readiness(fixture('finalizing'))['digest'])

    def test_the_digest_covers_the_stable_facts_never_wording_or_liveness(self):
        base = fam.readiness(fixture('finalizing'))['digest']

        def digest(change):
            report = fixture('finalizing')
            change(report['readiness'])
            return fam.readiness(report)['digest']
        for name, change in (('summary', lambda r: r.update(summary='Another sentence.')),
                             ('next action', lambda r: r['finalization'].update(next_action='Next: something else')),
                             ('liveness', lambda r: r['coordinator'].update(liveness='unknown')),
                             ('runtime', lambda r: r['coordinator'].update(runtime='rt-2')),
                             ('derived', lambda r: r['finalization']['records']['delivery_record'][0].update(
                                 derived_from='pub-9'))):
            with self.subTest(unchanged=name):
                self.assertEqual(digest(change), base)
        for name, change in (('delivery recorded', lambda r: r['finalization'].update(
                                 remaining=['report_consumption', 'closure'],
                                 records={'report_consumption': r['finalization']['records']['report_consumption']})),
                             ('record state', lambda r: r['finalization']['records']['report_consumption'][0].update(
                                 state='undispositioned')),
                             ('state', lambda r: r.update(state='working')),
                             ('acts next', lambda r: r.update(acts_next='worker')),
                             ('needed', lambda r: r.update(coordinator_needed=False)),
                             ('handle', lambda r: r['coordinator'].update(handle='term_9')),
                             ('run', lambda r: r['coordinator'].update(run='run_00000000cafe')),
                             ('generation', lambda r: r['coordinator'].update(generation=2)),
                             ('waits', lambda r: r.update(waiting_on=[{'obligation': 'x', 'party': 'owner',
                                                                      'need': 'a key'}]))):
            with self.subTest(changed=name):
                self.assertNotEqual(digest(change), base)


class SandboxBoundaryTests(unittest.TestCase):
    """PES #138 PoD#6: the new paths run under the broker's sandbox (no CAP_CHOWN or CAP_FSETID, RestrictSUIDSGID,
    UMask=0077, PrivateTmp): they change no owner or mode, rely on no setgid beyond the relay folder's own, and create
    only 0600 files and 0700 folders under the store root."""

    FORBIDDEN = {'chown', 'fchown', 'lchown', 'chmod', 'fchmod', 'lchmod', 'setuid', 'seteuid', 'setgid', 'setegid',
                 'setreuid', 'setregid', 'setresuid', 'setresgid', 'setgroups', 'initgroups', 'mknod', 'mkfifo'}

    def test_the_family_calls_nothing_that_needs_a_capability_the_relay_path_lacks(self):
        import ast
        nodes = list(ast.walk(ast.parse(pathlib.Path(fam.__file__).read_text())))
        called = {node.func.attr for node in nodes if isinstance(node, ast.Call)
                  and isinstance(node.func, ast.Attribute)}
        self.assertEqual(called & self.FORBIDDEN, set())
        names = {node.id for node in nodes if isinstance(node, ast.Name)}
        self.assertEqual(names & self.FORBIDDEN, set())
        modes = [node.args[-1].value for node in nodes if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Attribute) and node.func.attr == 'open' and len(node.args) == 3
                 and isinstance(node.args[-1], ast.Constant)]
        self.assertTrue(modes and set(modes) == {0o600}, modes)


# ---------- dev.quota.continue: the provider processes the roles read (PES #216), mocked ----------

class QuotaProcessTests(unittest.TestCase):
    """Mocked /proc: the exact Codex vendor-binary join and the positive process facts a handover reads."""

    def test_codex_process_counts_zero_one_or_many_and_process_facts_are_exact(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, patch.object(om_core, 'uidgid', return_value=(os.getuid(), os.getgid())):
            proc, vendor, node = pathlib.Path(tmp) / 'proc', pathlib.Path(tmp) / 'codex', pathlib.Path(tmp) / 'node'
            vendor.write_text('vendor')
            node.write_text('node')

            def spawn(pid, exe, parent=200):
                (proc / str(pid)).mkdir(parents=True)
                (proc / str(pid) / 'stat').write_text(f'{pid} (x) S {parent} ' + '0 ' * 17 + f'{pid * 10} 0')
                (proc / str(pid) / 'exe').symlink_to(exe)
            spawn(200, node, parent=92)
            spawn(300, vendor)
            self.assertEqual([fam.process_live({'pid': p, 'start_ticks': t}, proc) for p, t in ((300, '3000'), (300, '1'), (9, '1'))],
                             [True, False, False])
            self.assertFalse(fam.shell_idle({'pid': 200, 'start_ticks': '2000'}, proc))     # Codex is its child
            spawn(301, vendor)
            for pid in ('300', '301'):
                for name in ('stat', 'exe'):
                    (proc / pid / name).unlink()
                (proc / pid).rmdir()
            self.assertTrue(fam.shell_idle({'pid': 200, 'start_ticks': '2000'}, proc))


class ProviderShellFixture:
    """Synthetic kernel lineage from 63E5; no installed process, argv or terminal is observed."""

    def __init__(self, *, direct=False, process=None, shell=None):
        self.direct, self.process = direct, process or {'pid': 300, 'start_ticks': '3000'}
        self.shell = shell or {'pid': 100, 'start_ticks': '1000'}
        self.node_pid, self.main_pid = self.process['pid'] + 100, 10
        self.control_group = '/om.slice/om-workloads.slice/orca-serve.service'
        self.foreign_pid = self.race_pid = None
        self.reads = {}

    def __enter__(self):
        import tempfile
        import om_orca_proc
        import om_roles_thin as om_roles
        self.stack = contextlib.ExitStack()
        self.root = pathlib.Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.object(om_core, 'uidgid', return_value=(os.getuid(), os.getgid())))
        self.proc, self.cwd = self.root / 'proc', self.root / 'worktree'
        self.cwd.mkdir()
        self.script = self.root / '@openai/codex/bin/codex.js'
        self.launcher = self.script
        self.vendor = self.root / '@openai/codex-linux-x64/vendor/test/bin/codex'
        self.node, self.zsh, self.orca, self.wrong = (self.root / p for p in ('node', 'zsh', 'orca', 'other'))
        for path in (self.script, self.vendor, self.node, self.zsh, self.orca, self.wrong):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('synthetic executable identity')
        self.spawn(10, 1, self.orca, group=10, session=10)
        self.spawn(self.shell['pid'], 10, self.zsh, group=self.shell['pid'], session=self.shell['pid'],
                   ticks=self.shell['start_ticks'])
        if not self.direct:
            self.spawn(self.node_pid, self.shell['pid'], self.node, group=self.node_pid)
            self.words = os.fsencode(self.node) + b'\0' + os.fsencode(self.script) + b'\0'
            (self.proc / str(self.node_pid) / 'cmdline').write_bytes(self.words + b'synthetic-private-tail\0')
            children = self.proc / str(self.node_pid) / 'task' / str(self.node_pid)
            children.mkdir(parents=True)
            (children / 'children').write_text(str(self.process['pid']))
        self.spawn(self.process['pid'], self.shell['pid'] if self.direct else self.node_pid, self.vendor,
                   group=self.process['pid'] if self.direct else self.node_pid, ticks=self.process['start_ticks'])
        original_stat, original_agent = om_roles.process_stat, om_roles.agent_executable
        def process(pid, *, proc=None):
            if pid == self.foreign_pid:
                raise om_roles.RecordError('Synthetic foreign process uid')
            row = original_stat(pid, proc=self.proc)
            self.reads[pid] = self.reads.get(pid, 0) + 1
            return dict(row, start_ticks=row['start_ticks'] + '-reused') if (
                pid == self.race_pid and self.reads[pid] > 1) else row
        def descendant(pid, main):
            for _ in range(64):
                if pid == main:
                    return True
                if pid <= 1:
                    return False
                pid = original_stat(pid, proc=self.proc)['parent']
            return False
        self.stack.enter_context(patch.object(om_roles, 'process_stat', side_effect=process))
        self.stack.enter_context(patch.object(om_roles, 'descendant', side_effect=descendant))
        self.stack.enter_context(patch.object(om_roles, 'claude_orca_pid_before', side_effect=lambda _: self.main_pid))
        self.stack.enter_context(patch.object(om_orca_proc, 'orca_service_group',
                                              side_effect=lambda *_: (self.main_pid, self.control_group)))
        self.stack.enter_context(patch.object(om_roles, 'agent_executable', side_effect=lambda agent:
            str(self.launcher) if agent == 'codex' else original_agent(agent)))
        self.stack.enter_context(patch.object(fam, '_CODEX_NODE', self.node, create=True))
        return self

    def __exit__(self, *args):
        return self.stack.__exit__(*args)

    def spawn(self, pid, parent, exe, *, group, session=None, ticks=None):
        path = self.proc / str(pid)
        path.mkdir(parents=True, exist_ok=True)
        fields = ['0'] * 20
        fields[:6] = ['S', str(parent), str(group), str(session or self.shell['pid']),
                      str(os.stat('/dev/null').st_rdev), str(self.process['pid'] if self.direct else self.node_pid)]
        fields[19] = ticks or str(pid * 10)
        (path / 'stat').write_text(str(pid) + ' (synthetic) ' + ' '.join(fields))
        (path / 'cgroup').write_text('0::' + self.control_group + '\n')
        (path / 'exe').symlink_to(exe)
        (path / 'cwd').symlink_to(self.cwd)
        (path / 'fd').mkdir()
        for fd in (0, 1, 2):
            (path / 'fd' / str(fd)).symlink_to('/dev/null')

    def field(self, pid, index, value):
        path = self.proc / str(pid) / 'stat'
        fields = path.read_text().rpartition(')')[2].split()
        fields[index] = str(value)
        path.write_text(str(pid) + ' (synthetic) ' + ' '.join(fields))

    def link(self, pid, name, target):
        path = self.proc / str(pid) / name
        path.unlink()
        path.symlink_to(target)

    def resolve(self, resolver=None, pid=None):
        # The baseline has no proc keyword. Exercise its actual wrong-parent result, not a signature TypeError.
        import inspect
        resolver = resolver or fam.provider_shell
        return resolver(pid or self.process['pid'], **({'proc': self.proc}
            if 'proc' in inspect.signature(resolver).parameters else {}))

    def ended(self):
        import shutil
        for pid in (self.process['pid'], *(() if self.direct else (self.node_pid,))):
            shutil.rmtree(self.proc / str(pid))


class ProviderShellLineageTests(unittest.TestCase):
    def configured_alias(self, kernel):
        alias = kernel.root / 'bin/codex'
        alias.parent.mkdir()
        alias.symlink_to(kernel.script)
        kernel.launcher = alias
        kernel.words = os.fsencode(kernel.node) + b'\0' + os.fsencode(alias) + b'\0'
        (kernel.proc / str(kernel.node_pid) / 'cmdline').write_bytes(kernel.words + b'synthetic-private-tail\0')
        return alias

    def test_exact_configured_npm_alias_selects_the_controlling_shell(self):
        with ProviderShellFixture() as kernel:
            self.configured_alias(kernel)
            self.assertEqual(kernel.resolve(), kernel.shell)

    def test_canonical_script_remains_valid_with_a_configured_alias(self):
        with ProviderShellFixture() as kernel:
            words = kernel.words
            self.configured_alias(kernel)
            (kernel.proc / str(kernel.node_pid) / 'cmdline').write_bytes(words)
            self.assertEqual(kernel.resolve(), kernel.shell)

    def test_foreign_alias_to_the_same_script_is_not_the_configured_alias(self):
        with ProviderShellFixture() as kernel:
            self.configured_alias(kernel)
            foreign = kernel.root / 'foreign-codex'
            foreign.symlink_to(kernel.script)
            (kernel.proc / str(kernel.node_pid) / 'cmdline').write_bytes(
                os.fsencode(kernel.node) + b'\0' + os.fsencode(foreign) + b'\0')
            self.assertIsNone(kernel.resolve())

    def test_configured_alias_retargeted_before_the_read_is_refused(self):
        with ProviderShellFixture() as kernel:
            alias = self.configured_alias(kernel)
            alias.unlink()
            alias.symlink_to(kernel.wrong)
            self.assertIsNone(kernel.resolve())

    def test_alias_retargeted_between_resolution_and_pin_is_refused(self):
        with ProviderShellFixture() as kernel:
            alias = self.configured_alias(kernel)
            original, reads = os.path.realpath, []
            def realpath(path, *args, **kwargs):
                resolved = original(path, *args, **kwargs)
                if os.fspath(path) == str(alias):
                    reads.append(True)
                    if len(reads) == 1:
                        alias.unlink()
                        alias.symlink_to(kernel.wrong)
                return resolved
            with patch.object(os.path, 'realpath', side_effect=realpath):
                self.assertIsNone(kernel.resolve())
            self.assertEqual(len(reads), 1)

    def test_alias_resolution_and_identity_are_bracketed(self):
        import om_orca_proc
        for change in ('retarget', 'same_inode_other_path', 'replace_script', 'missing'):
            with self.subTest(change=change), ProviderShellFixture() as kernel:
                alias = self.configured_alias(kernel)
                reads = []
                def service_group(_):
                    reads.append(True)
                    if len(reads) == 2:
                        if change == 'replace_script':
                            replacement = kernel.script.with_suffix('.new')
                            replacement.write_text('replacement script identity')
                            replacement.replace(kernel.script)
                        else:
                            alias.unlink()
                            if change == 'retarget':
                                alias.symlink_to(kernel.wrong)
                            elif change == 'same_inode_other_path':
                                other = kernel.root / 'same-script'
                                other.hardlink_to(kernel.script)
                                alias.symlink_to(other)
                    return kernel.main_pid, kernel.control_group
                with patch.object(om_orca_proc, 'orca_service_group', side_effect=service_group):
                    self.assertIsNone(kernel.resolve())
                self.assertEqual(len(reads), 2)

    def test_recorded_vendor_node_zsh_shape_selects_the_actual_controlling_shell(self):
        with ProviderShellFixture() as kernel:
            self.assertEqual(kernel.resolve(), kernel.shell)

    def test_direct_shell_control_is_preserved(self):
        with ProviderShellFixture(direct=True) as kernel:
            self.assertEqual(kernel.resolve(), kernel.shell)

    def test_unknown_or_ambiguous_lineages_never_select_an_ancestor(self):
        cases = ('node', 'script', 'vendor', 'provider_uid', 'node_uid', 'shell_uid', 'provider_cwd', 'node_cwd',
                 'shell_cwd', 'provider_tty', 'node_tty', 'shell_sid', 'shell_group', 'provider_group', 'fd',
                 'orca', 'orca_child_cgroup', 'orca_unreadable_cgroup', 'wrapper',
                 'vendors', 'children', 'oversize_prefix', 'oversize_children')
        for case in cases:
            with self.subTest(case=case), ProviderShellFixture() as kernel:
                provider, node, shell = kernel.process['pid'], kernel.node_pid, kernel.shell['pid']
                if case in ('node', 'vendor'):
                    kernel.link(node if case == 'node' else provider, 'exe', kernel.wrong)
                elif case == 'script':
                    (kernel.proc / str(node) / 'cmdline').write_bytes(b'node\0/unrecognized.js\0')
                elif case.endswith('_uid'):
                    kernel.foreign_pid = {'provider_uid': provider, 'node_uid': node, 'shell_uid': shell}[case]
                elif case.endswith('_cwd'):
                    kernel.link({'provider_cwd': provider, 'node_cwd': node, 'shell_cwd': shell}[case], 'cwd', kernel.root)
                elif case.endswith('_tty'):
                    kernel.field(provider if case == 'provider_tty' else node, 4, 123)
                elif case in ('shell_sid', 'shell_group'):
                    kernel.field(shell, 3 if case == 'shell_sid' else 2, node)
                elif case == 'provider_group':
                    kernel.field(provider, 2, provider)
                elif case == 'fd':
                    kernel.link(shell, 'fd/2', '/dev/zero')
                elif case == 'orca':
                    (kernel.proc / str(shell) / 'cgroup').write_text('0::/user.slice/session-1.scope\n')
                elif case == 'orca_child_cgroup':
                    (kernel.proc / str(shell) / 'cgroup').write_text('0::' + kernel.control_group + '/child\n')
                elif case == 'orca_unreadable_cgroup':
                    (kernel.proc / str(shell) / 'cgroup').unlink()
                elif case == 'wrapper':
                    kernel.spawn(150, shell, kernel.node, group=150)
                    kernel.field(node, 1, 150)
                elif case == 'vendors':
                    other = kernel.root / '@openai/codex-linux-other/vendor/test/bin/codex'
                    other.parent.mkdir(parents=True)
                    other.write_text('second candidate')
                elif case in ('children', 'oversize_children'):
                    (kernel.proc / str(node) / 'task' / str(node) / 'children').write_text(
                        str(provider) + ' 999' if case == 'children' else '9' * 4097)
                elif case == 'oversize_prefix':
                    (kernel.proc / str(node) / 'cmdline').write_bytes(b'x' * 4097 + b'\0script\0')
                self.assertIsNone(kernel.resolve())

    def test_each_joined_pid_is_bracketed_against_reuse(self):
        for part in ('provider', 'node', 'shell'):
            with self.subTest(part=part), ProviderShellFixture() as kernel:
                kernel.race_pid = {'provider': kernel.process['pid'], 'node': kernel.node_pid,
                                   'shell': kernel.shell['pid']}[part]
                self.assertIsNone(kernel.resolve())

    def test_launcher_identity_read_never_reaches_the_private_argument_tail(self):
        with ProviderShellFixture() as kernel:
            original = pathlib.Path.open
            @contextlib.contextmanager
            def opened(path, *args, **kwargs):
                with original(path, *args, **kwargs) as source:
                    if path == kernel.proc / str(kernel.node_pid) / 'cmdline':
                        class PrefixOnly:
                            def read(self, size):
                                self_outer.assertEqual(size, 1)
                                self_outer.assertLess(source.tell(), len(kernel.words))
                                return source.read(size)
                        yield PrefixOnly()
                    else:
                        yield source
            self_outer = self
            with patch.object(pathlib.Path, 'open', new=opened):
                self.assertEqual(kernel.resolve(), kernel.shell)

    def test_the_existing_discovery_deadline_is_not_renewed(self):
        with ProviderShellFixture() as kernel, patch.object(fam.time, 'monotonic', side_effect=(0, 0, 6)):
            self.assertIsNone(kernel.resolve())

    def test_extracted_kernel_snapshot_and_cmdline_prefix_helpers_preserve_provider_shell_contract(self):
        with ProviderShellFixture() as kernel:
            snap = fam._proc_snapshot(kernel.node_pid, proc=kernel.proc, include_pty_inode=True)
            self.assertEqual(snap['process']['pid'], kernel.node_pid)
            self.assertEqual(snap['tty'], os.stat('/dev/null').st_rdev)
            self.assertEqual((snap['tty_dev'], snap['tty_ino']), (os.stat('/dev/null').st_dev, os.stat('/dev/null').st_ino))
            self.assertEqual(snap['exe'], fam._file_pin(kernel.node))
            self.assertEqual(fam._cmdline_prefix(kernel.proc, kernel.node_pid), (os.fsencode(kernel.node), os.fsencode(kernel.script)))
            bracket = fam.launcher_bracket(
                {'pid': kernel.node_pid, 'start_ticks': snap['process']['start_ticks']},
                kernel.process,
                proc=kernel.proc,
            )
            self.assertIsNotNone(bracket)
            self.assertEqual([row['pid'] for row in bracket], [kernel.node_pid, kernel.shell['pid'], kernel.process['pid']])
            self.assertEqual(kernel.resolve(), kernel.shell)

    def test_cmdline_prefix_reads_unbuffered_and_never_buffers_private_tail(self):
        import io

        with ProviderShellFixture() as kernel:
            tail = b'--prompt\0TOP_SECRET_PRIVATE_PROMPT_TAIL\0'
            (kernel.proc / str(kernel.node_pid) / 'cmdline').write_bytes(kernel.words + tail)
            seen = {'buffering': None, 'raw_type': None, 'final_offset': None}
            original_open = pathlib.Path.open

            @contextlib.contextmanager
            def spy_open(path, *args, **kwargs):
                if path == kernel.proc / str(kernel.node_pid) / 'cmdline':
                    seen['buffering'] = kwargs.get('buffering')
                    with original_open(path, *args, **kwargs) as stream:
                        seen['raw_type'] = type(stream)
                        try:
                            yield stream
                        finally:
                            seen['final_offset'] = os.lseek(stream.fileno(), 0, os.SEEK_CUR)
                else:
                    with original_open(path, *args, **kwargs) as stream:
                        yield stream

            with patch.object(pathlib.Path, 'open', new=spy_open):
                prefix = fam._cmdline_prefix(kernel.proc, kernel.node_pid)
            self.assertEqual(prefix, (os.fsencode(kernel.node), os.fsencode(kernel.script)))
            self.assertEqual(seen['buffering'], 0)
            self.assertIs(seen['raw_type'], io.FileIO)
            self.assertEqual(seen['final_offset'], len(kernel.words))


class BoundedObservationTests(unittest.TestCase):
    """Notification cohort cleanup remains useful; admission uses the scoped factual endpoint."""
    def test_complete_fresh_context_and_order_without_partial_cache(self):
        import contextvars
        import threading
        import time
        marker=contextvars.ContextVar('cohort-context',default='missing')
        count=[];barrier=threading.Barrier(4,timeout=2)
        def read(item):
            barrier.wait()
            count.append(item)
            return item,marker.get(),len(count)
        token=marker.set('actual-caller')
        try:
            first=fam.bounded_observations(list(range(8)),read,deadline=time.monotonic()+10,parallelism=4)
            second=fam.bounded_observations(list(range(8)),read,deadline=time.monotonic()+10,parallelism=4)
        finally:marker.reset(token)
        self.assertEqual([row[0] for row in first],list(range(8)))
        self.assertEqual(len(count),16)
        self.assertTrue(all(row[1]=='actual-caller' for row in first+second))
        self.assertTrue(all(row[2]>8 for row in second))

    def test_expiry_blocks_queued_callbacks_and_returns_no_partial_result(self):
        from om_peer import Refusal
        now,calls=[0.0],[]
        def read(item):
            calls.append(item);now[0]=11
            return item
        with patch.object(fam.time,'monotonic',side_effect=lambda:now[0]):
            with self.assertRaises(Refusal) as failure:
                fam.bounded_observations(list(range(105)),read,deadline=10,parallelism=2)
        self.assertEqual(failure.exception.code,'inventory_read_deadline')
        self.assertLessEqual(len(calls),2)

    def test_cleanup_unknown_wins_and_every_started_callback_is_joined(self):
        import threading
        import time
        from om_hermes_broker import ReadCleanupUnknown
        barrier,finished=threading.Barrier(2,timeout=2),threading.Event()
        unknown=ReadCleanupUnknown('om-observe-fixture-unknown')
        def read(item):
            barrier.wait()
            if item==0:raise ValueError('unreadable observation')
            finished.set();raise unknown
        with self.assertRaises(ReadCleanupUnknown) as failure:
            fam.bounded_observations([0,1],read,deadline=time.monotonic()+10,parallelism=2)
        self.assertIs(failure.exception,unknown)
        self.assertTrue(finished.is_set())

    def test_terminal_and_worktree_snapshots_carry_runtime_and_refuse_incomplete(self):
        class Stub:
            def __init__(self, reply):
                self.reply = reply
            def orca(self, *words, **kw):
                return self.reply

        ok_term = {'ok': True, '_meta': {'runtimeId': 'rt-snap-1'}, 'result': {
            'terminals': [{'handle': 'term_abc-1', 'incarnationId': 'inc-1', 'ptyId': 'pty-1', 'connected': True,
                           'orphaned': False, 'executionHostId': 'local', 'worktreePath': '/tmp/w',
                           'worktreeId': 'r::/tmp/w', 'worktreeInstanceId': 'inst-1', 'paneKey': 't1:l1',
                           'tabId': 't1', 'leafId': 'l1', 'agentIdentity': 'claude'}],
            'totalCount': 1, 'truncated': False, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
        }}
        rows, rt, problem = fam.terminal_inventory_snapshot(Stub(ok_term))
        self.assertIsNone(problem)
        self.assertEqual(rt, 'rt-snap-1')
        self.assertEqual(rows[0]['pty_id'], 'pty-1')
        self.assertEqual(rows[0]['worktree_id'], 'r::/tmp/w')
        self.assertEqual(rows[0]['instance_tokens'], ('inst-1',))
        self.assertEqual(rows[0]['pane_key'], 't1:l1')
        self.assertNotIn('title', rows[0])

        no_rt_term = dict(ok_term)
        no_rt_term.pop('_meta')
        rows_bad, rt_bad, prob_bad = fam.terminal_inventory_snapshot(Stub(no_rt_term))
        self.assertIsNone(rows_bad)
        self.assertEqual(prob_bad, 'terminal_runtime_missing')

        dead_restored = {
            'handle': 'term_dead-restored', 'incarnationId': None, 'ptyId': None,
            'connected': False, 'writable': False, 'orphaned': False, 'executionHostId': 'local',
            'worktreePath': '', 'worktreeId': 'r::/tmp/old', 'tabId': 't-dead', 'leafId': 'l-dead',
            'verdict': 'exited',
        }
        mixed_term = {'ok': True, '_meta': {'runtimeId': 'rt-snap-1'}, 'result': {
            'terminals': [dead_restored, ok_term['result']['terminals'][0]],
            'totalCount': 2, 'truncated': False, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'visualLayouts': [{'worktreePath': '/tmp/w',
                               'root': {'type': 'group', 'tabs': [{'tabId': 't1'}]}}],
        }}
        mixed_rows, mixed_rt, mixed_prob = fam.terminal_inventory_snapshot(Stub(mixed_term))
        self.assertIsNone(mixed_prob)
        self.assertEqual(mixed_rt, 'rt-snap-1')
        self.assertEqual([r['handle'] for r in mixed_rows], ['term_abc-1'])
        topo_rows, topo_tabs, topo_prob = fam.terminal_topology(Stub(mixed_term), runtime='rt-snap-1')
        self.assertIsNone(topo_prob)
        self.assertEqual([r['handle'] for r in topo_rows], ['term_abc-1'])
        self.assertEqual(topo_tabs, {'t1'})

        malformed_connected = {'ok': True, '_meta': {'runtimeId': 'rt-snap-1'}, 'result': {
            'terminals': [dead_restored, dict(ok_term['result']['terminals'][0], incarnationId=None)],
            'totalCount': 2, 'truncated': False, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
        }}
        bad_rows, _, bad_prob = fam.terminal_inventory_snapshot(Stub(malformed_connected))
        self.assertIsNone(bad_rows)
        self.assertIn('incomplete', bad_prob)

        ok_wt = {'ok': True, '_meta': {'runtimeId': 'rt-snap-1'}, 'result': {
            'worktrees': [{'id': 'r::/tmp/w::workspace:11111111-1111-4111-8111-111111111111',
                           'instanceId': '11111111-1111-4111-8111-111111111111',
                           'hostId': 'local', 'repoId': 'r', 'path': '/tmp/w',
                           'isMainWorktree': False, 'isArchived': False}],
            'totalCount': 1, 'truncated': False, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
        }}
        wts, wt_rt, wt_prob = fam.worktree_inventory_snapshot(Stub(ok_wt))
        self.assertIsNone(wt_prob)
        self.assertEqual(wt_rt, 'rt-snap-1')
        self.assertEqual(len(wts), 1)
        self.assertNotIn('display_name', wts[0])

        bad_wt = dict(ok_wt, result=dict(ok_wt['result'], worktrees=[dict(
            ok_wt['result']['worktrees'][0], worktreeInstanceId='22222222-2222-4222-8222-222222222222',
        )]))
        wts_contra, _, wt_prob_contra = fam.worktree_inventory_snapshot(Stub(bad_wt))
        self.assertIsNone(wts_contra)
        self.assertIn('contradictory', wt_prob_contra)

        trunc_wt = dict(ok_wt, result=dict(ok_wt['result'], truncated=True))
        wts_bad, _, wt_prob_bad = fam.worktree_inventory_snapshot(Stub(trunc_wt))
        self.assertIsNone(wts_bad)
        self.assertIn('incomplete', wt_prob_bad)

    def test_pod_objectives_preserves_authorized_pod_state_env_and_refuses_invalid(self):
        import om_pod_reads
        seen_envs = []

        def fake_run(argv, props, env, **kwargs):
            seen_envs.append(dict(env))
            return 0, b'{"schema":"pod-objectives/v1","objectives":[]}\n', b''

        native = fam.Native('os', run=fake_run)
        with patch.dict(os.environ, {'POD_STATE_HOME': '/var/tmp/custom-pod-state'}, clear=False):
            native.pod_objectives()
        self.assertEqual(seen_envs[-1].get('POD_STATE_HOME'), '/var/tmp/custom-pod-state')

        env_xdg = {k: v for k, v in os.environ.items() if k != 'POD_STATE_HOME'}
        env_xdg['XDG_STATE_HOME'] = '/var/tmp/custom-xdg-state'
        with patch.dict(os.environ, env_xdg, clear=True):
            native.pod_objectives()
        self.assertNotIn('POD_STATE_HOME', seen_envs[-1])
        self.assertEqual(seen_envs[-1].get('XDG_STATE_HOME'), '/var/tmp/custom-xdg-state')

        with patch.dict(os.environ, {'POD_STATE_HOME': 'relative/pod-state'}, clear=False):
            with self.assertRaises(om_pod_reads.Problem) as err:
                native.pod_objectives()
        self.assertEqual(err.exception.code, 'pod_state_home_invalid')

        live_native = fam.Native('os')
        with patch.dict(os.environ, {'POD_STATE_HOME': '/tmp/hidden-by-private-tmp'}, clear=False):
            with self.assertRaises(om_pod_reads.Problem) as err:
                live_native.pod_objectives()
        self.assertEqual(err.exception.code, 'pod_state_home_inaccessible')

    def test_pod_overlay_reset_uses_only_the_confined_host_hook(self):
        native = fam.Native('os')
        with patch.object(native, '_run_unit', return_value=(0, b'{"ended":[]}', b'')) as run:
            result = native.pod_overlay_end(
                'agy-gemini', observed_at=1_791_000_000.75, source='om-quota:fixture',
            )
        self.assertEqual(result, {'ok': True})
        run.assert_called_once_with(
            hb.pod_command('models', 'overlay', 'end', '--when', 'reset:agy-gemini',
                           '--at', '2026-10-03T04:00:00Z', '--source', 'om-quota:fixture', '--json'),
            [*hb.observe_props(),
             f'ReadWritePaths={hb.HOME / ".config/pod"} {hb.HOME / ".local/state/pod"}'],
            write=True, timeout=15.0,
        )

        with patch.object(native, '_run_unit', return_value=(0, b'{"ended":null}', b'')):
            self.assertFalse(native.pod_overlay_end(
                'codex', observed_at=1_791_000_000, source='om-quota:fixture',
            )['ok'])
        with patch.object(native, '_run_unit') as unexpected:
            for pool, observed_at, source in (
                ('all', 1_791_000_000, 'om-quota:fixture'),
                ('codex', float('inf'), 'om-quota:fixture'),
                ('claude-max', 1_791_000_000, '--all'),
            ):
                with self.subTest(pool=pool, observed_at=observed_at, source=source):
                    with self.assertRaises(ValueError):
                        native.pod_overlay_end(pool, observed_at=observed_at, source=source)
            unexpected.assert_not_called()

    def test_pod_pool_hold_and_bounded_config_read_run_confined_as_j3w1_and_redact(self):
        import types

        captured = []
        live_cfg = hb.HOME / '.config/pod/config.yaml'

        def fake_subprocess_run(argv, **kwargs):
            captured.append(list(argv))
            if 'config' in argv and '--json' in argv:
                unit = next(arg.split('=', 1)[1] for arg in argv if arg.startswith('--unit='))
                payload = json.dumps({
                    'path': str(live_cfg),
                    'status': 'ok',
                    'paused_agents': ['agy-claude'],
                    'paused_meta': {'agy-claude': {'agent': 'agy-claude', 'owner': 'ce-quota',
                                                   'reason': 'quota pause', 'until': None, 'ttl': None}},
                    'soft_drained_agents': [],
                })
                return types.SimpleNamespace(
                    returncode=0, stdout=payload.encode(), stderr=f'\nom-read-complete:{unit}:0\n'.encode(),
                )
            return types.SimpleNamespace(
                returncode=0,
                stdout=(f'Saved {live_cfg}: token {FAKE_KEY}\n').encode(),
                stderr=(f'warn {FAKE_KEY}\n').encode(),
            )

        native = fam.Native('os')
        secret_env = {
            'OPENAI_API_KEY': FAKE_KEY,
            'ANTHROPIC_API_KEY': FAKE_KEY,
            'POD_CONFIG_HOME': '/tmp/wrong-pod-config',
        }
        with (patch.dict(os.environ, secret_env, clear=False),
              patch.object(hb.subprocess, 'run', side_effect=fake_subprocess_run)):
            cfg_doc = native.eligible_routes(timeout=15.0, bounded_read=True)
            drained = native.pod_pool_hold('drain', 'agy-gemini', owner='ce-quota', reason='quota drain')
            paused = native.pod_pool_hold('pause', 'agy-claude', owner='ce-quota', reason='quota pause')
            timed = native.pod_pool_hold('pause', 'agy-gemini', owner='ce-quota', reason='agy 5-hour window empty', ttl=1800)
            unpaused = native.pod_pool_hold('unpause', 'agy-gemini', owner='ce-quota')

        self.assertIsInstance(cfg_doc, dict)
        self.assertEqual(cfg_doc['path'], str(live_cfg))
        self.assertEqual(cfg_doc['paused_agents'], ['agy-claude'])
        self.assertEqual(cfg_doc['paused_meta']['agy-claude']['owner'], 'ce-quota')
        self.assertTrue(drained['ok'])
        self.assertTrue(paused['ok'])
        self.assertTrue(timed['ok'])
        self.assertTrue(unpaused['ok'])
        self.assertEqual(drained['path'], str(live_cfg))
        self.assertEqual(drained['argv'], ['pod', 'models', '--drain', 'agy-gemini', '--owner', 'ce-quota', '--reason', 'quota drain'])
        self.assertEqual(paused['argv'], ['pod', 'models', '--pause', 'agy-claude', '--owner', 'ce-quota', '--reason', 'quota pause'])
        self.assertEqual(timed['argv'], ['pod', 'models', '--pause', 'agy-gemini', '--owner', 'ce-quota', '--reason', 'agy 5-hour window empty', '--ttl', '1800'])
        self.assertEqual(unpaused['argv'], ['pod', 'models', '--unpause', 'agy-gemini', '--owner', 'ce-quota'])
        self.assertNotIn(FAKE_KEY, drained['stdout'])
        self.assertNotIn(FAKE_KEY, drained['stderr'])
        self.assertEqual(len(captured), 5)

        # Call 0: bounded read-only `pod config --json` (no ReadWritePaths, RuntimeMaxSec bounded).
        read_cmd = captured[0]
        self.assertEqual(read_cmd[0], 'systemd-run')
        self.assertIn('--uid=' + hb.OWNER, read_cmd)
        self.assertIn('--property=ProtectHome=read-only', read_cmd)
        self.assertEqual([arg for arg in read_cmd if arg.startswith('--property=ReadWritePaths=')], [])
        self.assertTrue(any(arg.startswith('--property=RuntimeMaxSec=') for arg in read_cmd))
        self.assertIn('--property=TimeoutStopFailureMode=kill', read_cmd)
        self.assertNotIn('POD_CONFIG_HOME', ' '.join(read_cmd))
        self.assertEqual(read_cmd[-2:], ['config', '--json'])

        # Calls 1..3: narrowed AGY pool holds (write access strictly to ~/.config/pod).
        for cmd, expected_tail in zip(
            captured[1:],
            (
                ['models', '--drain', 'agy-gemini', '--owner', 'ce-quota', '--reason', 'quota drain'],
                ['models', '--pause', 'agy-claude', '--owner', 'ce-quota', '--reason', 'quota pause'],
                ['models', '--pause', 'agy-gemini', '--owner', 'ce-quota', '--reason', 'agy 5-hour window empty', '--ttl', '1800'],
                ['models', '--unpause', 'agy-gemini', '--owner', 'ce-quota'],
            ),
        ):
            self.assertEqual(cmd[0], 'systemd-run')
            self.assertIn('--uid=' + hb.OWNER, cmd)
            self.assertIn('--gid=' + hb.OWNER, cmd)
            self.assertIn('--property=ProtectSystem=strict', cmd)
            self.assertIn('--property=ProtectHome=read-only', cmd)
            self.assertIn('--property=NoNewPrivileges=yes', cmd)
            self.assertIn('--property=PrivateTmp=yes', cmd)
            rw_props = [arg for arg in cmd if arg.startswith('--property=ReadWritePaths=')]
            self.assertEqual(rw_props, ['--property=ReadWritePaths=' + str(hb.HOME / '.config/pod')])
            self.assertIn('--setenv=HOME=' + str(hb.HOME), cmd)
            self.assertIn('--setenv=USER=' + hb.OWNER, cmd)
            self.assertIn('--setenv=XDG_CONFIG_HOME=' + str(hb.HOME / '.config'), cmd)
            self.assertIn('--setenv=PATH=' + hb.ROOT_PATH, cmd)
            joined = ' '.join(cmd)
            self.assertNotIn('OPENAI_API_KEY', joined)
            self.assertNotIn('ANTHROPIC_API_KEY', joined)
            self.assertNotIn('POD_CONFIG_HOME', joined)
            self.assertNotIn(FAKE_KEY, joined)
            sep = cmd.index('--')
            inner = cmd[sep + 1:]
            self.assertEqual(inner[0:4], ['/bin/sh', '-c', inner[2], 'om-pod'])
            self.assertEqual(inner[4], str(hb.HOME / '.local/bin/pod'))
            self.assertEqual(inner[5:], expected_tail)

        for bad in (
            lambda: native.pod_pool_hold('enable', 'agy-gemini', owner='ce-quota'),
            lambda: native.pod_pool_hold('overlay', 'agy-gemini', owner='ce-quota'),
            lambda: native.pod_pool_hold('pause', 'all', owner='ce-quota'),
            lambda: native.pod_pool_hold('pause', 'claude', owner='ce-quota'),
            lambda: native.pod_pool_hold('pause', 'codex', owner='ce-quota'),
            lambda: native.pod_pool_hold('pause', 'antigravity', owner='ce-quota'),
            lambda: native.pod_pool_hold('pause', 'agy-gemini', owner=''),
            lambda: native.pod_pool_hold('pause', 'agy-gemini', owner='BAD OWNER'),
            lambda: native.pod_pool_hold('unpause', 'agy-gemini', owner='ce-quota', reason='quota pause'),
            lambda: native.pod_pool_hold('unpause', 'agy-gemini', owner='ce-quota', ttl=60),
            lambda: native.pod_pool_hold('drain', 'agy-gemini', owner='ce-quota', ttl=60),
            lambda: native.pod_pool_hold('pause', 'agy-gemini', owner='ce-quota', ttl=0),
            lambda: native.pod_pool_hold('pause', 'agy-gemini', owner='ce-quota', ttl=-10),
            lambda: native.pod_pool_hold('pause', 'agy-gemini', owner='ce-quota', ttl=True),
            lambda: native.pod_pool_hold('pause', 'agy-gemini', owner='ce-quota', ttl=86400 * 30),
            lambda: native.pod_pool_hold('drain', 'agy-gemini', owner='ce-quota', reason='owner=evil quota drain'),
            lambda: native.pod_pool_hold('drain', 'agy-gemini', owner='ce-quota', timeout=0),
            lambda: native.pod_pool_hold('drain', 'agy-gemini', owner='ce-quota', timeout=120),
            lambda: native.eligible_routes(timeout=0, bounded_read=True),
        ):
            with self.assertRaises(ValueError):
                bad()


if __name__ == '__main__':
    unittest.main()
