"""#1166: coordinators come back fenced in place, on their own session and with their own Run."""
from __future__ import annotations

import support  # noqa: F401
import contextlib
import dataclasses
import io
import json
import os
import pathlib
import runpy
import shlex
import tempfile
import unittest
from functools import partial
from types import SimpleNamespace
from unittest.mock import patch

import ce_admin  # noqa: E402
import ce_admin_store as st  # noqa: E402
import ce_coordinator_launch as cl  # noqa: E402
import ce_core as c  # noqa: E402
import ce_orca_restart as restart  # noqa: E402
import ce_orca_resume as resume  # noqa: E402
import ce_orca_status_prune as saved_profile  # noqa: E402
import ce_pod_reads as pod_reads  # noqa: E402
import ce_roles_thin as roles  # noqa: E402
import ce_start_ready as ready  # noqa: E402
from test_seat_report import RT1, CoordinatorRegistry, OrcaRuns  # noqa: E402

CLAUDE = {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium'}
CODEX = {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'medium'}
SESSION = '11111111-1111-4111-8111-111111111111'
OTHER_SESSION = '22222222-2222-4222-8222-222222222222'
RUN, OTHER_RUN = 'run_seat1166', 'run_other1166'
OLD, PANE, ELSEWHERE = 'term_old-1', 'term_coord-1', 'term_elsewhere-1'
BOOT = 'boot-1166'
PLACEMENT = ['inst-1166', None, None]
RULE = '\u2500' * 40
BINDING_KEYS = ('handle', 'incarnationId', 'ptyId', 'worktreeId', 'worktreePath', 'tabId', 'leafId')


def _binding(handle='term_coord-1', worktree='/home/j3w1/worktrees/os/issue-1166', inc='inc-1'):
    return {'handle': handle, 'incarnationId': inc, 'ptyId': 'pty-1', 'worktreeId': 'wt-1', 'worktreePath': worktree,
            'tabId': 'tab-1', 'leafId': 'leaf-1'}


def _fake_proc(root: pathlib.Path, pid: int, *, uid: int, cmdline: list[str],
               start_ticks: str = '12345', fds: dict[str, str] | None = None):
    pdir = root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    # Minimal Linux /proc/<pid>/stat format: pid (comm) S ppid pgrp session tty_nr tpgid flags
    # minflt cminflt majflt cmajflt utime stime cutime cstime priority nice num_threads itrealvalue starttime ...
    fields = [
        'S', '1', str(pid), str(pid), '0', '-1', '0',
        '0', '0', '0', '0', '0', '0', '0', '0',
        '20', '0', '1', '0', str(start_ticks), '0', '0',
    ]
    (pdir / 'stat').write_text(f'{pid} (codex) ' + ' '.join(fields) + '\n')
    (pdir / 'cmdline').write_bytes(b'\x00'.join(s.encode() for s in cmdline) + b'\x00')
    fddir = pdir / 'fd'
    fddir.mkdir(exist_ok=True)
    for name, target in (fds or {}).items():
        os.symlink(target, fddir / name)
    return pdir


class Desk(OrcaRuns):
    """Orca, Pod and the provider processes of one coordinator worktree as one changing state.

    Typing `/exit` ends the pane's provider, and typing the start command runs it as the launcher does: it consumes the
    real handoff and publishes a real receipt. `exits` and `starts` say what the next of each does instead."""

    def __init__(self, registry, worktree):
        super().__init__(registry)
        self.worktree, self.processes, self.drafts = worktree, {}, {}
        self.exits, self.starts, self.made, self.agents = 'shell', 'runs', 0, None
        self.role_holds, self.issues = [], {1166: {'number': 1166, 'state': 'OPEN', 'labels': [{'name': 'ready'}]}}
        self.rows = [pod_reads.Row('issue-1166', 'j3w1/os', worktree=str(worktree), branch='orca/issue-1166',
                                   run=RUN)]

    def provider(self, handle, argv, *, scope=True):
        """Run a provider in this pane. Without `scope` it lacks the role environment too, as Orca restores one."""
        self.made += 1
        self.processes[handle] = {'pid': 5000 + self.made, 'start_ticks': str(self.made), 'argv': argv, 'scope': scope}
        agent = 'codex' if 'codex' in argv[0] else 'claude'
        self.panes[handle].update(agentIdentity=agent, connected=True)

    def end(self, handle, how):
        self.processes.pop(handle, None)
        if how == 'gone':
            self.panes.pop(handle)
        else:
            self.panes[handle].update(agentIdentity=None, connected=how == 'shell')

    def start(self, handle, command):
        words = shlex.split(command)
        path = cl.coordinator_handoff_path(self.worktree, handle)
        handoff = roles.read_status_file(path)
        self.last_handoff = handoff
        assert handoff['ticket'] == words[words.index('--launch-ticket') + 1], words
        path.unlink()
        route, session = handoff['route'], handoff.get('resume_session')
        self.provider(handle, fenced_argv(route, session))
        process = {key: self.processes[handle][key] for key in ('pid', 'start_ticks')}
        binding = {key: self.panes[handle][key] for key in BINDING_KEYS}
        write_receipt(self.worktree, binding, route, process=process, provider_session=session,
                      objective=handoff.get('objective'), run=handoff.get('run'),
                      **{key: handoff.get(key) for key in ('route_switch', 'reserved_tier', 'step_tier', 'lead_run')})

    def screen(self, handle):
        pane, draft = self.panes[handle], self.drafts.get(handle, '')
        if not pane['agentIdentity']:
            return ['', f'~/{self.worktree.relative_to(c.HOME)} \ue0b0  orca/issue-1166 \ue0b0' + (' ' + draft if draft else '')]
        if pane['agentIdentity'] == 'codex':
            argv = self.processes[handle]['argv']
            session = argv[argv.index('resume') + 1] if 'resume' in argv else SESSION
            return ['\u203a' + (' ' + draft if draft else ''), f'gpt-6.3-astra medium \u00b7 {session} \u00b7 100% left']
        return [RULE, '\u276f' + (' ' + draft if draft else ''), RULE, '  status']

    def typed(self, handle, text):
        if text == '/exit':
            if self.exits != 'slow':
                self.end(handle, self.exits)
        elif 'ce-coordinator-launch' in text:
            if self.starts in ('runs', 'runs, unanswered'):
                self.start(handle, text)
            if self.starts != 'runs':
                return {'ok': False, 'outage': True, 'code': 'orca_timeout', '_meta': {'runtimeId': self.runtime}}
        return self.reply(send={'handle': handle, 'accepted': True, 'prompt': {'stages': ['turn_started']}})

    def orca(self, *words, write=False, **options):
        command = words[:2]
        value = lambda flag: words[words.index(flag) + 1]
        scope = {'totalCount': 1, 'truncated': False, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
        tree = {'id': 'wt-1', 'instanceId': 'inst-1166', 'hostId': 'local', 'repoId': 'repo-1', 'path': str(self.worktree),
                'isMainWorktree': False, 'isArchived': False, 'branch': 'refs/heads/orca/issue-1166',
                'displayName': 'Coordinators come back'}
        answers = {
            ('worktree', 'list'): lambda: self.reply(worktrees=[tree], **scope),
            ('worktree', 'show'): lambda: self.reply(worktree=tree),
            ('worktree', 'ps'): lambda: self.reply(worktrees=[], **scope),
            ('orchestration', 'worker-list'): lambda: self.reply(
                workers=[], scope={'source': 'all'}, page={'limit': 100, 'total': 0, 'hasMore': False, 'nextCursor': None}),
            ('agent', 'list'): lambda: self.reply(**dict(scope, totalCount=len(self.sessions())), agents=self.sessions()),
            ('terminal', 'wait'): lambda: self.reply(wait={'satisfied': True, 'blockedReason': None}),
            ('terminal', 'read'): lambda: self.reply(terminal={
                'handle': value('--terminal'), 'source': 'screen', 'truncated': False, 'limited': False,
                'status': 'running', 'tail': self.screen(value('--terminal'))}),
            ('terminal', 'rename'): lambda: self.reply(terminal={}),
        }
        effects = {
            ('terminal', 'send'): lambda: self.typed(value('--terminal'), value('--text')),
            ('terminal', 'create'): self.create,
            ('terminal', 'close'): lambda: self.reply(close={'handle': self.panes.pop(value('--terminal'))['handle']}),
        }
        if command not in answers and command not in effects:
            return super().orca(*words, write=write, **options)
        self.calls.append(words)
        early = self.before[command](words) if command in self.before else None
        if early is not None:
            return early
        assert command in answers or write, f'{command} changes Orca, so it must be a write.'
        return (answers.get(command) or effects[command])()

    def sessions(self):
        return self.agents if self.agents is not None else [
            {'kind': 'terminal', 'hostId': 'local', 'state': 'idle', 'agent': pane['agentIdentity'],
             'worktreeId': pane['worktreeId'], 'paneKey': f"{pane['tabId']}:{pane['leafId']}",
             'orcaSessionId': f'99999999-9999-4999-8999-{index:012d}'}
            for index, pane in enumerate(self.panes.values()) if pane['agentIdentity']]

    def create(self):
        self.made += 1
        tag = f'new-{self.made}'
        pane = self.pane('term_' + tag, str(self.worktree), incarnationId='inc-' + tag, ptyId='pty-' + tag,
                         tabId='tab-' + tag, leafId='leaf-' + tag, agentIdentity=None, title='')
        return self.reply(terminal=dict(pane))

    def pod_objectives(self):
        return self.rows

    def call(self, argv, *, write=False, **_):
        """The confined command reads: Pod's configuration and one GitHub issue."""
        assert not write, argv
        if argv[-2:] == ['config', '--json']:
            return 0, json.dumps({'role_holds': self.role_holds, 'paused_agents': []}).encode(), b''
        if argv[:3] == ['gh', 'issue', 'view']:
            issue = self.issues.get(int(argv[3]))
            return (0, json.dumps(issue).encode(), b'') if issue else (1, b'', b'HTTP 502')
        raise AssertionError(f'Unexpected command: {argv}')

    def sent(self):
        texts = [words[words.index('--text') + 1] for words in self.calls if words[:2] == ('terminal', 'send')]
        return [text.partition(' --launch-ticket')[0].rpartition('/')[2] if 'ticket' in text else text for text in texts]

    def closed(self):
        return [words[words.index('--terminal') + 1] for words in self.calls if words[:2] == ('terminal', 'close')]


def fenced_argv(route, session):
    """What the launcher runs: the role's MCP fence, and the session for a Claude or any resumed conversation."""
    if route['agent'] == 'claude':
        settings = json.dumps(roles.statusline_settings({'project': 'os', 'status_task': 'issue-1166',
                                                         'status_nonce': session.replace('-', '')}), sort_keys=True)
        return ['/usr/bin/claude', '--model', route['model'], '--effort', route['effort'], '--settings', settings,
                '--resume', session, *roles.role_mcp_flags('coordinator', 'claude')]
    return ['/usr/bin/codex', *(['resume', session] if session else []),
            *cl.codex_start_arguments('', route['model'], route['effort'])[1:], *roles.role_mcp_flags('coordinator', 'codex')]


def write_receipt(worktree, binding, route, *, process=None, **bound):
    path = cl.coordinator_status_path(worktree, binding['handle'])
    witness = {'pid': 4000, 'start_ticks': '4'}
    written = cl.write_coordinator_launch(
        path, binding, process or {'pid': 3999, 'start_ticks': '3'}, witness, route, PLACEMENT,
        {'tty': 1, 'dev': 1, 'ino': 1, 'session': witness}, '/usr/bin/' + route['agent'],
        **{key: value for key, value in bound.items() if value is not None})
    assert written, 'The receipt was not published.'
    return path


class CoordinatorDesk(unittest.TestCase):
    """One open objective and its worktree on the changing Orca above, with this host's processes kept out."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = pathlib.Path(folder.name)
        self.worktree = self.home / 'worktrees/os/issue-1166'
        self.worktree.mkdir(parents=True)
        self.manifests = []
        self.desk = desk = Desk(CoordinatorRegistry(self.home), self.worktree)
        # Pod's own log, found through this home alone: the caller's state folders are the real host's.
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in ('POD_STATE_HOME', 'XDG_STATE_HOME'):
            os.environ.pop(name, None)
        log = self.home / '.local/state/pod/objectives/j3w1--os/issue-1166.jsonl'
        log.parent.mkdir(parents=True)
        log.write_text(json.dumps({'kind': 'objective', 'id': 'issue-1166', 'repository': 'j3w1/os', 'source': {
            'kind': 'issue', 'repository': 'j3w1/os', 'number': 1166, 'title': 'Coordinators come back',
            'digest': '0' * 64}}) + '\n')

        def provider(pane, *, role, allow_unfenced=False, **_options):
            process = desk.processes.get(pane['handle'])
            if process is None:
                raise roles._rebind_hold('process_unverified', 'No provider.')
            if not process['scope'] and not allow_unfenced:
                raise roles._rebind_hold('launch_unverified', 'No role scope.')
            return {key: process[key] for key in ('pid', 'start_ticks')}, list(process['argv'])

        def unused(pane, session, **_options):
            if pane['handle'] in desk.processes or any(session and session in word for row in desk.processes.values()
                                                       for word in row['argv']):
                raise roles.RoleProblem('waiting', 'tab_process_alive', 'It still runs.')

        running = lambda pid, **_: next((row for row in desk.processes.values() if row['pid'] == pid), None)
        for target, name, value in (
                (c, 'HOME', self.home), (c, 'uidgid', lambda: (os.getuid(), os.getgid())),
                (roles, 'CLAUDE_STATUS_DIR', self.home / 'status'), (cl, 'boot_id', lambda: BOOT),
                (cl, '_is_registered_repo', lambda _project: True), (cl, '_process_positively_dead', lambda *_a, **_k: True),
                (cl, '_resolve_coordinator_executable', lambda agent, *_a, **_k: '/usr/bin/' + agent),
                (cl, 'coordinator_workspace', lambda *_a: ({}, PLACEMENT)),
                (cl, 'COORDINATOR_EXIT_TIMEOUT', 0), (cl, 'COORDINATOR_FENCE_WAIT_MS', 1),
                (cl, '_prove_coordinator_session_absent', lambda _worktree, session, **_k: not any(
                    session in word for row in desk.processes.values() for word in row['argv'])),
                (roles, 'prove_tab_unused', unused), (saved_profile, '_as_owner', desk.saved_profile),
                (roles, 'agent_executable', lambda agent: '/usr/bin/' + agent), (roles, '_reopened_provider', provider),
                (roles, '_rebind_live_process', running), (roles, '_prove_idle_shell_process', lambda *_a, **_k: {}),
                (restart, '_current_claude_session', lambda *_a: None),
                (resume, '_manifests', lambda _root: self.manifests), (resume, '_OWNER_UID', os.getuid())):
            change = patch.object(target, name, value)
            change.start()
            self.addCleanup(change.stop)
        reader = desk.registry.reader()
        reader.start()
        self.addCleanup(reader.stop)

    def restored(self, route=CLAUDE, *, handle=PANE, session=SESSION, holder=OLD, **bound):
        """After a restart: Orca reopened the conversation without its fence, and the Run still names the old pane."""
        desk = self.desk
        desk.pane(handle, str(self.worktree))
        argv = (['/usr/bin/claude', '--resume', session] if route['agent'] == 'claude'
                else ['/usr/bin/codex', 'resume', session])
        desk.provider(handle, argv, scope=False)
        desk.run(RUN, holder, 4, 'tab-old:leaf-old')
        self.receipt(OLD, route, **{'provider_session': session, 'objective': 'issue-1166', 'run': RUN, **bound})
        return desk

    def receipt(self, handle, route=CLAUDE, **bound):
        return write_receipt(self.worktree, _binding(handle, str(self.worktree)), route, **bound)

    def recover(self, **options):
        out = cl.recover_restored_coordinators(self.desk, **options)
        self.assertLessEqual(len(out['items']), 1, out)
        return out, (out['items'] or [None])[0]

    def assertBack(self, item, code):
        self.assertEqual({key: item.get(key) for key in ('status', 'code', 'fenced', 'associated')},
                         {'status': 'back', 'code': code, 'fenced': True, 'associated': True}, item)
        self.assertEqual(self.desk.runs[RUN]['coordinator_handle'], item['handle'])
        self.assertIn(item['handle'], roles.run_coordinator_handles(RUN))
        receipt = roles.read_status_file(cl.coordinator_status_path(self.worktree, item['handle']))
        self.assertEqual((receipt['provider_session'], receipt['objective'], receipt['run']), (SESSION, 'issue-1166', RUN))

    def live_receipt(self, handle=PANE, route=CLAUDE, **bound):
        """The receipt that the launcher wrote for exactly the pane that is open now."""
        binding = {key: self.desk.panes[handle][key] for key in BINDING_KEYS}
        return write_receipt(self.worktree, binding, route, **bound)

    def created(self):
        return [words for words in self.desk.calls if words[:2] == ('terminal', 'create')]

    def assertUntouched(self, item, code):
        """Held, and nothing typed, opened, closed or bound."""
        self.assertEqual((item['status'], item['code']), ('held', code), item)
        self.assertEqual((self.desk.sent(), self.desk.closed(), self.desk.uses()), ([], [], []))
        self.assertNotIn(('terminal', 'create'), [words[:2] for words in self.desk.calls])

    def sealed(self, session, handle=OLD):
        worktree = str(self.worktree)
        return {'kind': 'coordinator', 'project': 'os', 'worktree': worktree, 'handle': handle, 'session': session,
                'binding': {'run': RUN, 'objective': {'repository': 'j3w1/os', 'objective': 'issue-1166',
                                                      'worktree': worktree, 'branch': 'orca/issue-1166', 'run': RUN}}}


class DispatchingLeadVerifierTests(CoordinatorDesk):
    """#1254: Pod asks who launched the coordinator of a closing objective; real receipts and Pod's own log answer."""

    LEAD = 'run_lead1254'

    def setUp(self):
        super().setUp()
        self.log(worktree=str(self.worktree))

    def log(self, **changes):
        row = {'kind': 'objective', 'n': 0, 'at': '2026-12-22T03:22:18Z', 'id': 'issue-1166',
               'repository': 'j3w1/os', 'run': RUN, **changes}
        path = self.home / 'pod/objectives/j3w1--os/issue-1166.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(row) + '\n')

    def ask(self, handle=OLD, **changes):
        request = {'schema': 'pod-authorization/v1', 'action': 'dispatching-lead', 'repository': 'j3w1/os',
                   'objective': 'issue-1166', 'run': RUN, **changes}
        stdout = io.StringIO()
        with patch.dict(os.environ, {'POD_STATE_HOME': str(self.home / 'pod'), 'ORCA_TERMINAL_HANDLE': handle}), \
                patch('sys.stdin', io.TextIOWrapper(io.BytesIO(json.dumps(request).encode()))), \
                patch('sys.stdout', stdout):
            runpy.run_path(str(support.ROOT / 'kit/bin/ce-pod-verifier'), run_name='__main__')
        return request, json.loads(stdout.getvalue())

    def assertLead(self, lead, handle=OLD):
        request, verdict = self.ask(handle)
        self.assertEqual(verdict, {**request, 'verified': True, 'lead_run': lead})

    def assertUnrecorded(self, handle=OLD, **changes):
        request, verdict = self.ask(handle, **changes)
        self.assertEqual(verdict, {**request, 'verified': False, 'reason': 'dispatching_lead_unrecorded'})

    def test_the_closing_panes_own_receipt_names_the_lead_also_after_a_drop(self):
        self.receipt(OLD, objective='issue-1166', lead_run=self.LEAD)
        self.assertLead(self.LEAD)
        self.log(worktree=str(self.worktree), dropped='released')
        self.assertLead(self.LEAD)

    def test_a_fenced_restart_keeps_the_lead_in_the_same_and_in_a_new_pane(self):
        for exits, code in (('shell', 'fenced_in_place'), ('gone', 'fenced_session_resumed')):
            with self.subTest(code=code):
                self.setUp()
                self.restored(lead_run=self.LEAD)
                self.desk.exits = exits
                item = self.recover()[1]
                self.assertBack(item, code)
                self.assertLead(self.LEAD, item['handle'])

    def test_a_watch_restart_copies_the_lead_of_the_pane_that_held_the_run(self):
        for lead in (self.LEAD, None):
            with self.subTest(lead=lead):
                self.setUp()
                self.desk.run(RUN, OLD, 4, 'tab-old:leaf-old')
                self.receipt(OLD, CODEX, objective='issue-1166', run=RUN, lead_run=lead)
                native = lambda *words, **_: self.desk.orca(*words, write=True)['result']
                with patch('ce_orca_names.orca', side_effect=native):
                    launched = cl.prepare_watch_restart_pane(
                        self.worktree, CODEX, objective='issue-1166', run_id=RUN, wait_ms=0)
                handle = launched['terminal']['handle']
                self.assertNotEqual(handle, OLD)
                self.assertLead(lead, handle) if lead else self.assertUnrecorded(handle)

    def test_a_quota_fallback_copies_the_lead_of_the_pane_that_held_the_run(self):
        """Both fallback resumes: Watch's owner unit and the coordinator resume command."""
        status = {'objective': 'issue-1166', 'state': 'open', 'run': RUN, 'coordinator_refusals': [
            {'objective': 'issue-1166', 'run': RUN, 'terminal': OLD, 'fact': 2, 'why': 'usage limit reached', 'at': 1}]}
        refused = {'refused_reason': 'usage limit reached', 'refused_agent': 'claude'}
        routes = dict(selected=CODEX, reserved_tier='standard', step_index=2)
        for resume_by in (
                lambda native: cl.prepare_quota_resume(self.worktree, objective='issue-1166', run_id=RUN, prior_route=CLAUDE,
                                                       native=native, **refused),
                lambda native: cl.resume_coordinator(self.worktree, native=native, send_prompt=False, wait_ms=0,
                                                     pod_status_reader=lambda _: status, **refused)):
            with self.subTest():
                self.setUp()
                self.desk.run(RUN, OLD, 4, 'tab-old:leaf-old')
                self.receipt(OLD, CLAUDE, objective='issue-1166', run=RUN, lead_run=self.LEAD)
                native = lambda *words, **_: self.desk.orca(*words, write=True)['result']
                with patch.object(cl, 'select_coordinator_recovery_route', return_value=routes), \
                        patch.object(cl, '_coordinator_objective_tier_inputs', return_value=('standard', ())), \
                        patch('ce_orca_names.orca', side_effect=native):
                    launched = resume_by(None)
                self.assertNotEqual(launched['terminal']['handle'], OLD)
                self.assertLead(self.LEAD, launched['terminal']['handle'])

    def test_a_pane_that_orca_restored_keeps_the_lead_when_a_resume_adopts_it(self):
        """Review a4.1: an adopted pane has a new handle and no receipt, and a later fallback starts from it."""
        for lead in (self.LEAD, None):
            with self.subTest(lead=lead):
                self.setUp()
                self.receipt(OLD, provider_session=SESSION, objective='issue-1166', lead_run=lead)
                self.receipt(ELSEWHERE, objective='issue-1166', lead_run='run_earlierjob')
                desk = self.desk
                desk.pane(PANE, str(self.worktree))
                desk.provider(PANE, ['/usr/bin/claude', '--resume', SESSION], scope=False)
                desk.run(RUN, OLD, 4, 'tab-old:leaf-old')
                status = {'objective': 'issue-1166', 'state': 'open', 'run': RUN, 'coordinator_refusals': []}
                native = lambda *words, **_: desk.orca(*words, write=True)['result']
                with patch.object(cl, '_coordinator_objective_tier_inputs', return_value=('standard', ())), \
                        patch.object(cl, 'select_coordinator_recovery_route') as select, \
                        patch('ce_orca_names.orca', side_effect=native):
                    select.return_value = dict(selected=CLAUDE, reserved_tier='standard', step_index=1)
                    adopted = cl.resume_coordinator(self.worktree, pod_status_reader=lambda _: status, wait_ms=0)
                    self.assertEqual((adopted['action'], adopted['terminal']['handle']), ('reuse_restored', PANE))
                    desk.run(RUN, PANE, 5)
                    self.assertLead(lead, PANE) if lead else self.assertUnrecorded(PANE)
                    self.assertUnrecorded(PANE, run=OTHER_RUN)
                    select.return_value = dict(selected=CODEX, reserved_tier='standard', step_index=2)
                    fallback = cl.prepare_quota_resume(
                        self.worktree, objective='issue-1166', run_id=RUN, prior_route=CLAUDE,
                        refused_reason='usage limit reached', refused_agent='claude', seen=(PANE,),
                        pod_status_reader=lambda _: status)
                handle = fallback['terminal']['handle']
                self.assertNotIn(handle, (OLD, PANE))
                self.assertLead(lead, handle) if lead else self.assertUnrecorded(handle)

    def test_a_watch_fallback_from_a_restored_pane_nobody_adopted_keeps_the_lead(self):
        """Review a5.1: Watch names the restored pane, which has no record, while the Run still names the old one."""
        for lead in (self.LEAD, None):
            with self.subTest(lead=lead):
                self.setUp()
                self.receipt(OLD, provider_session=SESSION, objective='issue-1166', lead_run=lead)
                self.receipt(ELSEWHERE, objective='issue-1166', lead_run='run_earlierjob')
                desk = self.desk
                desk.pane(PANE, str(self.worktree))
                desk.provider(PANE, ['/usr/bin/claude', '--resume', SESSION], scope=False)
                desk.run(RUN, OLD, 4, 'tab-old:leaf-old')
                native = lambda *words, **_: desk.orca(*words, write=True)['result']
                with patch.object(cl, 'select_coordinator_recovery_route',
                                  return_value=dict(selected=CODEX, reserved_tier='standard', step_index=2)), \
                        patch('ce_orca_names.orca', side_effect=native):
                    fallback = cl.prepare_quota_resume(
                        self.worktree, objective='issue-1166', run_id=RUN, prior_handle=PANE, prior_route=CLAUDE,
                        refused_reason='usage limit reached', refused_agent='claude')
                self.assertEqual(desk.closed(), [PANE])
                handle = fallback['terminal']['handle']
                self.assertLead(lead, handle) if lead else self.assertUnrecorded(handle)

    def test_an_earlier_jobs_lead_is_never_named_even_after_recovery(self):
        """Review a2.1: recovery adds the Run to a first start that no verified lead ordered."""
        for ends, code in ((True, 'fenced_in_place'), (False, 'already_live')):
            with self.subTest(code=code):
                self.setUp()
                self.receipt(ELSEWHERE, objective='issue-1166', lead_run=self.LEAD)
                self.receipt('term_elsewhere-2', lead_run=self.LEAD)
                desk = self.desk
                desk.pane(PANE, str(self.worktree))
                desk.run(RUN, PANE, 4)
                desk.provider(PANE, ['/usr/bin/claude', '--resume', SESSION] if ends else fenced_argv(CLAUDE, SESSION),
                              scope=not ends)
                process = {key: desk.processes[PANE][key] for key in ('pid', 'start_ticks')}
                self.live_receipt(process=process, provider_session=SESSION, objective='issue-1166')
                self.assertUnrecorded(PANE)
                item = self.recover()[1]
                self.assertEqual(item['code'], code, item)
                receipt = roles.read_status_file(cl.coordinator_status_path(self.worktree, item['handle']))
                self.assertEqual(receipt['run'], RUN)
                self.assertUnrecorded(item['handle'])

    def test_a_pane_without_its_own_matching_lead_is_no_verdict(self):
        self.assertUnrecorded()
        for bound in ({'objective': 'issue-1166'},  # the previous release, or a start no verified lead ordered
                      {'lead_run': self.LEAD},  # a start without an issue
                      {'objective': 'issue-1165', 'lead_run': self.LEAD},
                      {'objective': 'issue-1166', 'run': OTHER_RUN, 'lead_run': self.LEAD},
                      {'objective': 'issue-1166', 'lead_run': RUN}):
            with self.subTest(bound=bound):
                self.receipt(OLD, **bound)
                self.assertUnrecorded()
        self.receipt(PANE, objective='issue-1166', lead_run=self.LEAD)
        self.assertUnrecorded()
        self.assertLead(self.LEAD, PANE)
        cl.coordinator_status_path(self.worktree, PANE).write_text('{')
        self.assertUnrecorded(PANE)
        self.assertUnrecorded('not a handle')

    def test_pods_own_log_must_bind_the_objective_run_and_worktree(self):
        self.receipt(OLD, objective='issue-1166', lead_run=self.LEAD)
        self.assertUnrecorded(run=OTHER_RUN)
        self.assertUnrecorded(objective='issue-1167')
        self.assertUnrecorded(repository='j3w1/theme')
        for changes in ({'run': OTHER_RUN}, {'repository': 'j3w1/theme'}, {'worktree': None},
                        {'worktree': str(self.home / 'worktrees/os/issue-1')}):
            with self.subTest(changes=changes):
                self.log(**{'worktree': str(self.worktree), **changes})
                self.assertUnrecorded()

    def test_a_request_cannot_bring_its_own_verdict(self):
        self.receipt(OLD, objective='issue-1166', lead_run=self.LEAD)
        for changes in ({'lead_run': 'run_mine'}, {'verified': True}, {'run': None}, {'repository': 'local-0123456789abcdef'}):
            with self.subTest(changes=changes):
                self.assertEqual(self.ask(**changes)[1]['reason'], 'unsupported_request')


class CoordinatorRecovery1166Tests(CoordinatorDesk):
    """Boot and restart recovery of one open objective, on real receipts, handoffs, argv proofs and Run readbacks."""

    def test_live_receipt_from_another_job_never_reserves_the_new_jobs_tier(self):
        self.desk.pane(PANE, str(self.worktree))
        for effort, issue_tier in (('medium', 'complex'), ('high', 'standard')):
            with self.subTest(effort=effort):
                path = self.live_receipt(route=dict(CODEX, effort=effort), objective='issue-1165', run=OTHER_RUN)
                receipt = roles.read_status_file(path)
                route = cl._receipt_recovery_route(receipt, objective='issue-1166', run=RUN)
                pane = {'route': route, 'receipt': receipt, 'reserved_tier': cl._route_reserved_tier(route)}
                self.assertIsNone(pane['reserved_tier'])
                self.assertIsNone(route)
                self.assertEqual(cl._coordinator_resume_tier(pane, route, issue_tier), issue_tier)

    def test_agent_only_codex_adoption_does_not_claim_the_selected_model(self):
        self._adopt_unknown_codex()

    def test_archived_codex_from_another_job_cannot_supply_the_adopted_model(self):
        self.receipt(OLD, CODEX, objective='issue-1165', run=OTHER_RUN)
        self._adopt_unknown_codex()

    def _adopt_unknown_codex(self):
        desk = self.desk
        desk.pane(PANE, str(self.worktree))
        desk.provider(PANE, ['/usr/bin/codex', 'resume', SESSION], scope=False)
        desk.run(RUN, PANE, 4)
        status = {'state': 'open', 'objective': 'issue-1166', 'run': RUN, 'coordinator_refusals': []}
        native = lambda *words, **_: desk.orca(*words, write=True)['result']
        selection = dict(selected=CODEX, reserved_tier='standard', step_index=2)
        with patch.object(cl, '_coordinator_objective_tier_inputs', return_value=('standard', ())), \
                patch.object(cl, 'select_coordinator_recovery_route', return_value=selection), \
                patch('ce_orca_names.orca', side_effect=native):
            result = cl.resume_coordinator(self.worktree, pod_status_reader=lambda _: status, wait_ms=0)
        self.assertEqual(result['action'], 'reuse_restored')
        marker = roles.read_status_file(cl.coordinator_adopted_path(self.worktree, PANE))
        self.assertEqual((result['route'], result['prior_route'], marker['route']), (None, None, None))
        self.assertIsNone(result['selection']['selected'])
        prompt, = desk.sent()
        self.assertIn('pod resume --objective issue-1166', prompt)
        self.assertNotIn('gpt-6.3-astra', prompt)
        self.assertNotIn('Previous step', prompt)

    def test_foreign_receipt_still_blocks_a_duplicate_start(self):
        self.desk.pane(PANE, str(self.worktree))
        self.desk.provider(PANE, fenced_argv(CODEX, SESSION))
        foreign = roles.read_status_file(self.live_receipt(route=CODEX, objective='issue-1165', run=OTHER_RUN))
        with patch.object(cl, '_worktree_open_objective_run', return_value=None), \
                patch.object(cl, 'read_coordinator_launch', return_value=foreign), \
                self.assertRaisesRegex(cl.Refused, 'coordinator_active'):
            cl.start_guarded_coordinator(self.worktree, CODEX, issue_number=1166, native=cl._orca_caller(self.desk, RT1))
        self.assertEqual(self.created(), [])

    def test_watch_cannot_inherit_an_unbound_approval_without_the_matching_holder(self):
        import ce_resume_stopped as stopped

        self.receipt(OLD, dict(CODEX, effort='high'), route_switch={
            'reason': 'lead_route_switch', 'reserved_tier': 'standard', 'in_chain': False,
            'lead_run': 'run_lead', 'owner_words': 'Switch coordinator to Astra high.'})
        env = stopped.ResumeStoppedEnv(project='os', repo_slug='j3w1/os',
                                       issue_reader=lambda _: {'state': 'OPEN', 'labels': [{'name': 'deep'}]})
        for holder in (None, PANE):
            with self.subTest(holder=holder):
                item = dict(number=1166, objective='issue-1166', run=RUN, run_holder=holder)
                _, route, tier = stopped._watch_restart_route(item, self.worktree, env)
                self.assertIsNone(route)
                self.assertEqual(tier, 'complex')

    def test_quota_unit_ignores_foreign_records_and_wrong_route_and_tier_hints(self):
        for previous_job, previous_run in (('issue-1165', RUN), ('issue-1166', OTHER_RUN)):
            with self.subTest(previous_job=previous_job, previous_run=previous_run):
                self.setUp()
                self.receipt(OLD, dict(CODEX, effort='high'), objective=previous_job, run=previous_run)
                result = self._quota_stop(CODEX, 'standard', hint='complex')
                self.assertEqual(result['route'], roles.COORDINATOR_ROUTES_BY_TIER['standard'][0])
                self.assertEqual(result['reserved_tier'], 'standard')
                self.assertIsNone(result['prior_route'])

    def test_quota_unit_cannot_close_on_unreadable_issue_or_conflicting_reservation(self):
        for issue_tier in (None, 'complex'):
            with self.subTest(issue_tier=issue_tier):
                self.setUp()
                if issue_tier:
                    self.receipt(PANE, CODEX, objective='issue-1166', run=RUN)
                with self.assertRaises(cl.Refused) as held:
                    self._quota_stop(CODEX, issue_tier, hint='complex')
                self.assertTrue(held.exception.detail)
                self.assertEqual((self.desk.closed(), self.created(), self.desk.sent()), ([], [], []))

    def test_quota_stop_recovers_each_legacy_standard_holder(self):
        neon, astra, opus = roles.COORDINATOR_DEFAULT_ROUTES
        for route, expected in ((neon, astra), (dict(astra, model='gpt-6.2-sol'), neon), (opus, neon)):
            with self.subTest(route=route):
                self.setUp()
                with patch.object(roles, 'COORDINATOR_ROUTES_BY_TIER', {'standard': (route,)}):
                    self.receipt(PANE, route)
                result = self._quota_stop(route, 'standard', hint='complex')
                self.assertEqual(result['route'], expected)
                self.assertEqual(self.desk.closed(), [PANE])

    def _quota_stop(self, route, issue_tier, *, hint):
        from test_coordinator_launch import BatchA5CoordinatorLaunchRegressionTests as Quota

        desk = self.desk
        desk.pane(PANE, str(self.worktree), agentIdentity=route['agent'])
        desk.run(RUN, PANE, 4)
        status = {'state': 'open', 'objective': 'issue-1166', 'source': 'j3w1/os#1166 Recovery', 'run': RUN}
        now = 1_797_300_000.0
        def issue(*_):
            if not issue_tier:
                raise cl.Refused('coordinator_issue_labels_unproved', detail='Cannot read labels. Retry when available.')
            return issue_tier, ()
        with patch.object(cl, '_coordinator_objective_tier_inputs', side_effect=issue), \
                patch.object(cl, '_preflight_coordinator_agy'), \
                patch.object(cl, '_launch_coordinator_pane', side_effect=lambda wt, selected, **kw: {'route': selected}):
            return cl.prepare_quota_resume(
                self.worktree, objective='issue-1166', run_id=RUN, prior_handle=PANE, refused_agent=route['agent'],
                refused_reason='usage limit reached', prior_route=dict(CODEX, effort='high'), reserved_tier=hint,
                native=cl._orca_caller(desk, RT1), pod_status_reader=lambda _: status,
                pod_config_reader=lambda: {'ok': True, 'paused_agents': [], 'soft_drained_agents': []},
                quota_reader=lambda: Quota._healthy_quota(now), now=now)

    def test_an_unfenced_restored_coordinator_comes_back_fenced_in_its_own_tab_with_its_run(self):
        for route in (CLAUDE, CODEX):
            with self.subTest(agent=route['agent']):
                self.setUp()
                desk = self.restored(route)
                out, item = self.recover()
                self.assertBack(item, 'fenced_in_place')
                self.assertEqual((item['handle'], item['old_handle'], out['ok']), (PANE, OLD, True))
                self.assertEqual(desk.sent(), ['/exit', 'ce-coordinator-launch start', 'pod resume --objective issue-1166'])
                self.assertEqual((desk.processes[PANE]['argv'], desk.closed()), (fenced_argv(route, SESSION), []))
                # The pane's own Run is read before the one command that would detach it.
                commands = [words[1] for words in desk.calls if words[0] == 'orchestration']
                self.assertEqual(commands.count('run-use'), 1)
                self.assertIn('run-current', commands[:commands.index('run-use')])

    def test_1288_a_step_that_left_the_chain_keeps_its_tier_in_its_own_tab(self):
        self.fence_a_former_complex_step('fenced_in_place')

    def test_1288_a_step_that_left_the_chain_keeps_its_tier_in_a_new_tab(self):
        self.desk.exits = 'gone'
        self.fence_a_former_complex_step('fenced_session_resumed')

    def fence_a_former_complex_step(self, code):
        astra = {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'medium'}
        earlier = {'standard': (dict(CODEX, model='gpt-6.2-sol'),), 'complex': (astra,)}
        with patch.object(roles, 'COORDINATOR_ROUTES_BY_TIER', earlier):
            self.restored(astra)
        old = roles.read_status_file(cl.coordinator_status_path(self.worktree, OLD))
        self.assertEqual((old['tier'], 'reserved_tier' in old), ('complex', False))
        self.assertEqual(roles.coordinator_route_tier(astra), 'standard')
        _, item = self.recover()
        self.assertBack(item, code)
        self.assertEqual(self.desk.last_handoff['step_tier'], 'complex')
        self.assertIn('Coordinator │ astra/med', self.desk.last_handoff['title'])
        fenced = roles.read_status_file(cl.coordinator_status_path(self.worktree, item['handle']))
        self.assertEqual((fenced['route'], fenced['tier'], 'reserved_tier' in fenced), (astra, 'complex', False))
        again = cl._receipt_recovery_route(fenced, objective='issue-1166', run=RUN)
        self.assertEqual((dict(again), cl._route_reserved_tier(again)), (astra, 'complex'))
        # It was a chain step, so nobody approved it; and the complex label finds no conflict.
        self.assertFalse(cl._route_approved_out_of_chain(again))
        self.assertEqual(cl.coordinator_issue_resume_tier(cl._route_reserved_tier(again), 'complex'), 'complex')

    def test_untiered_astra_medium_restart_requires_the_bound_issue_before_exit(self):
        with patch.object(roles, 'COORDINATOR_ROUTES_BY_TIER', {'standard': ()}):
            self.restored(CODEX)
        with patch.object(ready, '_objective_issue_number', return_value=None):
            _, item = self.recover()
        self.assertEqual(item['code'], 'coordinator_tier_conflict')
        self.assertEqual(self.desk.sent(), [])
        self.desk.issues[1166]['labels'].append({'name': 'deep'})
        _, item = self.recover()
        self.assertBack(item, 'fenced_in_place')
        self.assertEqual(self.desk.last_handoff['step_tier'], 'complex')

    def test_restart_in_place_keeps_an_approved_cross_tier_watch_receipt(self):
        for effort, step, reserved in (('high', 'complex', 'standard'), ('medium', 'standard', 'complex')):
            with self.subTest(effort=effort):
                self.setUp()
                route = dict(CODEX, effort=effort)
                self.restored(route, reserved_tier=reserved)
                old = roles.read_status_file(cl.coordinator_status_path(self.worktree, OLD))
                self.assertNotIn('route_switch', old)
                self.assertEqual((old['tier'], old['reserved_tier']), (step, reserved))
                screen = self.desk.screen
                with patch.object(self.desk, 'screen', side_effect=lambda handle: [
                        line.replace('astra medium', f'astra {effort}') for line in screen(handle)]):
                    _, item = self.recover()
                self.assertBack(item, 'fenced_in_place')
                receipt = roles.read_status_file(cl.coordinator_status_path(self.worktree, PANE))
                self.assertEqual((receipt['route'], receipt['tier'], receipt['reserved_tier']), (route, step, reserved))
                again = cl._receipt_recovery_route(receipt, objective='issue-1166', run=RUN)
                self.assertTrue(cl._route_approved_out_of_chain(again))
                self.assertEqual(cl._route_reserved_tier(again), reserved)

    def test_1288_a_handoff_names_only_the_tier_that_its_route_had(self):
        astra = {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'medium'}
        binding = _binding(PANE, str(self.worktree))
        path = cl.coordinator_handoff_path(self.worktree, PANE)
        for route, tier, valid in ((astra, 'complex', True), (astra, 'standard', True), (astra, 'other', False),
                                   (dict(astra, effort='low'), 'complex', False)):
            with self.subTest(route=route, tier=tier):
                write = partial(cl._write_coordinator_handoff, path, binding, route, '/usr/bin/codex', 'Coordinator',
                                ticket='a' * 32, worktree=self.worktree, step_tier=tier)
                if valid:
                    write()
                    self.assertEqual(roles.read_status_file(path)['step_tier'], tier)
                    path.unlink()
                else:
                    with self.assertRaises(cl.Refused):
                        write()
                    self.assertFalse(path.exists())

    def test_a_coordinator_that_is_already_fenced_only_gets_what_is_missing(self):
        for name, registered, uses in (('associated', True, 0), ('unregistered', False, 1)):
            with self.subTest(name):
                self.setUp()
                desk = self.restored(holder=PANE)
                desk.provider(PANE, fenced_argv(CLAUDE, SESSION))
                desk.runs[RUN]['coordinator_pane_key'] = 'tab1:leaf1'
                self.receipt(PANE, provider_session=SESSION, objective='issue-1166', run=RUN)
                if registered:
                    desk.registry.register(RUN, PANE)
                _, item = self.recover()
                self.assertBack(item, 'already_live')
                self.assertEqual((desk.sent(), len(desk.uses())), ([], uses))

    def test_a_first_run_codex_is_proved_by_its_screen_and_its_receipt_is_completed(self):
        desk = self.desk
        desk.pane(PANE, str(self.worktree))
        desk.provider(PANE, fenced_argv(CODEX, None))
        desk.run(RUN, PANE, 4, 'tab1:leaf1')
        desk.registry.register(RUN, PANE)
        binding = {key: desk.panes[PANE][key] for key in BINDING_KEYS}
        write_receipt(self.worktree, binding, CODEX, objective='issue-1166')
        _, item = self.recover()
        self.assertBack(item, 'already_live')
        self.assertEqual((desk.sent(), desk.uses()), ([], []))

    def test_a_busy_or_drafted_coordinator_is_left_alone(self):
        for code in ('seat_mid_turn', 'unsent_composer_text'):
            with self.subTest(code):
                self.setUp()
                desk = self.restored()
                if code == 'seat_mid_turn':
                    desk.before[('terminal', 'wait')] = lambda _words: desk.reply(wait={'satisfied': False})
                else:
                    desk.drafts[PANE] = 'half a thought'
                self.assertUntouched(self.recover()[1], code)

    def test_a_run_conflict_is_found_before_anything_is_typed_or_closed(self):
        for name in ('held by another live pane', 'pane on another run', 'holder unknown to this seat'):
            with self.subTest(name):
                self.setUp()
                desk = self.restored(holder=ELSEWHERE if name != 'pane on another run' else OLD)
                if name == 'held by another live pane':
                    desk.pane(ELSEWHERE, '/elsewhere', worktreeId='wt-2', tabId='tab2')
                elif name == 'pane on another run':
                    desk.run(OTHER_RUN, PANE, 2, 'tab1:leaf1')
                self.assertUntouched(self.recover()[1], 'rebind_run_conflict')

    def test_an_absent_coordinator_is_not_started_while_a_live_pane_elsewhere_holds_its_run(self):
        self.desk.run(RUN, ELSEWHERE, 4, 'tab-x:leaf-x')
        self.desk.pane(ELSEWHERE, '/elsewhere', worktreeId='wt-2', tabId='tab2')
        self.receipt(OLD, provider_session=SESSION, objective='issue-1166', run=RUN)
        self.assertUntouched(self.recover()[1], 'run_holder_elsewhere')

    def test_an_absent_coordinator_resumes_its_exact_session_in_a_new_tab(self):
        desk = self.desk
        desk.run(RUN, OLD, 4, 'tab-old:leaf-old')
        desk.pane(OLD, str(self.worktree), connected=False, agentIdentity='claude')
        self.receipt(OLD, provider_session=SESSION, objective='issue-1166', run=RUN)
        desk.agents = []
        _, item = self.recover()
        self.assertBack(item, 'fenced_session_resumed')
        # Its own dead tab goes first: no close, no start (#1304 R1.3).
        self.assertEqual((desk.closed(), list(desk.panes)), ([OLD], [item['handle']]))
        order = [words[:2] for words in desk.calls]
        self.assertLess(order.index(('terminal', 'close')), order.index(('terminal', 'create')))

    def test_an_absent_coordinator_never_starts_beside_a_sleeping_session(self):
        self.desk.run(RUN, OLD, 4, 'tab-old:leaf-old')
        self.receipt(OLD, provider_session=SESSION, objective='issue-1166', run=RUN)
        self.desk.agents = [{'kind': 'terminal', 'hostId': 'local', 'state': 'sleeping', 'orcaSessionId': OTHER_SESSION}]
        self.assertUntouched(self.recover()[1], 'restored_session_present')

    def test_a_tab_that_ends_with_its_provider_is_replaced(self):
        for exits in ('gone', 'disconnected'):
            with self.subTest(exits):
                self.setUp()
                self.restored().exits = exits
                _, item = self.recover()
                self.assertBack(item, 'fenced_session_resumed')
                self.assertEqual(list(self.desk.panes), [item['handle']])

    def test_a_slow_exit_is_finished_by_the_next_pass_in_the_same_shell(self):
        desk = self.restored()
        desk.exits = 'slow'
        self.assertEqual(self.recover()[1]['code'], 'coordinator_exit_pending')
        self.assertEqual(desk.sent(), ['/exit'])
        desk.end(PANE, 'shell')
        # The shell is known as the seat's own because the pass that typed /exit recorded its pane first.
        _, item = self.recover()
        self.assertBack(item, 'fenced_in_place')
        self.assertEqual((item['handle'], desk.sent().count('/exit')), (PANE, 1))

    def test_an_unanswered_start_is_settled_by_its_receipt_and_never_sent_twice(self):
        for starts in ('runs, unanswered', 'lost'):
            for exits in ('shell', 'gone'):
                with self.subTest(starts=starts, exits=exits):
                    self.setUp()
                    desk = self.restored()
                    desk.starts, desk.exits = starts, exits
                    _, item = self.recover()
                    if starts != 'lost':
                        self.assertBack(item, 'fenced_in_place' if exits == 'shell' else 'fenced_session_resumed')
                        continue
                    self.assertEqual((item['code'], item['fenced'], desk.closed()),
                                     ('coordinator_relaunch_unverified', False, []))
                    started = desk.sent().count('ce-coordinator-launch start')
                    self.assertEqual(self.recover()[1]['code'], 'coordinator_launch_pending')
                    self.assertEqual((started, desk.sent().count('ce-coordinator-launch start')), (1, 1))

    def test_a_refused_start_takes_its_handoff_back(self):
        desk = self.restored()
        desk.before[('terminal', 'send')] = lambda words: (
            None if '/exit' in words else desk.refuse('terminal_not_writable'))
        _, item = self.recover()
        self.assertEqual((item['status'], item['fenced']), ('held', False), item)
        self.assertFalse(cl.coordinator_handoff_path(self.worktree, PANE).exists())

    def test_a_session_alive_in_another_process_is_never_resumed_twice(self):
        self.desk.run(RUN, OLD, 4, 'tab-old:leaf-old')
        self.receipt(OLD, provider_session=SESSION, objective='issue-1166', run=RUN)
        self.desk.agents = []
        self.desk.processes['elsewhere'] = {'pid': 77, 'start_ticks': '7', 'argv': ['claude', SESSION], 'scope': True}
        self.assertUntouched(self.recover()[1], 'coordinator_session_live_elsewhere')

    def test_another_conversation_in_the_tab_is_left_alone(self):
        desk = self.restored()
        desk.provider(PANE, ['/usr/bin/claude', '--resume', OTHER_SESSION], scope=False)
        self.assertUntouched(self.recover()[1], 'rebind_session_mismatch')

    def test_a_receipt_without_a_session_uses_live_or_sealed_evidence(self):
        bound = {'provider_session': None, 'objective': None, 'run': None}
        with self.subTest('its own live pane'):
            desk = self.restored(holder=PANE, **bound)
            desk.runs[RUN]['coordinator_pane_key'] = 'tab1:leaf1'
            self.receipt(PANE)
            self.assertBack(self.recover()[1], 'fenced_in_place')
        with self.subTest('sealed before the restart'):
            self.setUp()
            self.restored(**bound)
            self.manifests.append({'entries': [self.sealed(SESSION)]})
            self.assertBack(self.recover()[1], 'fenced_in_place')
        with self.subTest('neither'):
            self.setUp()
            self.restored(**bound)
            self.assertUntouched(self.recover()[1], 'coordinator_session_unproved')

    def test_a_missing_run_is_held_and_an_ended_run_is_skipped(self):
        self.restored()
        del self.desk.runs[RUN]
        out, item = self.recover()
        self.assertUntouched(item, 'run_not_found')
        self.assertIs(out['ok'], False)
        self.desk.run(RUN, None)['status'] = 'completed'
        self.assertEqual(self.recover()[0]['items'], [])

    def test_two_coordinator_tabs_are_held(self):
        desk = self.restored()
        desk.pane('term_twin-1', str(self.worktree), tabId='tab2', leafId='leaf2')
        desk.provider('term_twin-1', ['/usr/bin/claude'], scope=False)
        self.assertUntouched(self.recover()[1], 'duplicate_tabs')

    def test_losing_authority_stops_before_the_next_write_and_says_so(self):
        """#1178 a9.9: each write asks, on disk as in Orca, so a refusal leaves everything as it was at that moment."""
        files = lambda: {path: path.read_bytes() for path in sorted((self.home / 'status').rglob('*'))
                         if path.is_file() and path.suffix != '.lock'}
        reached = []
        for allowed in range(20):
            with self.subTest(allowed=allowed):
                self.setUp()
                desk, left, kept = self.restored(provider_session=None, objective=None, run=None), [allowed], []
                self.manifests.append({'entries': [self.sealed(SESSION)]})
                desk.rows.append(pod_reads.Row('issue-1', 'j3w1/os', worktree='/x', run=OTHER_RUN))

                def effect_check():
                    if not left[0]:
                        kept.append((files(), list(desk.sent()), len(desk.uses()), len(desk.closed())))
                        raise ce_admin.Refusal('administration_stopped', 'Stopped.')
                    left[0] -= 1

                with patch.object(cl, 'COORDINATORS_AT_ONCE', 1):  # It counts the seats after the stop.
                    out = cl.recover_restored_coordinators(desk, effect_check=effect_check)
                item = out['items'][0]
                if not kept:
                    self.assertBack(item, 'fenced_in_place')
                    break
                self.assertEqual((out['fenced'], out['ok'], item['code'], len(out['items'])),
                                 ('administration_stopped', False, 'administration_stopped', 1))
                before, sent, uses, closed = kept[0]
                self.assertEqual((desk.sent(), len(desk.uses()), len(desk.closed())), (sent, uses, closed))
                self.assertEqual({path: raw for path, raw in files().items() if before.get(path) != raw}, {})
                reached.append((len(sent), bool(uses)))
        # It was refused before the marker and the exit, before the handoff and the start, and around the Run.
        self.assertEqual(sorted(set(reached)), [(0, False), (1, False), (2, False), (2, True)])
        self.assertGreaterEqual(min(reached.count((0, False)), reached.count((1, False))), 2)

    def test_recovery_goes_through_the_one_production_entry(self):
        self.restored()
        out = cl.recover_restored_coordinators(self.desk, effect_check=lambda: None)
        self.assertBack(out['items'][0], 'fenced_in_place')


class RepairedCoordinatorRecovery1178Tests(CoordinatorDesk):
    """What the second review of the coordinator recovery found, each on the changing Orca and real records above."""

    UNBOUND = {'provider_session': None, 'objective': None, 'run': None}

    def test_a_prepared_codex_start_gets_its_session_before_watch_binds_its_receipt(self):
        """a9.4: Watch prepares the pane, then verifies it through the shared check and submits with that digest."""
        desk, native = self.desk, cl._orca_caller(self.desk, RT1)
        with patch.object(cl, '_worktree_open_objective_run', return_value=None):
            prepared = cl.start_guarded_coordinator(self.worktree, CODEX, issue_number=1166, prepare_only=True,
                                                    native=native, lock_held=True)
        self.assertIs(prepared['ok'], True, prepared)
        path = cl.coordinator_status_path(self.worktree, prepared['terminal']['handle'])
        self.assertNotIn('provider_session', roles.read_status_file(path))
        with patch.object(cl, 'analyst_workspace', return_value=({}, PLACEMENT)):
            receipt, gap = cl._verify_coordinator_replacement(
                self.worktree, prepared['terminal'], CODEX, native=native, parent_path=self.worktree)
        self.assertEqual((gap, receipt['provider_session'], receipt['objective']), (None, SESSION, 'issue-1166'))
        # submit_watch_start reads the file again and refuses another digest.
        self.assertEqual(ready.watch_receipt_digest(receipt), ready.watch_receipt_digest(roles.read_status_file(path)))
        self.assertEqual(desk.sent(), ['ce-coordinator-launch start'])

    def test_watch_keeps_the_verified_receipt_when_orca_refuses_the_codex_screen(self):
        desk, native = self.desk, cl._orca_caller(self.desk, RT1)
        desk.pane(PANE, str(self.worktree))
        desk.provider(PANE, fenced_argv(CODEX, None))
        path = self.live_receipt(PANE, CODEX, objective='issue-1166')
        before = roles.read_status_file(path)
        reads = []

        def local_orca(*words, timeout):
            if words[:2] == ('terminal', 'read') and '--screen' in words:
                reads.append(words[words.index('--terminal') + 1])
                raise cl.Refused('watch_orca_unproved')
            return native(*words, timeout=timeout)

        receipt, gap = cl._verify_coordinator_replacement(self.worktree, before['terminal'], CODEX, native=local_orca)
        self.assertEqual(reads, [PANE])
        self.assertEqual((gap, receipt, roles.read_status_file(path)), (None, before, before))

    def test_an_old_receipt_is_recovered_from_what_the_stop_itself_sealed(self):
        """a9.5: the manifest is the one `capture` writes at the stop, not a hand-made entry."""
        for route in (CLAUDE, CODEX):
            for restarted in (False, True):
                with self.subTest(agent=route['agent'], restarted=restarted):
                    self.setUp()
                    desk = self.desk
                    desk.pane(OLD, str(self.worktree), incarnationId='inc-old')
                    desk.provider(OLD, fenced_argv(route, SESSION if route['agent'] == 'claude' else None))
                    desk.run(RUN, OLD, 4, 'tab1:leaf1')
                    self.live_receipt(OLD, route)
                    process = desk.processes[OLD]
                    evidence = resume.capture_coordinators(desk)
                    self.assertEqual((list(evidence), desk.sent(), desk.uses()), ([OLD], [], []))
                    root = self.home / 'orca-resume'
                    root.mkdir(mode=0o700)
                    intent = {'id': 'win-000000001166', 'live_handles': [OLD], 'old_runtime': RT1,
                              'final_read': {'complete': True},
                              'processes': {str(process['pid']): 'another start' if restarted else process['start_ticks']}}
                    with patch.object(resume, '_directory', side_effect=lambda path, **_: os.open(
                            path, os.O_RDONLY | os.O_DIRECTORY)):
                        resume.capture({'id': intent['id']}, intent, root=root, lead_settings=evidence)
                        self.manifests.append(resume.load(intent['id'], root=root))

                    # Orca restarts and reopens the conversation in a new tab, without its fence.
                    desk.end(OLD, 'gone')
                    desk.runtime, desk.calls = 'rt-after-restart', []
                    desk.pane(PANE, str(self.worktree), tabId='tab2', leafId='leaf2')
                    desk.provider(PANE, ['/usr/bin/claude', '--resume', SESSION] if route['agent'] == 'claude'
                                  else ['/usr/bin/codex', 'resume', SESSION], scope=False)
                    _, item = self.recover()
                    if restarted:  # The provider that was read is not the one the stop ended.
                        self.assertUntouched(item, 'coordinator_session_unproved')
                    else:
                        self.assertBack(item, 'fenced_in_place')

    def test_only_a_whole_join_is_sealed(self):
        def sealed():
            return cl.sealed_coordinator_evidence(self.desk)

        def ready_seat():
            self.setUp()
            self.desk.pane(OLD, str(self.worktree))
            self.desk.provider(OLD, fenced_argv(CLAUDE, SESSION))
            self.desk.run(RUN, OLD, 4, 'tab1:leaf1')
            self.live_receipt(OLD)

        ready_seat()
        self.desk.pane(ELSEWHERE, '/elsewhere', tabId='tab2')  # Another seat's pane never hides this one.
        self.assertEqual([resume.coordinator_binding(entry) for entry in sealed().values()], [True])
        for name, change in (
                ('the Run names nobody', lambda: self.desk.run(RUN, None)),
                ('the Run names a pane elsewhere', lambda: self.desk.panes[OLD].update(worktreePath='/elsewhere')),
                ('two objectives claim the Run', lambda: self.desk.rows.append(
                    pod_reads.Row('issue-9', 'j3w1/os', worktree='/x', branch='x', run=RUN))),
                ('another provider runs there', lambda: self.desk.provider(OLD, fenced_argv(CODEX, SESSION))),
                ('the pane was replaced', lambda: self.desk.panes[OLD].update(incarnationId='inc-2')),
                ('its branch is unknown', lambda: self.desk.rows.__setitem__(
                    0, pod_reads.Row('issue-1166', 'j3w1/os', worktree=str(self.worktree), run=RUN)))):
            with self.subTest(name):
                ready_seat()
                change()
                self.assertEqual(sealed(), {})

    def test_an_expired_stop_is_never_read_as_nothing_to_seal(self):
        """Only missing evidence leaves the coordinators out; an ended deadline or admission goes to the stop gate."""
        import ce_orca_maintenance as maintenance
        import ce_peer

        for error in (maintenance.WaitExpired('wait_expired', 'The wait ended.'), ce_peer.Refusal('deadline', 'Ended.')):
            for read in ('pod_objectives', 'orca'):
                with self.subTest(error=type(error).__name__, read=read), patch.object(self.desk, read, side_effect=error):
                    with self.assertRaises(type(error)):
                        resume.capture_coordinators(self.desk)
        with patch.object(self.desk, 'pod_objectives', side_effect=pod_reads.Problem('pod_unavailable', 'No answer.')):
            self.assertEqual(resume.capture_coordinators(self.desk), {})

    def test_a_proved_session_survives_the_slow_exit_that_ended_its_only_proof(self):
        """a9.6: the receipt never named the session, and once the provider is gone nothing live does either."""
        for ends, code in (('shell', 'fenced_in_place'), ('gone', 'fenced_session_resumed')):
            with self.subTest(ends=ends):
                self.setUp()
                desk = self.restored(holder=PANE, **self.UNBOUND)
                desk.runs[RUN]['coordinator_pane_key'] = 'tab1:leaf1'
                self.live_receipt()
                desk.exits = 'slow'
                self.assertEqual(self.recover()[1]['code'], 'coordinator_exit_pending')
                desk.end(PANE, ends)
                _, item = self.recover()
                self.assertBack(item, code)
                self.assertEqual(desk.sent().count('/exit'), 1)

    def test_a_marker_without_the_proof_or_of_another_run_names_no_session(self):
        pane = _binding(worktree=str(self.worktree))
        read = lambda **changes: cl._recorded_coordinator_session(
            self.worktree, dict(pane, **changes.pop('pane', {})), changes.get('objective', 'issue-1166'), changes.get('run', RUN))
        self.assertIsNone(read())
        cl._record_coordinator_adoption(self.worktree, pane, 'issue-1166', CLAUDE)
        self.assertIsNone(read())
        cl._record_coordinator_adoption(self.worktree, pane, 'issue-1166', CLAUDE, run=RUN, session=SESSION)
        self.assertEqual(read(), SESSION)
        for change in ({'run': OTHER_RUN}, {'objective': 'issue-1'}, {'pane': {'incarnationId': 'inc-2'}}):
            self.assertIsNone(read(**change), change)

    def test_a_missing_tab_is_not_replaced_while_its_run_names_a_stranger(self):
        """a9.7: the Run's holder is proved before a provider is started, not only before the bind."""
        self.desk.run(RUN, 'term_stranger-1', 4, 'tab-x:leaf-x')
        self.receipt(OLD, provider_session=SESSION, objective='issue-1166', run=RUN)
        self.desk.agents = []
        self.assertUntouched(self.recover()[1], 'rebind_run_conflict')

    def test_a_run_that_moves_during_the_recovery_stops_the_next_effect(self):
        """a9.7: both sides are read again right before the exit, the new tab and each start."""
        def claim(handle):
            self.desk.run(OTHER_RUN, handle, 2, 'tab1:leaf1')

        def taken():
            self.desk.pane(ELSEWHERE, '/elsewhere', worktreeId='wt-2', tabId='tab2')
            self.desk.runs[RUN]['coordinator_handle'] = ELSEWHERE

        typed = lambda text: text in self.desk.sent()
        new = lambda: next(handle for handle in self.desk.panes if handle.startswith('term_new-'))
        cases = (
            # while this is read, this happens, once this is true: what was typed and how many tabs were opened by then
            ('another Run claims the pane during the idle check', ('terminal', 'wait'), lambda: claim(PANE),
             lambda: True, 'shell', [], 0),
            ('the Run is taken during the composer check', ('terminal', 'read'), taken, lambda: True, 'shell', [], 0),
            ('another Run claims the shell before the start', ('terminal', 'read'), lambda: claim(PANE),
             lambda: typed('/exit'), 'shell', ['/exit'], 0),
            ('the Run is taken before the new tab', ('worktree', 'show'), taken, lambda: typed('/exit'), 'gone', ['/exit'], 0),
            ('another Run claims the new tab before its start', ('terminal', 'rename'), lambda: claim(new()),
             lambda: True, 'gone', ['/exit'], 1),
        )
        for name, command, change, when, exits, sent, created in cases:
            with self.subTest(name):
                self.setUp()
                desk, done = self.restored(), []
                desk.exits = exits

                def hook(_words):
                    if not done and when():
                        done.append(1)
                        change()

                desk.before[command] = hook
                _, item = self.recover()
                self.assertEqual((item['status'], item['code'], done), ('held', 'rebind_run_conflict', [1]), item)
                self.assertEqual((desk.sent(), len(self.created()), desk.uses()), (sent, created, []))
                self.assertEqual(desk.closed(), [])
                self.assertEqual(list(self.worktree.parent.rglob('*.coordinator-launch')), [])

    def test_a_new_tab_stays_open_when_its_run_or_pane_cannot_be_verified(self):
        for code in ('rebind_run_unverified', 'rebind_pane_unverified'):
            with self.subTest(code=code):
                self.setUp()
                desk = self.restored()
                desk.exits = 'gone'

                def after_create(words):
                    handle = words[words.index('--terminal') + 1]
                    if code == 'rebind_run_unverified':
                        desk.before[('orchestration', 'run-current')] = lambda _: desk.reply()
                    else:
                        desk.panes[handle]['connected'] = False

                desk.before[('terminal', 'rename')] = after_create
                _, item = self.recover()
                self.assertEqual((item['status'], item['code']), ('held', code), item)
                self.assertEqual((len(self.created()), desk.sent(), desk.closed()), (1, ['/exit'], []))

    def test_losing_authority_before_the_handoff_does_not_attempt_to_close_the_new_tab(self):
        desk = self.restored()
        desk.exits = 'gone'
        refusals = []

        def effect_check():
            if any(words[:2] == ('terminal', 'rename') for words in desk.calls):
                refusals.append(1)
                raise ce_admin.Refusal('administration_stopped', 'Stopped.')

        out, item = self.recover(effect_check=effect_check)
        self.assertEqual((out.get('fenced'), item['status']), ('administration_stopped', 'held'), item)
        self.assertEqual((len(self.created()), desk.sent(), desk.closed()), (1, ['/exit'], []))
        self.assertEqual(refusals, [1])

    def test_a_receipt_is_not_completed_after_the_authority_is_gone(self):
        """a9.9: this coordinator needs nothing from Orca, so the receipt is the only write and must ask by itself."""
        desk = self.desk
        desk.pane(PANE, str(self.worktree))
        desk.provider(PANE, fenced_argv(CODEX, None))
        desk.run(RUN, PANE, 4, 'tab1:leaf1')
        desk.registry.register(RUN, PANE)
        path = self.live_receipt(PANE, CODEX, objective='issue-1166')
        before = path.read_bytes()

        def stopped():
            raise ce_admin.Refusal('administration_stopped', 'Stopped.')

        out, item = self.recover(effect_check=stopped)
        self.assertEqual((out.get('fenced'), item['status'], path.read_bytes()), ('administration_stopped', 'held', before))
        self.assertBack(self.recover()[1], 'already_live')

    def test_a_fenced_start_that_missed_its_run_gets_it_on_the_next_pass(self):
        desk = self.desk
        desk.run(RUN, OLD, 4, 'tab-old:leaf-old')
        self.receipt(OLD, provider_session=SESSION, objective='issue-1166', run=RUN)
        desk.agents = []
        desk.before[('orchestration', 'run-use')] = lambda _words: desk.refuse('run_busy')
        _, item = self.recover()
        self.assertEqual((item['status'], item['fenced'], item['associated'], len(self.created())), ('held', True, False, 1))
        desk.before.clear()
        self.assertBack(self.recover()[1], 'already_live')
        self.assertEqual(len(self.created()), 1)

    def test_work_that_waits_or_is_on_hold_is_not_restarted(self):
        """a9.8: evidence that cannot be read holds too. A wait keeps away only a coordinator whose tab was closed: one
        that ran until Orca stopped comes back and goes on waiting (#1304, reboot of Dec 25)."""
        wait = lambda kind, value: (pod_reads.Wait('issue-1166', kind, value, 1),)
        rows = lambda waits: self.desk.rows.__setitem__(0, dataclasses.replace(self.desk.rows[0], waits=waits))
        labels = lambda *names: self.desk.issues[1166].update(labels=[{'name': name} for name in names])
        log = lambda: self.home / '.local/state/pod/objectives/j3w1--os/issue-1166.jsonl'
        for code, change in (
                ('wait:parked:later', lambda: rows(wait('parked', 'later'))),
                ('wait:owner:card', lambda: rows(wait('owner', 'card'))),
                ('wait:issue:#9', lambda: (rows(wait('issue', '#9')), self.desk.issues.update({9: {
                    'number': 9, 'state': 'OPEN', 'labels': []}}))),
                ('issue_evidence_unavailable:9', lambda: rows(wait('issue', '#9'))),
                ('unknown_waits', lambda: rows(None)),
                ('on-hold:j3w1', lambda: labels('ready', 'on-hold:j3w1')),
                ('github_unavailable', lambda: self.desk.issues.clear()),
                ('pod_log_unreadable', lambda: log().unlink())):
            for absent in (False, True):
                with self.subTest(code=code, absent=absent):
                    self.setUp()
                    self.restored()
                    if absent:
                        self.desk.end(PANE, 'gone')
                    change()
                    if absent or code in ('on-hold:j3w1', 'github_unavailable', 'pod_log_unreadable'):
                        self.assertUntouched(self.recover()[1], code)
                    else:
                        self.assertBack(self.recover()[1], 'fenced_in_place')
        with self.subTest('a met wait'):
            self.setUp()
            self.restored()
            rows(wait('issue', '#9'))
            self.desk.issues[9] = {'number': 9, 'state': 'CLOSED', 'labels': []}
            self.assertBack(self.recover()[1], 'fenced_in_place')
        with self.subTest('a parked coordinator that never stopped'):
            self.setUp()
            desk = self.restored(holder=PANE)
            desk.provider(PANE, fenced_argv(CLAUDE, SESSION))
            desk.runs[RUN]['coordinator_pane_key'] = 'tab1:leaf1'
            desk.registry.register(RUN, PANE)
            self.live_receipt(provider_session=SESSION, objective='issue-1166', run=RUN)
            rows(wait('parked', 'later'))
            self.assertBack(self.recover()[1], 'already_live')
            self.assertEqual((desk.sent(), desk.uses()), ([], []))


class CoordinatorReceiptTests(CoordinatorDesk):
    """Which launch receipt is this objective's own: never the newest one in the worktree."""

    def find(self, *, live=None, holder=None):
        return cl._find_coordinator_receipt(self.worktree, objective_id='issue-1166', run_id=RUN, live_handle=live,
                                            run_holder=holder)

    def assertHeld(self, code, **where):
        with self.assertRaises(roles.RoleProblem) as raised:
            self.find(**where)
        self.assertEqual(raised.exception.code, code)

    def test_only_an_exact_binding_or_the_exact_pane_makes_a_receipt_this_seats_own(self):
        self.assertHeld('coordinator_receipt_unproved')
        self.receipt('term_unbound-1', provider_session=OTHER_SESSION)
        self.receipt('term_foreign-1', provider_session=OTHER_SESSION, objective='issue-9999', run=OTHER_RUN)
        self.receipt('term_first-1', provider_session=SESSION, objective='issue-1166')
        self.assertHeld('coordinator_receipt_unproved')
        self.assertHeld('coordinator_receipt_foreign', live='term_foreign-1')
        self.assertHeld('coordinator_receipt_foreign', holder='term_foreign-1')
        self.assertEqual(self.find(holder='term_unbound-1')['terminal']['handle'], 'term_unbound-1')
        self.assertEqual(self.find(live='term_first-1')['terminal']['handle'], 'term_first-1')
        self.receipt('term_exact-1', provider_session=SESSION, objective='issue-1166', run=RUN)
        self.assertEqual(self.find()['terminal']['handle'], 'term_exact-1')

    def test_two_sessions_for_one_objective_are_ambiguous_until_the_run_names_one(self):
        for handle, session in (('term_exact-1', SESSION), ('term_exact-2', OTHER_SESSION)):
            self.receipt(handle, provider_session=session, objective='issue-1166', run=RUN)
        self.assertHeld('coordinator_receipt_ambiguous')
        self.assertEqual(self.find(holder='term_exact-2')['provider_session'], OTHER_SESSION)

    def test_an_unreadable_receipt_is_never_taken_for_a_missing_one(self):
        self.receipt('term_exact-1', provider_session=SESSION, objective='issue-1166', run=RUN)
        self.receipt('term_broken-1').write_text('{')
        self.assertHeld('coordinator_receipt_unproved')
        self.assertHeld('coordinator_receipt_unproved', live='term_broken-1')
        self.assertEqual(self.find(holder='term_exact-1')['provider_session'], SESSION)

    def test_sealed_sessions_join_by_the_exact_seat(self):
        find = lambda handle: cl._sealed_coordinator_sessions(
            self.worktree, objective_id='issue-1166', run_id=RUN, handle=handle)
        self.manifests.append({'entries': [self.sealed(SESSION), self.sealed(OTHER_SESSION, 'term_other-1')]})
        self.assertEqual((find(OLD), find('term_nobody-1')), ({SESSION}, set()))
        self.manifests.append({'entries': [self.sealed(OTHER_SESSION)]})
        self.assertEqual(find(OLD), {SESSION, OTHER_SESSION})


class SealedLegacyCoordinatorRecoveryTests(CoordinatorDesk):
    def test_sealed_v1_receipt_without_exception_card_can_recover(self):
        self.desk.run(RUN, None, 4)
        receipt = self.receipt(OLD)
        current = roles.read_status_file(receipt)
        # Same fields written by write_coordinator_launch before the v2 migration at 9b09c42.
        legacy = {key: current[key] for key in (
            'role', 'route', 'placement', 'terminal', 'pty', 'parent', 'process',
            'executable', 'boot_id', 'nonce',
        )}
        legacy['schema'] = 'ce-coordinator-launch/v1'
        receipt.write_text(json.dumps(legacy))
        self.assertTrue(cl._valid_coordinator_record(legacy))
        self.manifests.append({'entries': [
            dict(self.sealed(SESSION), **CLAUDE, incarnation=legacy['terminal']['incarnationId']),
        ]})

        report, item = self.recover()

        self.assertBack(item, 'fenced_session_resumed')
        self.assertTrue(report['ok'])
        self.assertEqual(len(self.created()), 1)
        self.assertEqual(len(self.desk.uses()), 1)

    def test_unbound_run_recovers_only_its_unambiguous_sealed_legacy_receipt(self):
        for case in ('exact', 'foreign Run', 'different branch', 'different incarnation',
                     'ambiguous capture', 'unreadable receipt'):
            with self.subTest(case=case):
                self.setUp()
                self.desk.run(RUN, None, 4)
                receipt = self.receipt(OLD)
                capture = dict(self.sealed(SESSION), **CLAUDE,
                               incarnation=_binding(OLD, str(self.worktree))['incarnationId'])
                if case == 'foreign Run':
                    capture['binding']['run'] = OTHER_RUN
                    capture['binding']['objective']['run'] = OTHER_RUN
                elif case == 'different branch':
                    capture['binding']['objective']['branch'] = 'orca/other'
                elif case == 'different incarnation':
                    capture['incarnation'] = 'inc-other'
                self.manifests.append({'entries': [capture]})
                if case == 'ambiguous capture':
                    self.manifests.append({'entries': [dict(capture, session=OTHER_SESSION)]})
                elif case == 'unreadable receipt':
                    receipt.write_text('{')

                report, item = self.recover()
                if case == 'exact':
                    self.assertBack(item, 'fenced_session_resumed')
                    self.assertTrue(report['ok'])
                    self.assertEqual(len(self.created()), 1)
                    self.assertEqual(len(self.desk.uses()), 1)
                else:
                    self.assertUntouched(item, 'coordinator_receipt_unproved')


class AntigravityCoordinatorRecoveryTests(CoordinatorDesk):
    ROUTE = {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'}

    def start_antigravity(self, handle, command):
        path = cl.coordinator_handoff_path(self.worktree, handle)
        handoff = roles.read_status_file(path)
        words = shlex.split(command)
        self.assertEqual(handoff['ticket'], words[words.index('--launch-ticket') + 1])
        self.assertNotIn('resume_session', handoff)
        self.assertEqual((handoff.get('objective'), handoff.get('run')), ('issue-1166', RUN))
        path.unlink()
        pane = self.desk.panes[handle]
        pane['agentIdentity'] = 'antigravity'
        binding = {key: pane[key] for key in BINDING_KEYS}
        write_receipt(self.worktree, binding, self.ROUTE, objective='issue-1166', run=RUN)

    def test_fresh_antigravity_launch_keeps_the_exact_run_and_never_exits_a_live_provider(self):
        for case in ('gone', 'old process live', 'foreign holder', 'provider still live',
                     'new launch unproved', 'route unavailable'):
            with self.subTest(case=case):
                self.setUp()
                desk = self.desk
                desk.run(RUN, OLD, 4, 'tab-old:leaf-old')
                self.receipt(OLD, self.ROUTE, objective='issue-1166', run=RUN)
                if case == 'foreign holder':
                    desk.pane(ELSEWHERE, '/elsewhere')
                    desk.runs[RUN]['coordinator_handle'] = ELSEWHERE
                elif case == 'provider still live':
                    desk.pane(PANE, str(self.worktree), agentIdentity='antigravity')

                def prove(_adapter, _seat, pane, **_options):
                    if pane and pane['handle'].startswith('term_new-') and case != 'new launch unproved':
                        return {'pid': 3999, 'start_ticks': '3'}
                    raise cl._hold_seat('rebind_launch_unverified', 'No exact guarded fresh launch.')

                with (patch.object(desk, 'start', self.start_antigravity),
                      patch.object(cl, '_prove_agy_coordinator_process', side_effect=prove, create=True),
                      patch.object(cl, '_assess_kept_coordinator_route',
                                   return_value=(case != 'route unavailable', None)),
                      patch.object(cl, '_preflight_coordinator_agy'),
                      patch.object(roles, '_rebind_live_process',
                                   return_value={'start_ticks': '3'} if case == 'old process live' else None)):
                    out, item = self.recover()
                if case == 'gone':
                    self.assertEqual((out['ok'], item['status'], item['code'], item['associated'], item['fenced']),
                                     (True, 'fresh', 'fenced_fresh_session', True, True))
                    self.assertEqual(desk.runs[RUN]['coordinator_handle'], item['handle'])
                    self.assertEqual((len(desk.runs), len(desk.uses()), len(self.created())), (1, 1, 1))
                    self.assertEqual(desk.sent(), ['ce-coordinator-launch start', 'pod resume --objective issue-1166'])
                elif case == 'new launch unproved':
                    self.assertEqual((len(self.created()), desk.uses(), item['status']), (1, [], 'held'))
                    self.assertEqual(desk.sent(), ['ce-coordinator-launch start'])
                else:
                    self.assertEqual((self.created(), desk.uses(), desk.sent(), item['status']), ([], [], [], 'held'))

    def test_fresh_process_requires_exact_receipt_native_binary_and_isolated_settings(self):
        import ce_toolchain

        runtime = self.desk.runtime
        pane = self.desk.pane(PANE, str(self.worktree), agentIdentity='antigravity')
        receipt_path = self.live_receipt(PANE, self.ROUTE, objective='issue-1166', run=RUN)
        receipt = roles.read_status_file(receipt_path)
        version_dir = self.home / '.local/share/agy/versions/1.2.3'
        version_dir.mkdir(parents=True)
        binary = version_dir / 'agy'
        binary.touch()
        receipt['executable'] = str(version_dir / 'launch-agy')
        receipt_path.write_text(json.dumps(receipt))
        seat = cl.CoordinatorSeat(self.worktree, 'os', 'issue-1166', RUN, 4,
                                  runtime, receipt, None, 'Coordinator', ())
        proc = self.home / 'proc'
        process = proc / str(receipt['process']['pid'])
        process.mkdir(parents=True)
        (process / 'exe').symlink_to(binary)
        (process / 'environ').write_bytes(
            f"ORCA_TERMINAL_HANDLE={PANE}\0ORCA_PANE_KEY={pane['tabId']}:{pane['leafId']}\0".encode(),
        )
        token = '1234567890abcdef'
        config = roles.status_path('os', '0' * 32, 'issue-1166').parent / f'agy-coord-{token}'
        config.mkdir()
        mounted = process / 'root' / self.home.relative_to('/') / '.gemini/config'
        mounted.parent.mkdir(parents=True)
        mounted.symlink_to(config)
        argv, _ = cl.profile_launch_argv('antigravity', str(binary), self.ROUTE['model'],
                                        self.ROUTE['effort'], role='coordinator')
        settings = {'trustedWorkspaces': [str(self.worktree)],
                    'permissions': {'deny': list(cl.COORDINATOR_AGY_DENY_RULES)}}
        argv.extend(['--agent', cl.COORDINATOR_AGY_AGENT_PREFIX + token, '--settings', json.dumps(settings)])
        snap = {'process': receipt['process'], 'cwd': str(self.worktree)}

        with (patch.object(ce_toolchain, 'HOME', self.home),
              patch.object(cl, '_coordinator_kernel_state', return_value=(snap, receipt['parent'], receipt['pty'])),
              patch.object(cl, 'process_arguments', return_value=argv)):
            self.assertEqual(cl._prove_agy_coordinator_process(self.desk, seat, pane, proc=proc), receipt['process'])
            for case in ('foreign objective', 'wrong settings', 'wrong mount', 'wrong executable'):
                with self.subTest(case=case):
                    if case == 'foreign objective':
                        receipt_path.write_text(json.dumps(dict(receipt, objective='issue-foreign')))
                    elif case == 'wrong settings':
                        argv[-1] = json.dumps(dict(settings, permissions={'deny': []}))
                    elif case == 'wrong mount':
                        mounted.unlink()
                        mounted.mkdir()
                    else:
                        (process / 'exe').unlink()
                        (process / 'exe').touch()
                    with self.assertRaisesRegex(roles.RoleProblem, 'guarded Antigravity launch'):
                        cl._prove_agy_coordinator_process(self.desk, seat, pane, proc=proc)
                    if case == 'foreign objective':
                        receipt_path.write_text(json.dumps(receipt))
                    elif case == 'wrong settings':
                        argv[-1] = json.dumps(settings)
                    elif case == 'wrong mount':
                        mounted.rmdir()
                        mounted.symlink_to(config)

            # A seat started with its own folder option needs exactly that folder and no private mount (#151).
            (process / 'exe').unlink()
            (process / 'exe').symlink_to(binary)
            mounted.unlink()
            argv.extend(['--gemini_dir', str(config)])
            with self.assertRaisesRegex(roles.RoleProblem, 'guarded Antigravity launch'):
                cl._prove_agy_coordinator_process(self.desk, seat, pane, proc=proc)
            (config / 'config').mkdir()
            self.assertEqual(cl._prove_agy_coordinator_process(self.desk, seat, pane, proc=proc), receipt['process'])
            argv[-1] = str(config.with_name('agy-coord-ffffffffffffffff'))
            with self.assertRaisesRegex(roles.RoleProblem, 'guarded Antigravity launch'):
                cl._prove_agy_coordinator_process(self.desk, seat, pane, proc=proc)

    def test_an_idle_old_shell_does_not_start_beside_a_sleeping_agent(self):
        desk = self.desk
        old = desk.pane(OLD, str(self.worktree), agentIdentity=None)
        desk.run(RUN, OLD, 4, f"{old['tabId']}:{old['leafId']}")
        desk.registry.register(RUN, OLD)
        self.live_receipt(OLD, self.ROUTE, objective='issue-1166', run=RUN)
        desk.agents = [{'kind': 'terminal', 'hostId': 'local', 'state': 'sleeping', 'orcaSessionId': OTHER_SESSION}]
        with patch.object(cl, '_assess_kept_coordinator_route', return_value=(True, None)):
            self.assertUntouched(self.recover()[1], 'restored_session_present')

    def test_unanswered_fresh_launch_preserves_pending_handoff_or_reads_its_receipt(self):
        for starts in ('lost', 'runs, unanswered'):
            with self.subTest(starts=starts):
                self.setUp()
                desk = self.desk
                desk.run(RUN, OLD, 4, 'tab-old:leaf-old')
                self.receipt(OLD, self.ROUTE, objective='issue-1166', run=RUN)
                desk.starts = starts
                with (patch.object(desk, 'start', self.start_antigravity),
                      patch.object(cl, '_prove_agy_coordinator_process', return_value={'pid': 3999}),
                      patch.object(cl, '_assess_kept_coordinator_route', return_value=(True, None)),
                      patch.object(cl, '_preflight_coordinator_agy')):
                    _, item = self.recover()
                    self.assertEqual(len(self.created()), 1)
                    self.assertEqual(desk.closed(), [])
                    if starts == 'lost':
                        self.assertEqual(item['code'], 'coordinator_relaunch_unverified')
                        self.assertTrue(cl.coordinator_handoff_path(self.worktree, 'term_new-1').is_file())
                        _, second = self.recover()
                        self.assertEqual(second['code'], 'coordinator_launch_pending')
                        self.assertEqual((len(self.created()), desk.uses(), desk.sent()),
                                         (1, [], ['ce-coordinator-launch start']))
                    else:
                        self.assertEqual((item['status'], len(desk.uses())), ('fresh', 1))
                        self.assertEqual(desk.sent(), ['ce-coordinator-launch start', 'pod resume --objective issue-1166'])

    def test_rekeyed_processless_antigravity_tab_is_replaced_only_while_proved_dead(self):
        for case in ('exact', 'unrelated leaf', 'split tab', 'wakes before close', 'foreign Run'):
            with self.subTest(case=case):
                self.setUp()
                desk = self.desk
                binding = _binding(OLD, str(self.worktree))
                desk.run(RUN, OLD, 4, f"{binding['tabId']}:{binding['leafId']}")
                self.receipt(OLD, self.ROUTE, objective='issue-1166', run=RUN)
                # Dec 17 A3: new handle, same tab, leaf and workspace, no process incarnation or PTY.
                restored = desk.pane(PANE, str(self.worktree), connected=False, ptyId=None, incarnationId=None,
                                     writable=False, verdict='exited', agentIdentity='antigravity',
                                     tabId=binding['tabId'], leafId=binding['leafId'])
                if case == 'unrelated leaf':
                    restored['leafId'] = 'leaf-other'
                elif case == 'split tab':
                    desk.pane(ELSEWHERE, str(self.worktree), tabId=binding['tabId'], leafId='leaf-sibling',
                              agentIdentity=None)
                elif case == 'wakes before close':
                    def wake(words):
                        if PANE in words:
                            restored.update(connected=True, ptyId='pty-new', incarnationId='inc-woken', writable=True)

                    desk.before['terminal', 'show'] = wake
                elif case == 'foreign Run':
                    desk.run(OTHER_RUN, PANE, 2, f"{restored['tabId']}:{restored['leafId']}")

                def sleeping():
                    return ([{'kind': 'terminal', 'hostId': 'local', 'state': 'sleeping',
                              'orcaSessionId': OTHER_SESSION}] if PANE in desk.panes else [])

                with (patch.object(desk, 'sessions', side_effect=sleeping),
                      patch.object(desk, 'start', self.start_antigravity),
                      patch.object(cl, '_prove_agy_coordinator_process', return_value={'pid': 3999}),
                      patch.object(cl, '_assess_kept_coordinator_route', return_value=(True, None)),
                      patch.object(cl, '_preflight_coordinator_agy')):
                    report, item = self.recover()
                if case == 'exact':
                    self.assertTrue(report['ok'], item)
                    self.assertEqual((item['status'], item['closed_restored_tabs']), ('fresh', [PANE]))
                    self.assertEqual(desk.closed(), [PANE])
                    self.assertEqual(desk.runs[RUN]['coordinator_handle'], item['handle'])
                    self.assertLess(next(i for i, call in enumerate(desk.calls) if call[:2] == ('terminal', 'close')),
                                    desk.calls.index(self.created()[0]))
                else:
                    self.assertEqual((item['status'], desk.closed(), self.created(), desk.uses(), desk.sent()),
                                     ('held', [], [], [], []))


class CoordinatorWorkspaceEvidenceTests(CoordinatorDesk):
    def test_workspace_hold_records_exact_path_and_branch_matches_without_writes(self):
        self.desk.run(RUN, OLD, 4, 'tab-old:leaf-old')
        self.receipt(OLD, objective='issue-1166', run=RUN, provider_session=SESSION)
        worktree = str(self.worktree)
        base = {'path': worktree, 'hostId': 'local', 'isArchived': False,
                'branch': 'refs/heads/orca/issue-1166', 'isMainWorktree': False}

        cases = (
            ('no eligible matches', [
                dict(base, id='ws-archived', instanceId='inst-archived', isArchived=True),
                dict(base, id='ws-elsewhere', instanceId='inst-elsewhere', path=worktree + '-elsewhere'),
                dict(base, id='ws-remote', instanceId='inst-remote', hostId='remote'),
            ], 2, 0, 1, 2, 1),
            ('duplicate local matches', [
                dict(base, id=f'ws-{index}', instanceId=f'inst-{index}') for index in range(10)
            ], 10, 10, 0, 8, 0),
        )
        for name, rows, exact, eligible, branch_only, exact_size, branch_size in cases:
            with self.subTest(name=name):
                self.desk.before['worktree', 'list'] = lambda _words: self.desk.reply(
                    worktrees=rows, totalCount=len(rows), truncated=False,
                    hostScope={'hostIds': ['local'], 'omittedHostIds': []},
                )
                _, item = self.recover()
                self.assertUntouched(item, 'coordinator_workspace_unproved')
                evidence = item['workspace_inventory']
                self.assertEqual((evidence['runtime'], evidence['total'], evidence['exact_path_count'],
                                  evidence['eligible_count'], evidence['branch_elsewhere_count']),
                                 (self.desk.runtime, len(rows), exact, eligible, branch_only))
                self.assertEqual(len(evidence['exact_path_rows']), exact_size)
                self.assertEqual(len(evidence['branch_elsewhere_rows']), branch_size)
                if not eligible:
                    self.assertEqual({row['host_id'] for row in evidence['exact_path_rows']}, {'local', 'remote'})
                    self.assertTrue(any(row['is_archived'] for row in evidence['exact_path_rows']))
                    self.assertEqual(evidence['branch_elsewhere_rows'][0]['path'], worktree + '-elsewhere')


class CoordinatorSessionTests(unittest.TestCase):
    """What a receipt and /proc say about a coordinator's provider session."""

    def test_write_and_update_coordinator_launch_persists_session_objective_run_and_rejects_conflict(self):
        wt = '/home/j3w1/worktrees/os/issue-1166'
        binding = _binding(worktree=wt)
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}
        placement = ['proj-1', None, None]
        pty = {'tty': 1, 'dev': 10, 'ino': 20, 'session': {'pid': 100, 'start_ticks': '11'}}
        parent = {'pid': 101, 'start_ticks': '12'}
        proc_rec = {'pid': 102, 'start_ticks': '13'}
        sess1 = '11111111-1111-4111-8111-111111111111'
        sess2 = '22222222-2222-4222-8222-222222222222'

        with tempfile.TemporaryDirectory() as tmp:
            status_path = pathlib.Path(tmp) / 'term_coord-1.coordinator'
            with patch.object(cl, 'boot_id', return_value='boot-1'), \
                 patch('ce_roles_thin.status_directory', side_effect=lambda p, **kw: os.open(p, os.O_RDONLY | os.O_DIRECTORY)), \
                 patch.object(cl, 'coordinator_status_path', return_value=status_path), \
                 patch('ce_core.uidgid', return_value=(os.getuid(), os.getgid())):
                # Write initial receipt without provider_session (normal first-run Codex start)
                written = cl.write_coordinator_launch(
                    status_path, binding, proc_rec, parent, route, placement, pty,
                    '/usr/local/bin/codex', objective='issue-1166',
                )
                self.assertIsNotNone(written)
                rec = json.loads(status_path.read_text())
                self.assertEqual(rec['objective'], 'issue-1166')
                self.assertNotIn('provider_session', rec)
                self.assertNotIn('run', rec)

                # Atomically persist provider_session and run via update_coordinator_launch_metadata
                updated = cl.update_coordinator_launch_metadata(
                    pathlib.Path(wt), binding,
                    provider_session=sess1, run='run_aaaa11112222',
                    expected_nonce=rec['nonce'],
                )
                self.assertIsNotNone(updated)
                rec2 = json.loads(status_path.read_text())
                self.assertEqual(rec2['provider_session'], sess1)
                self.assertEqual(rec2['objective'], 'issue-1166')
                self.assertEqual(rec2['run'], 'run_aaaa11112222')

                # Idempotent re-update with same values succeeds
                again = cl.update_coordinator_launch_metadata(
                    pathlib.Path(wt), binding,
                    provider_session=sess1, objective='issue-1166', run='run_aaaa11112222',
                )
                self.assertIsNotNone(again)

                # Conflicting provider_session or run is refused (fail-closed)
                conflict_sess = cl.update_coordinator_launch_metadata(
                    pathlib.Path(wt), binding, provider_session=sess2,
                )
                self.assertIsNone(conflict_sess)
                conflict_run = cl.update_coordinator_launch_metadata(
                    pathlib.Path(wt), binding, run='run_bbbb33334444',
                )
                self.assertIsNone(conflict_run)
                self.assertEqual(json.loads(status_path.read_text())['provider_session'], sess1)

                # Handoff accepts resume_session, objective, run
                handoff_path = pathlib.Path(tmp) / 'term_coord-1.handoff'
                staged = cl._write_coordinator_handoff(
                    handoff_path, binding, route, '/usr/local/bin/codex', 'Coordinator',
                    ticket='a' * 32, worktree=pathlib.Path(wt),
                    resume_session=sess1, objective='issue-1166', run='run_aaaa11112222',
                )
                self.assertIsNotNone(staged)
                hrec = json.loads(handoff_path.read_text())
                self.assertEqual(hrec['resume_session'], sess1)
                self.assertEqual(hrec['objective'], 'issue-1166')
                self.assertEqual(hrec['run'], 'run_aaaa11112222')

    def test_start_guarded_coordinator_codex_captures_and_persists_provider_session(self):
        wt = '/home/j3w1/worktrees/os/issue-1166'
        binding = _binding(handle='term_codex-1', worktree=wt)
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}
        codex_sess = '33333333-3333-4333-8333-333333333333'
        receipt = {
            'schema': cl.COORDINATOR_RECORD_SCHEMA,
            'role': 'coordinator',
            'route': route,
            'terminal': binding,
            'nonce': 'a' * 32,
            'boot_id': 'boot-1',
            'objective': 'issue-1166',
        }
        updated_calls = []

        def fake_orca(_native, *argv, **kw):
            if argv[:2] == ('terminal', 'wait'):
                return {'wait': {'satisfied': True, 'blockedReason': None}}
            if argv[:2] == ('terminal', 'read'):
                return {
                    'terminal': {
                        'handle': 'term_codex-1',
                        'source': 'screen',
                        'truncated': False,
                        'tail': [
                            '› ',
                            f'gpt-6.2-sol medium · {codex_sess} · 100% left',
                        ],
                    },
                }
            raise AssertionError(f'Unexpected orca call: {argv}')

        def fake_update(worktree, b, *, provider_session=None, objective=None, run=None, expected_nonce=None):
            updated_calls.append({
                'worktree': str(worktree),
                'handle': b['handle'],
                'provider_session': provider_session,
                'objective': objective,
                'run': run,
                'expected_nonce': expected_nonce,
            })
            return {**receipt, 'provider_session': provider_session}

        with patch.object(cl, '_normalize_coordinator_worktree', return_value=pathlib.Path(wt)), \
             patch.object(cl, 'reserved_role_worktree_reason', return_value=None), \
             patch.object(cl, '_is_registered_repo', return_value=True), \
             patch.object(cl, '_launch_coordinator_pane', return_value={'ok': True, 'terminal': binding, 'route': route}) as launch_mock, \
             patch.object(cl, '_local_call', side_effect=fake_orca), \
             patch.object(cl, '_verify_coordinator_replacement', return_value=(dict(receipt), None)), \
             patch.object(cl, 'update_coordinator_launch_metadata', side_effect=fake_update), \
             patch.object(cl, '_send_coordinator_prompt', return_value=(True, None)), \
             patch('ce_roles_thin.agent_executable', return_value='/usr/local/bin/codex'), \
             patch('ce_roles_thin.coordinator_route_tier', return_value='standard'):
            res = cl.start_guarded_coordinator(
                wt, route, issue_number=1166, lead_run='run_lead1234', lock_held=True,
            )

        self.assertTrue(res['ok'], res)
        self.assertEqual(launch_mock.call_args.kwargs.get('objective'), 'issue-1166')
        self.assertEqual(len(updated_calls), 1)
        self.assertEqual(updated_calls[0]['provider_session'], codex_sess)
        self.assertEqual(updated_calls[0]['objective'], 'issue-1166')
        self.assertEqual(updated_calls[0]['expected_nonce'], 'a' * 32)

    def test_capture_codex_session_rejects_mismatched_footer_route(self):
        wt = '/home/j3w1/worktrees/os/issue-1166'
        binding = _binding(handle='term_codex-2', worktree=wt)
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}
        codex_sess = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
        receipt = {'nonce': 'c' * 32, 'route': route, 'terminal': binding}

        def fake_orca(_native, *argv, **kw):
            return {
                'terminal': {
                    'handle': 'term_codex-2', 'source': 'screen', 'truncated': False,
                    # Mismatched effort (high instead of medium)
                    'tail': ['› ', f'gpt-6.2-sol high · {codex_sess} · 99% left'],
                },
            }

        with patch.object(cl, '_local_call', side_effect=fake_orca), \
             patch.object(cl, 'update_coordinator_launch_metadata') as upd_mock:
            out = cl._capture_and_persist_codex_coordinator_session(
                pathlib.Path(wt), binding, route, receipt, objective='issue-1166',
            )
        upd_mock.assert_not_called()
        self.assertNotIn('provider_session', out)

    def test_prove_coordinator_session_absent_uses_real_descriptor_claim_signature(self):
        sess = '77777777-7777-4777-8777-777777777777'
        wt = '/home/j3w1/worktrees/os/issue-1166'
        uid = os.getuid()

        with tempfile.TemporaryDirectory() as tmp:
            fake_proc = pathlib.Path(tmp) / 'proc'
            fake_proc.mkdir()
            # Unrelated process: must return True (no TypeError from _session_descriptor_claim!)
            _fake_proc(fake_proc, 42001, uid=uid, cmdline=['/usr/bin/bash', '-l'], fds={'3': '/dev/null'})
            with patch('ce_core.uidgid', return_value=(uid, os.getgid())):
                self.assertTrue(cl._prove_coordinator_session_absent(wt, sess, proc=fake_proc))

            # Process holding rollout FD for session -> must return False
            _fake_proc(
                fake_proc, 42002, uid=uid, cmdline=['/usr/local/bin/codex'],
                fds={'7': f'/home/j3w1/.config/orca/codex-runtime-home/home/sessions/2026/12/16/rollout-1-{sess}.jsonl'},
            )
            with patch('ce_core.uidgid', return_value=(uid, os.getgid())):
                self.assertFalse(cl._prove_coordinator_session_absent(wt, sess, proc=fake_proc))

    def test_the_launcher_resumes_exactly_the_handed_over_session(self):
        """The argv that the recovery desk gives a started provider is the one the real launcher runs."""
        worktree, recorded = '/home/j3w1/worktrees/os/issue-1166', {}
        pane = dict(_binding(), executionHostId='local', connected=True, orphaned=False, title='Coordinator')

        def record(_worktree, route, **bound):
            recorded.update(bound)
            return pathlib.Path('/nowhere/receipt'), b'{}'

        for route in (CLAUDE, CODEX):
            handoff = {'terminal': _binding(), 'title': 'Coordinator', 'resume_session': SESSION, 'objective': 'issue-1166',
                       'run': RUN, 'reserved_tier': 'standard', 'step_tier': 'complex'}
            with self.subTest(agent=route['agent']), \
                    patch.object(cl, '_is_registered_repo', return_value=True), \
                    patch.object(cl, 'reserved_role_worktree_reason', return_value=None), \
                    patch.object(cl, '_resolve_coordinator_executable', side_effect=lambda _agent, path, **_: path), \
                    patch.object(cl, '_local_call', return_value={'terminal': pane}), \
                    patch.object(cl, 'analyst_pane_matches', return_value=True), \
                    patch.object(cl, '_consume_coordinator_handoff', return_value=handoff), \
                    patch.object(cl, 'record_coordinator_launch', side_effect=record), \
                    patch.object(roles, 'agent_executable', side_effect=lambda agent: '/usr/bin/' + agent), \
                    patch.object(c, 'HOME', pathlib.Path('/home/j3w1')), \
                    patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch('pathlib.Path.cwd', return_value=pathlib.Path(worktree)), \
                    patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': PANE}), patch('os.execve') as execve:
                cl.main(['start', '--launch-ticket', 'a' * 32, route['agent'], route['model'], route['effort']])
                self.assertEqual(execve.call_args.args[1], fenced_argv(route, SESSION))
                self.assertEqual({key: recorded[key] for key in ('provider_session', 'objective', 'run',
                                                                 'reserved_tier', 'step_tier')},
                                 {'provider_session': SESSION, 'objective': 'issue-1166', 'run': RUN,
                                  'reserved_tier': 'standard', 'step_tier': 'complex'})

    def test_root_leaves_the_files_it_creates_with_their_owner(self):
        """Recovery runs as root, and the coordinator itself needs the same lock and marker afterwards."""
        with tempfile.TemporaryDirectory() as tmp, patch.object(c, 'HOME', pathlib.Path(tmp)), \
                patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                patch.object(roles, 'CLAUDE_STATUS_DIR', pathlib.Path(tmp) / 'status'), \
                patch.object(roles, '_give_to_owner') as given:
            worktree = pathlib.Path(tmp) / 'worktrees/os/issue-1166'
            given.side_effect = lambda fd: names.append(pathlib.Path(os.readlink(f'/proc/self/fd/{fd}')).suffix)
            names = []
            with cl._coordinator_worktree_lock(worktree):
                self.assertIn('.lock', names)
            self.assertTrue(cl._record_coordinator_adoption(worktree, _binding(), 'issue-1166', CLAUDE))
            self.assertNotEqual(names[-1], '.lock')
            self.assertTrue(cl._is_coordinator_adopted(worktree, _binding(), 'issue-1166'))


class EmptyInputTests(unittest.TestCase):
    """Nothing is typed into a pane unless its screen and process prove that nobody else's text is there."""

    WORKTREE = '/home/j3w1/worktrees/os/issue-1166'
    PROMPT = '~/worktrees/os/issue-1166 \ue0b0  orca/issue-1166 \ue0b0'

    def gap(self, agent, *tail, **frame):
        pane = {'handle': PANE, 'worktreePath': self.WORKTREE, 'agentIdentity': agent}
        screen = dict({'handle': PANE, 'source': 'screen', 'truncated': False, 'limited': False, 'tail': list(tail)}, **frame)
        with patch.object(c, 'HOME', pathlib.Path('/home/j3w1')):
            return roles.composer_gap(screen, pane)

    def test_orca_empty_composers_need_the_exact_footer_and_no_other_input(self):
        claude = [RULE, '❯', RULE]
        mode = '⏵⏵ bypass permissions on (shift+tab to cycle)'
        status = 'ce-dev-analysts Opus 5.5 high ctx ━━━━━━ ⏱ 18h45'
        prompt = '› Ask Codex to do anything'
        display = 'GPT-6.3-Astra high · ~/.local/share/ce-dev-analysts · 94% left'
        shortcuts = '← for agents · ? for shortcuts'
        shell = '~/worktrees/os/issue-1166 \ue0b0 \ue0a0 master ± \ue0b0'
        for agent, rows in (
                ('claude', [*claude, status, mode + ' · ← 1 agent']),
                ('claude', [*claude, "claude-opus-5-5 · {'level': 'high'}", mode + ' · ⧉ 2']),
                ('codex', [prompt, display, shortcuts]),
                ('codex', [prompt, 'GPT-6.3-Astra high · ' + SESSION, shortcuts + '    ⚠ 1 warning · f2 to view']),
                (None, [shell]), (None, [shell.replace(' ±', '')])):
            with self.subTest(rows=rows):
                self.assertIsNone(self.gap(agent, *rows))
                self.assertIsNotNone(self.gap(agent, *rows, draft='keep'))
        for agent, rows in (
                ('claude', [*claude, status, mode + ' · select an option']),
                ('claude', [RULE, '❯', status, RULE, mode]),
                ('codex', [prompt, display, 'Press enter to select']),
                ('codex', [prompt, display, shortcuts + ' draft']),
                ('codex', [prompt, 'GPT-6.3-Astra high · draft', shortcuts]),
                ('codex', [prompt, 'a second line', display, shortcuts]),
                ('codex', ['›', display]), ('codex', ['› 1. Continue', display, shortcuts]),
                (None, [shell + ' echo ' + shell])):
            with self.subTest(rows=rows):
                self.assertIsNotNone(self.gap(agent, *rows))

    def test_claude_host_gauges_and_standing_role_status_require_an_empty_prompt(self):
        for status in (
                'ce-dev-analysts Opus 5.5 high ctx ━━━━━━ 7d ━━━━━━ ⏱ 19h23 +48 −0',
                'ce-dev-analysts Opus 5.5 high ctx ━━━━━━ ⏱ 19h23 +47 −0',
                '◆ Analyst · pod · topic',
                '◆ Director·os Opus 5.5 medium ctx ━━━━━━ 5h ━━━━━━ 1% 2h05 ⇄ 7d ━━━━━━ 23% 3d4h',
                '◆ Lead·os·#1178✓ Opus 5.5 high ctx ━━━━━━ 5h ━━━━━━ 7d ━━━━━━ 0% 7m ⇄ +0 −12',
                'pod·topic·⎇ orca/issue-1178·#1178✎ Sonnet 5.5 ctx ━━━━━━ 5h ━━━━━━ 20% ⏱ 7m',
                '◆ Lead·pod Sonnet 5.5 medium ctx ━━━━━━'):
            with self.subTest(status=status):
                self.assertIsNone(self.gap('claude', RULE, '❯', RULE, status))
                self.assertIsNotNone(self.gap('claude', RULE, '❯ keep', RULE, status))
                for extra in ('draft', 'Select an option', 'esc to interrupt'):
                    self.assertIsNotNone(self.gap('claude', RULE, '❯', RULE, status + ' ' + extra))
                    self.assertIsNotNone(self.gap('claude', RULE, '❯', RULE, status, extra))

    def test_agnoster_status_separator_and_staged_or_tracking_branch(self):
        for task, prompt in (
                ('director', '✘ \ue0b0 ~/worktrees/os/director \ue0b0 \ue0a0 orca/ce-director \ue0b0'),
                ('lead', '~/worktrees/os/lead \ue0b0 \ue0a0 orca/ce-lead ✚ \ue0b0'),
                ('lead', '~/worktrees/os/lead \ue0b0 ↰ orca/ce-lead ±✚ \ue0b0'),
                ('lead', '~/worktrees/os/lead \ue0b0 ↱ orca/ce-lead ✚± \ue0b0'),
                ('lead', '~/worktrees/os/lead \ue0b0 ⇅ orca/ce-lead ± \ue0b0')):
            with self.subTest(prompt=prompt), patch.object(self, 'WORKTREE', '/home/j3w1/worktrees/os/' + task):
                self.assertIsNone(self.gap(None, prompt))
                self.assertIsNotNone(self.gap(None, prompt + ' echo keep'))
                self.assertIsNotNone(self.gap(None, prompt + ' echo keep \ue0b0'))

    def test_codex_wrapped_worktree_status_allows_only_the_footer_to_continue(self):
        prompt, hints = '› Ask Codex to do anything', '← for agents · ? for shortcuts'
        first = 'GPT-6.3-Astra high · ~/.local/share/ce-dev-analysts · 94% left · 5h 90% left ·'
        second = 'weekly 40% left'
        meta = [{}, {}, {'wrapped': True}, {}]
        self.assertIsNone(self.gap('codex', prompt, first, second, hints))
        self.assertIsNone(self.gap('codex', prompt, first + ' weekly 40% le', 'ft', hints))
        self.assertIsNone(self.gap('codex', prompt, first, second, hints, tailRows=meta))
        self.assertIsNone(self.gap('codex', prompt, first + ' weekly 40% le', 'ft', hints, tailRows=meta))
        for rows in ((prompt, first, 'draft', hints), (prompt, first, 'Press enter to select', hints),
                     (prompt, first, second, 'Press enter to select'), ('› keep', first, second, hints),
                     (prompt, 'a second line', first + ' ' + second, hints)):
            with self.subTest(rows=rows):
                self.assertIsNotNone(self.gap('codex', *rows))
                self.assertIsNotNone(self.gap('codex', *rows, tailRows=meta))
        self.assertIsNotNone(self.gap('codex', prompt, first, second, hints, tailRows=[{}, {'wrapped': True}, {}, {}]))

    def test_codex_session_retains_explicit_flags_and_rejects_competing_resume_ids(self):
        for args in (['--session-id', SESSION], ['--resume=' + SESSION], ['--no-daemon', 'resume', SESSION]):
            with self.subTest(args=args):
                self.assertEqual(restart._session('codex', ['codex', *args]), SESSION)
                self.assertIsNone(restart._session('codex', ['codex', *args, 'resume', OTHER_SESSION]))

    def test_footer_like_drafts_selection_and_stale_shell_prompts_are_not_empty(self):
        footer = 'gpt-6.2-sol medium · ' + SESSION
        for agent, rows in (
                ('codex', ['›', '', '? for shortcuts', footer]),
                ('codex', ['›', '', footer, footer]),
                ('codex', ['›', '99% context left']),
                ('claude', [RULE, '❯', RULE, 'Choose a selection to continue']),
                ('claude', [RULE, '❯', RULE, 'status', 'press enter to confirm']),
                (None, ['text ' + self.PROMPT]), (None, [self.PROMPT + ' echo ' + self.PROMPT])):
            with self.subTest(rows=rows):
                self.assertIsNotNone(self.gap(agent, *rows))

    def test_only_a_proved_empty_line_is_empty(self):
        footer, typed, unread = f'gpt-6.2-sol medium \u00b7 {SESSION}', 'unsent_composer_text', 'composer_state_unverified'
        for agent, tail, frame, expected in (
                ('claude', (RULE, '\u276f', RULE, 'status'), {}, None),
                ('claude', (RULE, '\u276f Try "fix the tests"', RULE), {}, typed),
                ('claude', (RULE, '\u276f', 'second line', RULE), {}, typed),
                ('claude', ('\u276f',), {}, unread),
                ('claude', (RULE, '\u276f', RULE), {'draft': 'kept aside'}, typed),
                ('codex', ('\u203a', '', footer), {}, None),
                ('codex', ('\u203a Ask Codex to do anything', '', footer), {}, typed),
                ('codex', ('\u203a', 'a draft below a blank line', footer), {}, typed),
                (None, ('output', self.PROMPT), {}, None),
                (None, ('\u2718 ' + self.PROMPT, ''), {}, None),
                (None, (self.PROMPT + ' echo \u276f',), {}, typed),
                (None, (self.PROMPT.replace('1166', '1'),), {}, unread),
                (None, ('j3w1@dev ~ % echo %',), {}, unread),
                (None, (self.PROMPT,), {'limited': True}, unread),
                (None, (self.PROMPT,), {'source': 'stream'}, unread)):
            with self.subTest(agent=agent, tail=tail, frame=frame):
                self.assertEqual(self.gap(agent, *tail, **frame), expected)

    def test_only_one_idle_foreground_zsh_is_a_shell_to_type_into(self):
        pane = dict(_binding(worktree=self.WORKTREE))
        row = {'pid': 42001, 'uid': os.getuid(), 'group': 42001, 'foreground': 42001, 'tty': 1}
        for name, exe, changes, in_grp, idle in (
            ('shell', 'zsh', {}, True, True), ('outside_orca', 'zsh', {}, False, False),
            ('program', 'vim', {}, True, False),
            ('background', 'zsh', {'foreground': 42009}, True, False), ('nothing', None, {}, True, False),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch.object(roles, 'orca_service_group_before', return_value=(4000, '/ce.slice/ce-workloads.slice/orca-serve.service')), \
                    patch.object(roles, 'in_orca_service', return_value=in_grp), \
                    patch.object(cl, 'analyst_pane_matches', return_value=True), \
                    patch.object(roles, 'process_stat', return_value=dict(row, **changes)):
                if exe:
                    folder = pathlib.Path(tmp) / '42001'
                    folder.mkdir()
                    (folder / 'cwd').symlink_to(self.WORKTREE)
                    (folder / 'exe').symlink_to('/usr/bin/' + exe)
                with contextlib.nullcontext() if idle else self.assertRaisesRegex(roles.RoleProblem, 'nothing was typed'):
                    roles._prove_idle_shell_process(pane, proc=pathlib.Path(tmp))


if __name__ == '__main__':
    unittest.main()
