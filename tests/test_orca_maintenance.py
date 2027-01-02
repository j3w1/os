"""dev.orca.maintain and dev.orca.status against a fake Orca CLI and a fake store; no live Orca, store or unit."""
import contextlib
import copy
import errno
import hashlib
import io
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import Mock, patch

import support  # noqa: F401  (kit/lib on the path; owner guard)
import om_admin
import om_admin_capabilities as caps
import om_admin_exec as ex
import om_orca_maintenance as om
import om_orca_window
import om_orca_update as u

class OrcaRestartReportTests(unittest.TestCase):
    def test_claude_session_uses_configured_directory_without_following_legacy_symlink(self):
        import om_orca_restart as restart

        home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = home / '.local/state/claude'
        sessions = config / 'sessions'
        sessions.mkdir(mode=0o700, parents=True)
        (home / '.claude').symlink_to(config, target_is_directory=True)
        receipt = sessions / '80.json'
        session = 'aaaaaaaa-0000-4000-8000-000000000001'
        receipt.write_text(json.dumps({'pid': 80, 'procStart': '160', 'cwd': str(home),
                                       'kind': 'interactive', 'sessionId': session}))
        receipt.chmod(0o600)
        with (patch.object(restart.c, 'HOME', home),
              patch.object(restart.c, 'uidgid', return_value=(os.getuid(), os.getgid()))):
            self.assertEqual(restart._current_claude_session({'pid': 80, 'start_ticks': '160'}, str(home)), session)
            self.assertIsNone(restart._current_claude_session({'pid': 80, 'start_ticks': '161'}, str(home)))

    def test_claude_observation_requires_native_pty_and_stable_kernel_session(self):
        import om_orca_restart as restart

        home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        executable = home / 'claude'
        executable.touch()
        proc = home / 'proc'
        candidate = proc / '80'
        candidate.mkdir(parents=True)
        (candidate / 'exe').symlink_to(executable)
        (candidate / 'cwd').symlink_to(home)
        (candidate / 'environ').write_bytes(b'ORCA_TERMINAL_HANDLE=term_claude\0ORCA_PANE_KEY=tab:leaf\0')
        (candidate / 'cmdline').write_bytes(b'claude\0')
        term = {'handle': 'term_claude', 'agentIdentity': 'claude', 'tabId': 'tab', 'leafId': 'leaf',
                'worktreePath': str(home), 'worktreeId': 'workspace', 'ptyId': 'pty-native',
                'executionHostId': 'local', 'connected': True}
        runtime = '6a1277ca-79e0-4e81-b6ad-5105144fae60'
        reply = {'ok': True, '_meta': {'runtimeId': runtime}, 'result': {'worktrees': [
            {'worktreeId': 'workspace', 'sessions': [{'sessionId': 'pty-native', 'paneKey': 'tab:leaf', 'pid': 79}]}]}}
        roots = restart._diagnostic_pty_roots({'term_claude': term}, reply, runtime)
        self.assertEqual(roots, {'term_claude': 79})
        self.assertEqual(restart._diagnostic_pty_roots({'term_claude': term}, reply, 'wrong-runtime'), {})
        identity = {'pid': 80, 'uid': os.getuid(), 'tty': 1, 'session': 79,
                    'group': 80, 'foreground': 80, 'start_ticks': '160'}
        root = dict(identity, pid=79, group=79, start_ticks='158')
        process_ids = {'79': 158, '80': 160}
        session = 'aaaaaaaa-0000-4000-8000-000000000001'
        sessions = home / '.claude' / 'sessions'
        sessions.mkdir(parents=True, mode=0o700)
        receipt = sessions / '80.json'
        recorded = {'pid': 80, 'procStart': '160', 'cwd': str(home), 'kind': 'interactive', 'sessionId': session}
        receipt.write_text(json.dumps(recorded))
        receipt.chmod(0o600)
        with (patch('om_roles_thin.agent_executable', return_value=str(executable)),
              patch.object(restart.c, 'HOME', home),
              patch.object(restart.c, 'uidgid', return_value=(os.getuid(), os.getgid())),
              patch.object(restart, 'process_stat', side_effect=lambda pid, **_: identity if pid == 80 else root)):
            args = ({'term_claude': term}, process_ids)
            rows = restart._providers(*args, proc=proc, pty_roots=roots)
            self.assertEqual([row['session'] for row in rows], [session])
            for key in ('tty', 'session', 'start_ticks'):
                with self.subTest(key=key), patch.dict(root, {key: 'different'}):
                    self.assertEqual(restart._providers(*args, proc=proc, pty_roots=roots), [])
            (candidate / 'cmdline').write_bytes(f'claude\0--resume\0{session}\0'.encode())
            for invalid in (dict(recorded, procStart='159'), dict(recorded, cwd='/different'),
                            dict(recorded, sessionId='bbbbbbbb-0000-4000-8000-000000000002')):
                with self.subTest(receipt=invalid):
                    receipt.write_text(json.dumps(invalid))
                    self.assertIsNone(restart._providers(*args, proc=proc, pty_roots=roots)[0]['session'])
            receipt.unlink()
            self.assertIsNone(restart._providers(*args, proc=proc, pty_roots=roots)[0]['session'])

    def test_diagnostic_pty_roots_matches_null_or_missing_pane_key_and_refuses_conflicts(self):
        import om_orca_restart as restart

        runtime = '6a1277ca-79e0-4e81-b6ad-5105144fae60'
        term = {'handle': 'term_a', 'tabId': 'tab-1', 'leafId': 'leaf-1',
                'worktreeId': 'wt-1', 'ptyId': 'pty-1'}

        def reply(*sessions, worktree_id='wt-1'):
            return {'ok': True, '_meta': {'runtimeId': runtime}, 'result': {
                'worktrees': [{'worktreeId': worktree_id, 'sessions': list(sessions)}],
            }}

        # Null or missing paneKey matches by worktreeId + sessionId with one unique pid.
        self.assertEqual(
            restart._diagnostic_pty_roots({'term_a': term}, reply({'sessionId': 'pty-1', 'paneKey': None, 'pid': 79}), runtime),
            {'term_a': 79},
        )
        self.assertEqual(
            restart._diagnostic_pty_roots({'term_a': term}, reply({'sessionId': 'pty-1', 'pid': 79}), runtime),
            {'term_a': 79},
        )
        # Present paneKey that differs (or is non-string / empty) still refuses.
        for bad_key in ('tab-1:other-leaf', 'other:leaf-1', '', 123):
            with self.subTest(bad_key=bad_key):
                self.assertEqual(
                    restart._diagnostic_pty_roots(
                        {'term_a': term}, reply({'sessionId': 'pty-1', 'paneKey': bad_key, 'pid': 79}), runtime),
                    {},
                )
        # Two sessions with the same (worktreeId, sessionId) refuse even when one or both have null paneKey.
        for pair in (
            ({'sessionId': 'pty-1', 'paneKey': None, 'pid': 79}, {'sessionId': 'pty-1', 'paneKey': None, 'pid': 80}),
            ({'sessionId': 'pty-1', 'paneKey': 'tab-1:leaf-1', 'pid': 79}, {'sessionId': 'pty-1', 'paneKey': None, 'pid': 80}),
            ({'sessionId': 'pty-1', 'paneKey': 'tab-1:leaf-1', 'pid': 79}, {'sessionId': 'pty-1', 'paneKey': 'other:leaf', 'pid': 80}),
        ):
            with self.subTest(pair=pair):
                self.assertEqual(restart._diagnostic_pty_roots({'term_a': term}, reply(*pair), runtime), {})
        # Two tabs resolving to the same pid refuse both.
        term_b = {'handle': 'term_b', 'tabId': 'tab-2', 'leafId': 'leaf-2',
                  'worktreeId': 'wt-1', 'ptyId': 'pty-2'}
        dup_pid = reply({'sessionId': 'pty-1', 'paneKey': None, 'pid': 79},
                        {'sessionId': 'pty-2', 'paneKey': None, 'pid': 79})
        self.assertEqual(restart._diagnostic_pty_roots({'term_a': term, 'term_b': term_b}, dup_pid, runtime), {})

    def test_antigravity_restart_matches_the_binary_execed_by_the_managed_launcher(self):
        import om_orca_restart as restart
        with tempfile.TemporaryDirectory() as directory:
            home = pathlib.Path(directory)
            version = home / '.local/share/agy/versions/1.5.22'
            version.mkdir(parents=True)
            wrapper, binary = version / 'launch-agy', version / 'agy'
            wrapper.touch()
            binary.touch()
            proc = home / 'proc'
            process = proc / '80'
            process.mkdir(parents=True)
            (process / 'exe').symlink_to(binary)
            (process / 'cwd').symlink_to(home)
            (process / 'environ').write_bytes(b'ORCA_TERMINAL_HANDLE=term_agy\0ORCA_PANE_KEY=tab:leaf\0')
            session = 'aaaaaaaa-0000-4000-8000-000000000001'
            (process / 'cmdline').write_bytes(f'agy\0--conversation\0{session}\0'.encode())
            terminal = {'handle': 'term_agy', 'agentIdentity': 'antigravity', 'tabId': 'tab', 'leafId': 'leaf',
                        'worktreePath': str(home)}
            owner = os.getuid()
            with patch('om_toolchain.HOME', home), patch('om_roles_thin.agent_executable', return_value=str(wrapper)), \
                    patch.object(restart.c, 'uidgid', return_value=(owner, os.getgid())), \
                    patch.object(restart, 'process_stat',
                                 return_value={'uid': owner, 'tty': 1, 'group': 1, 'foreground': 1, 'start_ticks': '160'}):
                rows = restart._providers({'term_agy': terminal}, {'80': 160}, proc=proc)
            self.assertEqual([row['session'] for row in rows], [session])

    def test_ready_invocation_reports_proved_seats_once_and_shares_status_text(self):
        from unittest.mock import Mock
        import om_orca_restart as restart
        from om_telegram_results import work_internal

        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            service = lambda: {'ActiveState': 'active', 'InvocationID': 'a' * 32,
                               'ControlGroup': '/orca-serve.service', 'MainPID': '50'}
            ready = Mock()
            triggered = []
            self.assertIsNone(restart.run(service=service, ready=ready, on_ready=lambda: triggered.append(True)))
            ready.assert_called_once_with('a' * 32)
            self.assertEqual(triggered, [True])

            from om_owner_requests import Refused

            admin, peer = Mock(), Mock()
            admin.store.root = root / 'admin'
            request = {'v': 1, 'op': 'work.status'}
            allowed = {'kind': 'owner-question-view'}
            with patch('om_work.status.read_text', return_value='Cached facts') as read:
                with self.assertRaisesRegex(Refused, 'verified owner or Orca peer'):
                    work_internal(admin, request, allowed)
                with self.assertRaisesRegex(Refused, 'verified owner or Orca peer'):
                    work_internal(admin, request, {'kind': 'relay'}, peer)
                read.assert_not_called()
                peer.check.assert_not_called()
                reply = work_internal(admin, request, allowed, peer)
            self.assertEqual(reply, {'ok': True, 'text': 'Cached facts'})
            peer.check.assert_called_once()
            read.assert_called_once_with(root / 'monitor')

    def test_non_object_launch_receipt_holds_only_that_seat(self):
        summary = {
            'ok': False,
            'roles': {'ok': True, 'items': [
                {'label': 'Director', 'status': 'back', 'code': 'resumed', 'fenced': True, 'associated': True},
            ], 'errors': []},
            'analysts': {'ok': True, 'items': [], 'errors': []},
            'coordinators': {'ok': False, 'items': [
                {'label': 'Coordinator invalid', 'status': 'held', 'code': 'invalid_launch_receipt',
                 'fenced': False, 'associated': False},
            ], 'errors': []},
        }
        result_html = om.format_owner_restart_result(
            summary, action='restart', pre_stop_seats=['Director', 'Coordinator invalid'],
        )
        self.assertFalse(result_html.startswith('✅'))
        self.assertNotIn('All ', result_html)
        self.assertIn('1 missing', result_html)
        self.assertIn('launch record could not be read', result_html)
        self.assertNotIn('invalid_launch_receipt', result_html)

    def test_pending_restart_report_replays_the_same_recipient_body_and_id(self):
        from unittest.mock import Mock
        import om_orca_restart as restart

        ready = Mock()
        calls = []
        service = lambda: {'ActiveState': 'active', 'InvocationID': 'b' * 32,
                           'ControlGroup': '/orca-serve.service', 'MainPID': '50'}
        self.assertIsNone(restart.run(service=service, ready=ready, on_ready=lambda: calls.append('ready')))
        ready.assert_called_once_with('b' * 32)
        self.assertEqual(calls, ['ready'])
        self.assertFalse(hasattr(restart, 'read_report'))

    def test_readiness_follows_only_the_selected_invocation(self):
        import om_orca_restart as restart

        with patch.object(restart.subprocess, 'Popen') as open_journal:
            journal = open_journal.return_value.__enter__.return_value
            journal.stdout = io.BytesIO(
                b'noise\n{"type":"orca_server_ready","schemaVersion":true}\n'
                b'{"type":"orca_server_ready","schemaVersion":1}\nremaining\n')
            journal.poll.return_value = None
            restart._ready('c' * 32)
        self.assertIn('--follow', open_journal.call_args.args[0])
        self.assertIn('_SYSTEMD_INVOCATION_ID=' + 'c' * 32, open_journal.call_args.args[0])
        self.assertEqual(journal.stdout.read(), b'remaining\n')
        journal.terminate.assert_called_once()


#: The real functions, before the harness stands in for them.
FOREGROUND_JOBS = om.foreground_jobs
ALREADY = om.already
INTERRUPTED = om.interrupted
READ_JOURNAL = u.read_journal
ROOT_BINDING = om.root_binding
SERVICE = om._service

#: The read failures a damaged host can give: never absence.
EACCES = PermissionError(13, 'Permission denied')
EIO = OSError(5, 'Input/output error')


@contextlib.contextmanager
def fail_path(target, error):
    """Raise `error` when code opens, lists or stats exactly `target`; every other path is real."""
    import io
    target, real_open, real_scandir, real_stat = os.fspath(target), io.open, os.scandir, os.stat

    def hit(path):
        return isinstance(path, (str, bytes, os.PathLike)) and os.fspath(path) == target

    def opener(file, *args, **kwargs):
        if hit(file):
            raise error
        return real_open(file, *args, **kwargs)

    def scandir(path='.'):
        if hit(path):
            raise error
        return real_scandir(path)

    def stat(path, *args, **kwargs):
        if hit(path):
            raise error
        return real_stat(path, *args, **kwargs)
    with patch('io.open', opener), patch('builtins.open', opener), patch('os.scandir', scandir), \
            patch('os.stat', stat):
        yield


def stat_line(pid, comm, pgrp, tty, tpgid, session=None):
    return f'{pid} ({comm}) S 1 {pgrp} {session or pgrp} {tty} {tpgid} 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0\n'


class FakeOrca:
    """orca-ide's JSON answers, as `read(*words)` returns them."""

    def __init__(self):
        self.terminals = []
        self.truncated = False
        self.runs = []
        self.workers = []
        self.automations = {}
        self.busy = set()              # agent terminal handles whose tui-idle wait times out
        self.waiting = set()           # agentWait set
        self.fail = {}                 # first word pair -> error code
        self.calls = []
        self.worker_pages = None       # list of ([worker], nextCursor) to page through

    def terminal(self, handle, agent='claude', title='✳ work', path='/home/j3w1/dev/theme', last=0):
        self.terminals.append({'handle': handle, 'agentIdentity': agent, 'title': title, 'worktreePath': path,
                               'lastOutputAt': last, 'connected': True})

    def automation(self, aid, enabled, updated='t0'):
        self.automations[aid] = {'id': aid, 'name': 'auto ' + aid, 'enabled': enabled, 'updatedAt': updated}

    def __call__(self, *words):
        self.calls.append(words)
        key = ' '.join(words[:2])
        if key in self.fail:
            return {'ok': False, 'code': self.fail[key], 'message': 'refused'}
        if key == 'terminal list':
            return {'ok': True, 'result': {'terminals': copy.deepcopy(self.terminals), 'truncated': self.truncated,
                                           'totalCount': len(self.terminals)}}
        if key == 'orchestration run-list':
            return {'ok': True, 'result': {'runs': [support.orca_run_row({'id': 'run_%d' % i, **r})
                                                    for i, r in enumerate(self.runs)], 'nextCursor': None}}
        if key == 'orchestration worker-list':
            if self.worker_pages is not None:
                cursor = words[words.index('--cursor') + 1] if '--cursor' in words else None
                rows, nxt = self.worker_pages[0 if cursor is None else int(cursor.split('-')[1])]
                return {'ok': True, 'result': {
                    'workers': rows, 'scope': {'source': 'all'},
                    'page': {'limit': 1, 'total': len(self.worker_pages), 'hasMore': nxt is not None, 'nextCursor': nxt}}}
            return {'ok': True, 'result': {'workers': self.workers, 'page': support.orca_worker_page(self.workers),
                                           'scope': {'source': 'all'}}}
        if key == 'terminal show':
            handle = words[words.index('--terminal') + 1]
            return {'ok': True, 'result': {'terminal': {'handle': handle,
                                                        'agentWait': {'kind': 'prompt'} if handle in self.waiting else None}}}
        if key == 'terminal wait':
            handle = words[words.index('--terminal') + 1]
            if handle in self.busy:
                return {'ok': False, 'code': 'timeout', 'message': 'timed out waiting for tui-idle'}
            return {'ok': True, 'result': {'wait': {'condition': 'tui-idle', 'satisfied': True, 'status': 'idle'}}}
        if key == 'automations list':
            return {'ok': True, 'result': {'automations': copy.deepcopy(list(self.automations.values()))}}
        if key == 'automations show':
            return {'ok': True, 'result': {'automation': copy.deepcopy(self.automations[words[2]])}}
        if key == 'automations edit':
            a = self.automations[words[2]]
            a['enabled'] = words[3] == '--enabled'
            a['updatedAt'] = 't' + str(len(self.calls))
            return {'ok': True, 'result': {'automation': copy.deepcopy(a)}}
        if key == 'status':
            return {'ok': True, 'result': {'runtime': {'appVersion': '1.4.221', 'runtimeId': 'r2'}}}
        raise AssertionError('unexpected Orca call: ' + ' '.join(words))


class FakeStore:
    def __init__(self, state='running', mode='normal'):
        self.ops = {'op-aaaaaaaaaaaa': {'id': 'op-aaaaaaaaaaaa', 'capability': 'dev.orca.maintain', 'state': state, 'epoch': 1,
                                        'args': {}, 'plan': {'facts': {}}}}
        self.mode = mode
        self.epoch = 1

    def state(self):
        return {'mode': self.mode, 'epoch': self.epoch}

    def read(self, op_id):
        return copy.deepcopy(self.ops[op_id])

    def update(self, op_id, mutate):
        op = self.ops[op_id]
        mutate(op)
        return copy.deepcopy(op)

    def list(self, states=None, *, strict=False):
        return [copy.deepcopy(o) for o in self.ops.values() if states is None or o['state'] in states]

    def open_ops(self, *, strict=False):
        return [o for o in self.list() if o['state'] in ('requested', 'planned', 'starting', 'running', 'unknown')]


def step(action, **args):
    facts = {'action': action}
    if action == 'update':
        facts['target'] = args.get('target') or 'latest'
    return {'op': 'op-aaaaaaaaaaaa', 'n': 1, 'capability': 'dev.orca.maintain', 'args': dict(args, action=action),
            'facts': facts}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Harness(unittest.TestCase):
    def setUp(self):
        self.orca = FakeOrca()
        self.store = FakeStore()
        self.clock = Clock()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}))
        self.stack.enter_context(patch.object(om, 'already', return_value=None))
        self.stack.enter_context(patch.object(om, '_service', return_value={'InvocationID': 'a' * 32, 'ActiveState': 'active'}))
        self.stack.enter_context(patch.object(om, 'interrupted', return_value=False))
        # The fake store keeps its records in memory; its listing is its keys (the real directory proof is
        # exercised against a real Store in test_admin_callers).
        listed = om._listed_ops
        self.stack.enter_context(patch.object(om, '_listed_ops', side_effect=lambda store: (
            set(store.ops) if isinstance(store.ops, dict) else listed(store))))
        # The update journal is root-only host state; here no earlier update is recorded (X2 reads it strictly).
        self.stack.enter_context(patch.object(u, 'read_journal', return_value=None))
        # These unit tests own only the maintenance state machine. The actual
        # endpoint/caller/native root fence is exercised by test_admin_callers.
        self.stack.enter_context(patch.object(om, 'root_binding'))
        # Before a stop the gate asks Pod which coordinators to seal. None is open here; test_coordinator_recovery_1166
        # seals real ones.
        self.stack.enter_context(patch('om_admin_fam_pod.Native.pod_objectives', return_value=[]))
        self.dispatched = []
        token = ex.DISPATCH.set({'dispatched': False})
        self.addCleanup(ex.DISPATCH.reset, token)
        self.stack.enter_context(patch.object(ex, 'dispatch', side_effect=self.dispatched.append))

    def run_step(self, action, on_tick=None, **args):
        def sleep(seconds):
            self.clock.sleep(seconds)
            if on_tick:
                on_tick()
        return om.maintain_step(step(action, **args), read=self.orca, store=self.store, sleep=sleep, clock=self.clock)


class RootBindingFenceTests(Harness):
    def test_recovery_cannot_disable_new_automations_after_binding_revocation(self):
        for cause in ('cancel', 'epoch', 'source'):
            with self.subTest(cause=cause):
                self.setUp()
                self.orca.automation('a', True)
                current = self.store.ops['op-aaaaaaaaaaaa']
                current.update(epoch=1, source={'reference': 'original'}, cancel=None)
                down = iter([True, True])
                interrupted = iter([True, True, False, False])
                def binding(store, instruction):
                    row = store.read(instruction['op'])
                    if row.get('cancel') or row['epoch'] != 1 or row['source'] != {'reference': 'original'}:
                        raise ex.StepError('caller_binding', 'fixture revocation during recovery', definite=True)
                def recover(gate):
                    gate()
                    if cause == 'cancel':
                        current['cancel'] = {'by': 'fixture'}
                    elif cause == 'epoch':
                        current['epoch'] = 2
                    else:
                        current['source'] = {'reference': 'revoked'}
                    return {'action': 'rolled-back', 'version': 'v1.4.219'}
                def update(target, gate):
                    gate()
                    self.fail('requested update ran after revocation')
                with patch.object(om, 'root_binding', side_effect=binding), patch.object(
                        om, 'not_running', side_effect=lambda: next(down, False)), patch.object(
                        om, 'interrupted', side_effect=lambda: next(interrupted, False)), patch.object(
                        u, 'recover_governed', side_effect=recover), patch.object(om, 'update', side_effect=update), \
                        patch.object(om, '_version', return_value='v1.4.219'), self.assertRaises(ex.StepError):
                    self.run_step('update')
                self.assertFalse([call for call in self.orca.calls if call[:2] == ('automations', 'edit')])
                self.assertTrue(self.orca.automations['a']['enabled'])

    def test_changed_binding_after_wait_cannot_stop_or_reenable_without_current_authority(self):
        self.orca.terminal('term_busy')
        self.orca.busy.add('term_busy')
        self.orca.automation('fixture', True)
        checked = []
        def binding(store, instruction):
            checked.append(self.clock())
            if self.clock() > 1000:
                raise ex.StepError('caller_binding', 'fixture source/role changed', definite=True)
        with patch.object(om, 'root_binding', side_effect=binding), patch.object(om, 'restart') as restarted:
            with self.assertRaises(ex.StepError):
                self.run_step('restart', wait_minutes=1)
        restarted.assert_not_called()
        self.assertFalse(self.orca.automations['fixture']['enabled'])
        held = self.store.read('op-aaaaaaaaaaaa')['hold']['paused']
        self.assertEqual([item['id'] for item in held], ['fixture'])
        self.assertIsNotNone(held[0]['updatedAt'])
        self.assertGreater(len(checked), 1)
        self.assertEqual(self.dispatched, ['orca:hold'])

    def test_unknown_pause_intent_cannot_reenable_an_automation(self):
        self.orca.automation('uncertain', False)
        result = om.reopen(self.orca, [{'id': 'uncertain', 'name': 'unknown edit', 'updatedAt': None}])
        self.assertFalse([call for call in self.orca.calls if call[:2] == ('automations', 'edit')])
        self.assertEqual(result['failed'], ['unknown edit'])
        self.assertEqual(len(result['still']), 1)


class InventoryTests(Harness):
    def test_final_worker_page_requires_an_explicit_cursor(self):
        page = support.orca_worker_page([])
        result = {'workers': [], 'scope': {'source': 'all'}, 'page': page}

        def read(*words):
            return {'ok': True, 'result': result}

        self.assertEqual(om._pages(read, ('orchestration', 'worker-list'), 'workers'), ([], None))
        del page['nextCursor']
        self.assertEqual(om._pages(read, ('orchestration', 'worker-list'), 'workers'),
                         (None, "Orca's worker inventory does not say whether it is complete"))

    def test_om_uncertainty_is_not_reported_as_unreadable_or_busy_orca(self):
        for down in (True, False):
            for capability, pod in [('start', {'links': {'terminal': {'attempted_at': 'then', 'state': 'uncertain'}}}),
                                    ('message', {'send': {'attempted_at': 'then', 'state': 'uncertain'}})]:
                with self.subTest(down=down, capability=capability):
                    self.store.ops['pending'] = {'id': 'pending', 'state': 'running',
                                                'capability': 'pod.objective.' + capability, 'pod': pod}
                    inv = om.inventory(self.orca, store=self.store, down=down)
                    self.assertFalse(om.safe(inv))
                    text = om.describe(inv)
                    self.assertIn('OS maintenance remains on hold', text)
                    self.assertIn('unresolved', text)
                    self.assertNotIn('could not be fully read', text)
                    self.assertNotIn('treats it as busy', text)
                    if down:
                        self.assertIn('Orca is not running', text)

    def test_worker_inventory_must_cover_all_runs_and_relevant_hosts(self):
        page = support.orca_worker_page([])
        for result, reason in (
                ({'workers': [], 'scope': {'source': 'run'}, 'page': page},
                 'Orca workers: active worker inventory does not cover all Runs in this owner observation context'),
                ({'workers': [], 'scope': {'source': 'all'}, 'page': page,
                  'hostScope': {'hostIds': ['local'], 'omittedHostIds': ['remote']}},
                 'Orca workers: Orca returned a partial workers inventory')):
            original = self.orca.__call__
            def read(*words):
                return {'ok': True, 'result': result} if words[:2] == ('orchestration', 'worker-list') else original(*words)
            inv = om.inventory(read)
            self.assertFalse(om.safe(inv))
            self.assertEqual(inv['unknown'], [reason])

    def test_historical_registration_and_intentional_wait_do_not_invent_a_running_turn(self):
        self.orca.terminal('coord', title='Coordinator │ #7')
        self.orca.runs = [{'id': 'old', 'coordinator_handle': 'coord'}]
        self.assertTrue(om.safe(om.inventory(self.orca)))
        self.orca.waiting.add('coord')
        inv = om.inventory(self.orca)
        self.assertTrue(om.safe(inv))
        self.assertEqual(inv['waiting'], ['Claude in theme (Coordinator │ #7)'])

    def test_open_observe_reconcile_and_unattempted_message_are_not_starts(self):
        for n, cap in enumerate(('observe', 'reconcile', 'message')):
            self.store.ops[str(n)] = {'id': str(n), 'capability': 'pod.objective.' + cap, 'state': 'running'}
        self.assertTrue(om.safe(om.inventory(self.orca, store=self.store)))
        self.store.ops['2']['pod'] = {'send': {'attempted_at': 'then', 'state': 'uncertain'}}
        inv = om.inventory(self.orca, store=self.store)
        self.assertFalse(om.safe(inv))
        self.assertIn('message delivery unresolved', ' '.join(inv['unknown']))
        self.assertEqual(inv['busy'], [])

    def test_unknown_startup_effects_hold_with_their_actual_reason(self):
        self.store.ops['start'] = {'id': 'start', 'capability': 'pod.objective.start', 'state': 'running',
            'args': {'objective': 'Repair observation'}, 'pod': {'links': {
                'terminal': {'attempted_at': 'then', 'state': 'uncertain'}}}}
        inv = om.inventory(self.orca, store=self.store)
        self.assertFalse(om.safe(inv))
        self.assertIn('startup effects unresolved', ' '.join(inv['unknown']))
        self.assertEqual(inv['busy'], [])

    def test_a_successor_start_carries_the_same_startup_risk_as_a_start(self):
        # PES #103 R4: pod.objective.continue creates a coordinator exactly as a start does.
        self.store.ops['next'] = {'id': 'next', 'capability': 'pod.objective.continue', 'state': 'running',
            'args': {'op': 'op-0123456789ab'}, 'pod': {'links': {'terminal': {'attempted_at': 'then', 'state': 'uncertain'}}}}
        inv = om.inventory(self.orca, store=self.store)
        self.assertFalse(om.safe(inv))
        self.assertIn('startup effects unresolved', ' '.join(inv['unknown']))

    def test_owner_wait_at_unattempted_prompt_is_not_executing_startup(self):
        self.store.ops['start'] = {'id': 'start', 'capability': 'pod.objective.start', 'state': 'running',
            'pod': {'failed_link': 'prompt', 'links': {'terminal': {'state': 'verified'},
                                                      'prompt': {'code': 'coordinator_blocked'}}}}
        inv = om.inventory(self.orca, store=self.store)
        self.assertTrue(om.safe(inv))
        self.assertTrue(inv['waiting'])

    def test_unobserved_active_worker_and_failed_turn_observation_hold_maintenance(self):
        self.orca.workers = [{'agentTerminalHandle': 'missing', 'terminalState': 'active'}]
        self.assertFalse(om.safe(om.inventory(self.orca)))
        self.orca.workers = []
        self.orca.terminal('coord')
        self.orca.fail['terminal show'] = 'runtime_timeout'
        inv = om.inventory(self.orca)
        self.assertFalse(om.safe(inv))
        self.assertIn('execution observation unavailable', ' '.join(inv['unknown']))

    def test_incomplete_native_wait_and_om_records_are_unknown(self):
        self.orca.terminal('coord')
        original = self.orca.__call__
        def read(*words):
            return {'ok': True, 'result': {}} if words[:2] == ('terminal', 'wait') else original(*words)
        self.assertFalse(om.safe(om.inventory(read)))
        with patch.object(self.store, 'open_ops', side_effect=OSError('unreadable')):
            inv = om.inventory(self.orca, store=self.store)
        self.assertFalse(om.safe(inv))
        self.assertIn('records unreadable', ' '.join(inv['unknown']))

    def test_idle_agents_old_shells_and_waiting_agents_are_safe(self):
        self.orca.terminal('t1')
        self.orca.terminal('t2', agent=None, title='zsh', last=0)
        self.orca.terminal('t3')
        self.orca.waiting.add('t3')
        inv = om.inventory(self.orca, now=10_000)
        self.assertTrue(om.safe(inv), inv)
        self.assertEqual((len(inv['idle']), len(inv['waiting']), inv['terminals']), (2, 1, 3))
        self.assertIn('1 waiting for your answer', om.describe(inv))

    def test_idle_claude_background_session_list_uses_native_turn_state(self):
        # CE consumes Orca's native idle verdict, even while Claude displays its session list.
        # This covers the CE boundary, not Orca's upstream screen parser.
        self.orca.terminal('claude-list', agent='claude', title='Background sessions', last=10_000 * 1000)
        inv = om.inventory(self.orca, now=10_000)
        self.assertTrue(om.safe(inv), inv)
        self.assertEqual(len(inv['idle']), 1)
        self.assertIn(('terminal', 'wait', '--terminal', 'claude-list', '--for', 'tui-idle',
                       '--timeout-ms', str(om.TUI_IDLE_MS)), self.orca.calls)
        self.orca.busy.add('claude-list')
        self.assertFalse(om.safe(om.inventory(self.orca, now=10_000)))

    def test_a_running_turn_a_recent_shell_and_pod_work_are_busy(self):
        self.orca.terminal('t1')
        self.orca.busy.add('t1')
        self.orca.terminal('t2', agent=None, last=9_900 * 1000)
        self.orca.terminal('coord', title='Coordinator │ #7')
        self.orca.runs = [{'id': 'run_1', 'coordinator_handle': 'coord'}]
        self.orca.busy.add('coord')
        self.orca.terminal('w1')
        self.orca.workers = [{'agentTerminalHandle': 'w1', 'terminalState': 'active'}]
        self.store.ops['op-bbbbbbbbbbbb'] = {'id': 'op-bbbbbbbbbbbb', 'capability': 'pod.objective.start',
                                             'state': 'running', 'args': {'project': 'demo-radio'}}
        inv = om.inventory(self.orca, store=self.store, now=10_000)
        self.assertFalse(om.safe(inv))
        text = ' | '.join(inv['busy'])
        self.assertIn('Claude in theme (Coordinator │ #7): a turn is running', inv['busy'])
        for part in ('a turn is running', 'Orca worker', 'Pod objective demo-radio'):
            self.assertIn(part, text)
        self.assertNotIn('printed output', text)
        self.assertEqual(len(inv['idle']), 1)

    def test_anything_unreadable_is_unknown_never_nothing(self):
        cases = {'truncated': lambda: setattr(self.orca, 'truncated', True),
                 'terminals refused': lambda: self.orca.fail.update({'terminal list': 'runtime_unavailable'}),
                 'workers refused': lambda: self.orca.fail.update({'orchestration worker-list': 'runtime_timeout'}),
                 'automations refused': lambda: self.orca.fail.update({'automations list': 'x'})}
        for name, breakage in cases.items():
            with self.subTest(name):
                self.orca = FakeOrca()
                breakage()
                inv = om.inventory(self.orca)
                self.assertFalse(inv['complete'])
                self.assertFalse(om.safe(inv))
                self.assertIn('could not be fully read', om.describe(inv))

    def test_a_repeated_cursor_is_unknown(self):
        self.orca.worker_pages = [([{'agentTerminalHandle': 'x'}], 'c-1'), ([{'agentTerminalHandle': 'y'}], 'c-1'), ([], None)]
        inv = om.inventory(self.orca)
        self.assertFalse(inv['complete'])
        self.assertIn('repeated a page cursor', ' '.join(inv['unknown']))

    def test_pages_are_followed_to_the_end(self):
        for handle in ('first', 'last'):
            self.orca.terminal(handle)
        self.orca.worker_pages = [([{'agentTerminalHandle': 'first'}], 'c-1'), ([{'agentTerminalHandle': 'last'}], None)]
        inv = om.inventory(self.orca)
        self.assertEqual(([row.startswith('the active Orca worker resource') for row in inv['busy']], inv['idle']), ([True, True], []))

    def test_too_many_agents_for_a_quick_plan_are_not_probed(self):
        for i in range(3):
            self.orca.terminal('t' + str(i))
            self.orca.busy.add('t' + str(i))
        inv = om.inventory(self.orca, probe_limit=2)
        self.assertEqual(inv['unprobed'], 3)
        self.assertFalse(any(c[:2] == ('terminal', 'wait') for c in self.orca.calls))

    def test_foreground_jobs_ignore_idle_shells_and_agent_tuis(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            cgroup = root / 'cg'
            (cgroup / 'sub').mkdir(parents=True)
            (cgroup / 'cgroup.procs').write_text('10\n11\n')
            (cgroup / 'sub' / 'cgroup.procs').write_text('12\n13\n14\n')
            proc = root / 'proc'

            def stat(pid, comm, pgrp, tty, tpgid, session=None):
                (proc / str(pid)).mkdir(parents=True)
                (proc / str(pid) / 'stat').write_text(
                    f'{pid} ({comm}) S 1 {pgrp} {session or pgrp} {tty} {tpgid} 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0\n')
            (cgroup / 'sub' / 'cgroup.procs').write_text('12\n13\n14\n15\n16\n')
            stat(10, 'zsh', 10, 34816, 10)               # an idle shell owns its terminal: not a job
            stat(11, 'zsh', 11, 34817, 12)               # a shell whose job runs in the foreground
            stat(12, 'npm run build', 12, 34817, 12, session=11)     # that job
            stat(13, 'claude', 13, 34818, 13, session=9)  # an agent's own TUI: counted, judged by Orca
            stat(14, 'orca-ide', 14, 0, -1)              # no terminal at all
            stat(15, 'bash', 15, 34819, 15, session=8)   # review: `bash script.sh` in the foreground is a job
            stat(16, 'zsh', 16, 34820, 17)               # a shell whose foreground job is not in Orca's cgroup
            self.assertEqual(FOREGROUND_JOBS(cgroup, proc), {'jobs': ['npm run build', 'bash (a script)'], 'agents': 1})
            self.assertIsNone(FOREGROUND_JOBS(root / 'missing', proc))

    def test_codex_under_node_main_thread_is_an_agent_and_other_main_threads_are_jobs(self):
        # #351: Node names its main thread 'MainThread', so an idle Codex tab (`node .../bin/codex`) read as a
        # running job and the Orca update gate could never clear. Only node running a listed agent CLI is an agent.
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            cgroup = root / 'cg'
            cgroup.mkdir()
            proc = root / 'proc'
            (root / 'bin').mkdir()
            node, python, claude = root / 'bin' / 'node', root / 'bin' / 'python3', root / 'bin' / 'claude'
            for f in (node, python, claude):
                f.write_text('')
            pids = []

            def leader(pid, exe, argv, comm='MainThread'):
                (proc / str(pid)).mkdir(parents=True)
                (proc / str(pid) / 'stat').write_text(
                    f'{pid} ({comm}) S 1 {pid} 7 {34800 + pid} {pid} 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0\n')
                if exe is not None:
                    os.symlink(exe, proc / str(pid) / 'exe')
                if argv is not None:
                    (proc / str(pid) / 'cmdline').write_bytes(b''.join(a.encode() + b'\0' for a in argv))
                pids.append(pid)

            leader(20, node, ['node', '/home/j3w1/.npm-global/bin/codex', 'resume', 'x'])   # an idle Codex tab
            leader(21, f'{node} (deleted)', ['node', '/home/j3w1/.npm-global/bin/codex'])         # after a node upgrade
            leader(22, node, ['node', 'build.js'])                    # a node script: a job
            leader(23, python, ['python3', '/usr/local/bin/codex'])  # not node: a job
            leader(24, None, ['node', '/home/j3w1/.npm-global/bin/codex'])      # exe unreadable: a job
            leader(25, node, None)                                    # cmdline unreadable: a job
            leader(26, node, ['node', '--inspect', '/home/j3w1/.npm-global/bin/codex'])  # options first: a job
            leader(27, node, ['node', str(node)])               # node running node: a job
            leader(28, node, ['node', '--require=/tmp/codex', 'build.js'])  # an option naming codex: a job
            (cgroup / 'cgroup.procs').write_text(''.join(f'{p}\n' for p in pids))
            with patch.object(om, '_installed_claude', return_value=str(claude)):
                self.assertEqual(FOREGROUND_JOBS(cgroup, proc), {'jobs': ['MainThread'] * 7, 'agents': 2})
                with patch.object(om, '_started', side_effect=[0, 6] + [0] * 40):   # the leader changed while read
                    self.assertEqual(FOREGROUND_JOBS(cgroup, proc)['agents'], 1)
                with patch.object(om, '_started', side_effect=[9] * 40):            # not the census's process
                    self.assertEqual(FOREGROUND_JOBS(cgroup, proc)['agents'], 0)

    def test_the_installed_claude_binary_and_om_coordinator_launcher_are_agents_only_when_proved(self):
        # #351 review F1/F2: CE's coordinator launcher leads its provider's foreground group, and Claude
        # launched by its versioned path has the version as its name. Both were permanent jobs.
        self.assertEqual(om._launcher_command(), __import__('om_coordinator_launch').COMMAND)
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            cgroup = root / 'cg'
            cgroup.mkdir()
            proc = root / 'proc'
            claude, old_claude, python = root / '2.1.303', root / '2.1.302', root / 'python3.14'
            node, bash, true = root / 'node', root / 'bash', root / 'true'
            for f in (claude, old_claude, python, node, bash, true):
                f.write_text('')
            command = (str(python), '-I', '/usr/local/lib/om/bin/om-coordinator-launch', 'run', '--')
            pids = []

            def row(pid, comm, exe, argv, parent=1, group=None):
                group = group or pid
                (proc / str(pid)).mkdir(parents=True)
                (proc / str(pid) / 'stat').write_text(
                    f'{pid} ({comm}) S {parent} {group} 7 {34800 + group} {group} 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0\n')
                if exe is not None:
                    os.symlink(exe, proc / str(pid) / 'exe')
                (proc / str(pid) / 'cmdline').write_bytes(b''.join(a.encode() + b'\0' for a in argv))
                pids.append(pid)

            codex = ['node', '/home/j3w1/.npm-global/bin/codex']
            row(30, '2.1.303', claude, [str(claude), '--resume', 'x'])                 # Claude by its versioned path
            row(31, '2.1.302', old_claude, [str(old_claude)])                          # an older version: not proved
            row(40, 'python3', python, [*command, 'codex', '--model', 'm'])            # the launcher, provider running
            row(41, 'MainThread', node, codex, parent=40, group=40)
            row(50, 'python3', python, [*command, 'codex'])                            # the launcher, no provider child
            row(60, 'python3', python, [*command, 'codex'])                            # its child is not an agent
            row(61, 'MainThread', node, ['node', 'build.js'], parent=60, group=60)
            row(70, 'python3', python, [*command, 'bash', 'x.sh'])                     # launching a non-agent
            row(71, 'bash', bash, ['bash', 'x.sh'], parent=70, group=70)
            row(80, 'python3', true, [*command, 'codex'])                   # not the installed interpreter
            row(81, 'MainThread', node, codex, parent=80, group=80)
            row(90, 'python3', python, [command[0], *command[2:], 'codex'])            # not CE's exact command
            row(91, 'MainThread', node, codex, parent=90, group=90)
            row(100, 'python3', python, [*command, 'codex'])                           # provider in another group
            row(101, 'MainThread', node, codex, parent=100)
            (cgroup / 'cgroup.procs').write_text(''.join(f'{p}\n' for p in pids))
            with patch.object(om, '_installed_claude', return_value=str(claude)), \
                    patch.object(om, '_launcher_command', return_value=command):
                self.assertEqual(FOREGROUND_JOBS(cgroup, proc),
                                 {'jobs': ['2.1.302', 'python3', 'python3', 'python3', 'python3', 'python3', 'python3'],
                                  'agents': 3})

    def test_a_launcher_is_an_agent_only_while_its_census_provider_still_is(self):
        # #351 review F4: the census rows must not stand in for the provider at the time of the proof.
        def stat_line(pid, comm, parent, group, state='S', start=10):
            zeros = ' '.join(['0'] * 13)
            return f'{pid} ({comm}) {state} {parent} {group} 7 34840 {group} {zeros} {start} 0 0\n'

        def run(change=None, child_comm='MainThread', child_state='S'):
            with tempfile.TemporaryDirectory() as d:
                root = pathlib.Path(d)
                cgroup, proc = root / 'cg', root / 'proc'
                cgroup.mkdir()
                python, node, sleep, claude = root / 'python3.14', root / 'node', root / 'sleep', root / 'claude'
                for f in (python, node, sleep, claude):
                    f.write_text('')
                command = (str(python), '-I', '/usr/local/lib/om/bin/om-coordinator-launch', 'run', '--')
                for pid, comm, parent, exe, argv in ((40, 'python3', 1, python, [*command, 'codex']),
                                                    (41, child_comm, 40, node, ['node', '/x/bin/codex'])):
                    (proc / str(pid)).mkdir(parents=True)
                    (proc / str(pid) / 'stat').write_text(stat_line(pid, comm, parent, 40, child_state if pid == 41 else 'S'))
                    os.symlink(exe, proc / str(pid) / 'exe')
                    (proc / str(pid) / 'cmdline').write_bytes(b''.join(a.encode() + b'\0' for a in argv))
                (cgroup / 'cgroup.procs').write_text('40\n41\n')
                real, done = om._fresh, []

                def fresh(pid, where):                 # the first read after the census applies the change
                    if change and not done:
                        done.append(change(proc, sleep))
                    return real(pid, where)
                with patch.object(om, '_fresh', side_effect=fresh), \
                        patch.object(om, '_installed_claude', return_value=str(claude)), \
                        patch.object(om, '_launcher_command', return_value=command):
                    return FOREGROUND_JOBS(cgroup, proc)

        def removed(proc, sleep):
            for name in ('stat', 'exe', 'cmdline'):
                (proc / '41' / name).unlink()

        def execs_sleep(proc, sleep):
            (proc / '41' / 'stat').write_text(stat_line(41, 'sleep', 40, 40))
            (proc / '41' / 'exe').unlink()
            os.symlink(sleep, proc / '41' / 'exe')
            (proc / '41' / 'cmdline').write_bytes(b'sleep\x00100\x00')

        def leaves_group(proc, sleep):
            (proc / '41' / 'stat').write_text(stat_line(41, 'MainThread', 40, 41))

        def unreadable(proc, sleep):
            (proc / '41' / 'stat').unlink()
            (proc / '41' / 'stat').mkdir()

        def reused_leader(proc, sleep):
            (proc / '40' / 'stat').write_text(stat_line(40, 'python3', 1, 40, start=99))
            (proc / '41' / 'stat').write_text(stat_line(41, 'MainThread', 999, 999))

        def reused_child(proc, sleep):
            (proc / '41' / 'stat').write_text(stat_line(41, 'MainThread', 40, 40, start=99))

        self.assertEqual(run(), {'jobs': [], 'agents': 1})                       # stable: Orca judges the provider
        self.assertEqual(run(child_comm='codex'), {'jobs': [], 'agents': 1})
        self.assertEqual(run(child_comm='codex', child_state='Z'), {'jobs': ['python3'], 'agents': 0})
        for change in (removed, execs_sleep, leaves_group, unreadable, reused_leader, reused_child):
            with self.subTest(change.__name__):
                self.assertEqual(run(change), {'jobs': ['python3'], 'agents': 0})

    def test_agent_like_programs_beyond_the_agent_terminals_are_busy(self):
        # Review: `node build.js` in a plain shell looked like an agent TUI and read as idle.
        self.orca.terminal('t1')
        self.orca.terminal('t2', agent=None)
        with patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 2}):
            inv = om.inventory(self.orca, root_view=True, now=10_000)
        self.assertIn('1 plain terminal(s) running a program such as node', inv['busy'])
        with patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 1}):
            self.assertTrue(om.safe(om.inventory(self.orca, root_view=True, now=10_000)))

    def test_provider_identity_must_survive_the_closing_read(self):
        seen = om._Row('codex', 'S', 40, 40, 7, 34840, 40, 10)
        proc = pathlib.Path('/fixture/proc')
        for after, accepted in ((seen, True), (seen._replace(start=11), False),
                                (seen._replace(comm='claude'), False)):
            with self.subTest(after=after), patch.object(om, '_fresh', side_effect=[seen, after]) as read:
                self.assertIs(om._provider(41, seen, 40, proc), accepted)
                self.assertEqual(read.call_count, 2)

    def test_agent_leader_rejects_a_changed_start_at_the_opening_census_check(self):
        row = om._Row(om.NODE_MAIN_THREAD, 'S', 1, 40, 7, 34840, 40, 10)
        proc = pathlib.Path('/fixture/proc')
        with patch.object(om, '_node_agent', return_value=True) as agent, patch.object(
                om, '_started', side_effect=lambda *_: row.start if agent.called else 11) as started:
            self.assertFalse(om._agent_leader(40, row, {40: row}, proc))
            started.assert_called_once_with(40, proc)
            agent.assert_not_called()

    def test_foreground_jobs_and_inventory_attribute_sudo_use_pty_seat_and_keep_jobs_busy(self):
        # #1130: an adopted seat runs pane zsh -> outer sudo -> inner sudo (use_pty) -> claude.
        # Outer sudo relays the inner pty session so idle adopted seats are judged by their agent,
        # while non-agent commands, root shells, pipelines, missing children and spoofed sudo stay busy.
        def run_fg(entries, *, euid_default=0):
            with tempfile.TemporaryDirectory() as d:
                root = pathlib.Path(d)
                cgroup, proc, bins = root / 'cg', root / 'proc', root / 'bin'
                cgroup.mkdir()
                bins.mkdir()
                sudo_bin = bins / 'sudo'
                sudo_bin.write_text('')
                zeros = ' '.join(['0'] * 13)
                pids = []
                for entry in entries:
                    pid = entry['pid']
                    pids.append(pid)
                    pdir = proc / str(pid)
                    pdir.mkdir(parents=True)
                    comm = entry['comm']
                    (pdir / 'stat').write_text(
                        f"{pid} ({comm}) {entry.get('state', 'S')} {entry['parent']} {entry['pgrp']} "
                        f"{entry['session']} {entry['tty']} {entry['tpgid']} {zeros} {entry.get('start', 100)} 0 0\n"
                    )
                    euid = entry.get('euid', euid_default if comm == 'sudo' else 1000)
                    (pdir / 'status').write_text(f'Name:\t{comm}\nUid:\t1000\t{euid}\t{euid}\t{euid}\n')
                    if 'argv' in entry:
                        (pdir / 'cmdline').write_bytes(b''.join(a.encode() + b'\0' for a in entry['argv']))
                    if entry.get('exe') == 'sudo':
                        os.symlink(sudo_bin, pdir / 'exe')
                (cgroup / 'cgroup.procs').write_text(''.join(f'{p}\n' for p in pids))
                with patch.object(om, '_sudo_binary', return_value=str(sudo_bin)), \
                        patch.object(om, '_claude_binary', return_value=False):
                    return FOREGROUND_JOBS(cgroup, proc)

        sudo_argv = ['sudo', 'omctl', 'tasks', 'roles', 'lead', 'os', 'adopt-this-tab']
        base = [
            dict(pid=100, comm='zsh', parent=1, pgrp=100, session=100, tty=34823, tpgid=101, start=10),
            dict(pid=101, comm='sudo', parent=100, pgrp=101, session=100, tty=34823, tpgid=101, start=20, argv=sudo_argv, exe='sudo'),
            dict(pid=102, comm='sudo', parent=101, pgrp=102, session=102, tty=34825, tpgid=103, start=21, argv=sudo_argv, exe='sudo'),
        ]

        # 1. Adopted seat running claude: outer sudo relays to claude, no spurious 'sudo' job.
        adopted_fg = run_fg([*base, dict(pid=103, comm='claude', parent=102, pgrp=103, session=102, tty=34825, tpgid=103, start=22)])
        self.assertEqual(adopted_fg, {'jobs': [], 'agents': 1})

        # Inventory treats the adopted agent seat as idle when Orca tui-idle succeeds, busy when a turn runs,
        # and busy if Orca lists the pane as a plain shell (agent=None).
        self.orca.terminal('t_lead', agent='claude')
        with patch.object(om, 'foreground_jobs', return_value=adopted_fg):
            self.assertTrue(om.safe(om.inventory(self.orca, root_view=True, now=10_000)))
            self.orca.busy.add('t_lead')
            self.assertFalse(om.safe(om.inventory(self.orca, root_view=True, now=10_000)))
            self.orca.busy.clear()
        self.orca.terminals.clear()
        self.orca.terminal('t_plain', agent=None)
        with patch.object(om, 'foreground_jobs', return_value=adopted_fg):
            inv_plain = om.inventory(self.orca, root_view=True, now=10_000)
            self.assertIn('1 plain terminal(s) running a program such as node', inv_plain['busy'])

        # 2. sudo running a non-agent job (sleep) stays busy.
        self.assertEqual(
            run_fg([*base, dict(pid=103, comm='sleep', parent=102, pgrp=103, session=102, tty=34825, tpgid=103, start=22)]),
            {'jobs': ['sleep'], 'agents': 0},
        )
        # 3. sudo -i / sudo bash (interactive root shell under use_pty) stays busy.
        self.assertEqual(
            run_fg([*base, dict(pid=103, comm='bash', parent=102, pgrp=103, session=102, tty=34825, tpgid=103, start=22)]),
            {'jobs': ['bash (a script)'], 'agents': 0},
        )
        # 4. Inner sudo itself in foreground (no child running yet) stays busy.
        inner_fg = [
            dict(pid=100, comm='zsh', parent=1, pgrp=100, session=100, tty=34823, tpgid=101, start=10),
            dict(pid=101, comm='sudo', parent=100, pgrp=101, session=100, tty=34823, tpgid=101, start=20, argv=sudo_argv, exe='sudo'),
            dict(pid=102, comm='sudo', parent=101, pgrp=102, session=102, tty=34825, tpgid=102, start=21, argv=sudo_argv, exe='sudo'),
        ]
        self.assertEqual(run_fg(inner_fg), {'jobs': ['sudo'], 'agents': 0})
        # 5. Child foreground process missing from cgroup (tpgid=999) fails closed: outer sudo stays busy.
        missing_child = [
            dict(pid=100, comm='zsh', parent=1, pgrp=100, session=100, tty=34823, tpgid=101, start=10),
            dict(pid=101, comm='sudo', parent=100, pgrp=101, session=100, tty=34823, tpgid=101, start=20, argv=sudo_argv, exe='sudo'),
            dict(pid=102, comm='sudo', parent=101, pgrp=102, session=102, tty=34825, tpgid=999, start=21, argv=sudo_argv, exe='sudo'),
        ]
        self.assertEqual(run_fg(missing_child), {'jobs': ['sudo'], 'agents': 0})
        # 6. Pipeline sharing outer sudo's pgrp (sudo claude | cat) keeps outer sudo busy.
        self.assertEqual(
            run_fg([*base,
                    dict(pid=103, comm='claude', parent=102, pgrp=103, session=102, tty=34825, tpgid=103, start=22),
                    dict(pid=104, comm='cat', parent=100, pgrp=101, session=100, tty=34823, tpgid=101, start=20)]),
            {'jobs': ['sudo'], 'agents': 1},
        )
        # 7. Spoofed non-root sudo (euid=1000) is not excused as a relay.
        self.assertEqual(
            run_fg([*base, dict(pid=103, comm='claude', parent=102, pgrp=103, session=102, tty=34825, tpgid=103, start=22)],
                   euid_default=1000),
            {'jobs': ['sudo'], 'agents': 1},
        )
        # 8. Two adopted lead seats both attribute without spurious 'sudo' jobs.
        second = [
            dict(pid=200, comm='zsh', parent=1, pgrp=200, session=200, tty=34826, tpgid=201, start=30),
            dict(pid=201, comm='sudo', parent=200, pgrp=201, session=200, tty=34826, tpgid=201, start=40, argv=sudo_argv, exe='sudo'),
            dict(pid=202, comm='sudo', parent=201, pgrp=202, session=202, tty=34827, tpgid=203, start=41, argv=sudo_argv, exe='sudo'),
            dict(pid=203, comm='claude', parent=202, pgrp=203, session=202, tty=34827, tpgid=203, start=42),
        ]
        self.assertEqual(
            run_fg([*base, dict(pid=103, comm='claude', parent=102, pgrp=103, session=102, tty=34825, tpgid=103, start=22), *second]),
            {'jobs': [], 'agents': 2},
        )

    def test_foreground_jobs_retains_outer_sudo_when_inner_tpgid_or_leader_shifts(self):
        # #1136: foreground_jobs() must resolve the inner use_pty foreground leader from the
        # revalidated monitor's tpgid and recheck that leader's live stat against rows.
        sudo_argv = ['sudo', 'omctl', 'tasks', 'roles', 'lead', 'os', 'adopt-this-tab']
        zeros = ' '.join(['0'] * 13)

        def write_proc(proc, sudo_bin, entry):
            pid = entry['pid']
            pdir = proc / str(pid)
            pdir.mkdir(parents=True, exist_ok=True)
            comm = entry['comm']
            (pdir / 'stat').write_text(
                f"{pid} ({comm}) {entry.get('state', 'S')} {entry['parent']} {entry['pgrp']} "
                f"{entry['session']} {entry['tty']} {entry['tpgid']} {zeros} {entry.get('start', 100)} 0 0\n"
            )
            euid = entry.get('euid', 0 if comm == 'sudo' else 1000)
            (pdir / 'status').write_text(f'Name:\t{comm}\nUid:\t1000\t{euid}\t{euid}\t{euid}\n')
            if 'argv' in entry:
                (pdir / 'cmdline').write_bytes(b''.join(a.encode() + b'\0' for a in entry['argv']))
            if entry.get('exe') == 'sudo' and not (pdir / 'exe').is_symlink():
                os.symlink(sudo_bin, pdir / 'exe')

        def run_case(entries, *, mutate_on_fresh=None):
            with tempfile.TemporaryDirectory() as d:
                root = pathlib.Path(d)
                cgroup, proc, bins = root / 'cg', root / 'proc', root / 'bin'
                cgroup.mkdir()
                bins.mkdir()
                sudo_bin = bins / 'sudo'
                sudo_bin.write_text('')
                for entry in entries:
                    write_proc(proc, sudo_bin, entry)
                (cgroup / 'cgroup.procs').write_text(''.join(f"{e['pid']}\n" for e in entries))
                real_fresh = om._fresh
                calls = []

                def tracked_fresh(pid, p):
                    calls.append(pid)
                    if mutate_on_fresh is not None:
                        mutate_on_fresh(proc, sudo_bin, pid, list(calls))
                    return real_fresh(pid, p)

                with patch.object(om, '_sudo_binary', return_value=str(sudo_bin)), \
                        patch.object(om, '_claude_binary', return_value=False), \
                        patch.object(om, '_fresh', side_effect=tracked_fresh):
                    return FOREGROUND_JOBS(cgroup, proc)

        base = [
            dict(pid=100, comm='zsh', parent=1, pgrp=100, session=100, tty=34823, tpgid=101, start=10),
            dict(pid=101, comm='sudo', parent=100, pgrp=101, session=100, tty=34823, tpgid=101, start=20, argv=sudo_argv, exe='sudo'),
            dict(pid=102, comm='sudo', parent=101, pgrp=102, session=102, tty=34825, tpgid=103, start=21, argv=sudo_argv, exe='sudo'),
            dict(pid=103, comm='claude', parent=102, pgrp=103, session=102, tty=34825, tpgid=103, start=22),
        ]

        # 1. Control: consistent snapshot and live rechecks excuse outer sudo.
        self.assertEqual(run_case(base), {'jobs': [], 'agents': 1})

        # 2. Inner monitor names tpgid=104 in rows while stale row 103 still claims tpgid=103.
        mismatched = [
            base[0],
            base[1],
            dict(base[2], tpgid=104),
            base[3],
        ]
        self.assertEqual(run_case(mismatched), {'jobs': ['sudo'], 'agents': 1})

        # 3. Monitor tpgid shifts to 104 after _sudo_pty_links validates 102 and 101.
        # _sudo_process calls _fresh twice for 102 and twice for 101; the 3rd _fresh(102) is
        # foreground_jobs()'s monitor revalidation.
        def shift_monitor_tpgid(proc, sudo_bin, pid, calls):
            if pid == 102 and calls.count(102) == 3:
                write_proc(proc, sudo_bin, dict(base[2], tpgid=104))

        self.assertEqual(run_case(base, mutate_on_fresh=shift_monitor_tpgid), {'jobs': ['sudo'], 'agents': 1})

        # 4. Inner foreground leader 103 changes live stat (comm via same-PID exec, tpgid, pgrp,
        # session, tty, start) or exits before leader recheck.
        for label, mutation in (
            ('exec_comm', dict(base[3], comm='sleep')),
            ('tpgid', dict(base[3], tpgid=104)),
            ('pgrp', dict(base[3], pgrp=104)),
            ('session', dict(base[3], session=103)),
            ('tty', dict(base[3], tty=34899)),
            ('start', dict(base[3], start=99)),
            ('zombie', dict(base[3], state='Z')),
            ('gone', None),
        ):
            def mutate_leader(proc, sudo_bin, pid, _calls, mut=mutation):
                if pid == 103:
                    if mut is None:
                        (proc / '103' / 'stat').unlink()
                    else:
                        write_proc(proc, sudo_bin, mut)

            with self.subTest(leader_change=label):
                self.assertEqual(run_case(base, mutate_on_fresh=mutate_leader), {'jobs': ['sudo'], 'agents': 1})

    def test_sudo_process_eacces_fallback_requires_root_and_rejects_eperm(self):
        # #1136: under confined CAP_DAC_READ_SEARCH (no CAP_SYS_PTRACE), EACCES on /proc/PID/exe
        # uses inferred root-sudo identity (euid==0); non-root and EPERM fail closed.
        zeros = ' '.join(['0'] * 13)
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            proc, bins = root / 'proc', root / 'bin'
            bins.mkdir()
            sudo_bin = bins / 'sudo'
            sudo_bin.write_text('')
            pdir = proc / '102'
            pdir.mkdir(parents=True)
            stat_line = f'102 (sudo) S 101 102 102 34825 103 {zeros} 21 0 0\n'
            (pdir / 'stat').write_text(stat_line)
            (pdir / 'cmdline').write_bytes(b'sudo\0omctl\0')
            row = om._parse(stat_line)
            real_stat = pathlib.Path.stat

            def check(euid, err):
                (pdir / 'status').write_text(f'Name:\tsudo\nUid:\t1000\t{euid}\t{euid}\t{euid}\n')

                def gated_stat(path_obj, *args, **kwargs):
                    if path_obj == pdir / 'exe':
                        raise err
                    return real_stat(path_obj, *args, **kwargs)

                with patch.object(om, '_sudo_binary', return_value=str(sudo_bin)), \
                        patch.object(pathlib.Path, 'stat', gated_stat):
                    return om._sudo_process(102, row, proc)

            self.assertTrue(check(0, PermissionError(errno.EACCES, 'Permission denied', str(pdir / 'exe'))))
            self.assertFalse(check(1000, PermissionError(errno.EACCES, 'Permission denied', str(pdir / 'exe'))))
            self.assertFalse(check(0, PermissionError(errno.EPERM, 'Operation not permitted', str(pdir / 'exe'))))


class HoldTests(Harness):
    def test_only_enabled_automations_are_paused_and_only_unchanged_ones_return(self):
        for aid, enabled in (('a', True), ('b', True), ('c', False)):
            self.orca.automation(aid, enabled)
        paused = om.pause(self.orca, om.inventory(self.orca)['automations'])
        self.assertEqual([a['id'] for a in paused], ['a', 'b'])
        self.assertFalse(self.orca.automations['c']['enabled'], 'an automation the owner had off stays off')
        self.orca.automations['b']['updatedAt'] = 'owner-edit'        # the owner touched it meanwhile
        result = om.reopen(self.orca, paused)
        self.assertEqual((result['enabled'], result['left']), (['auto a'], ['auto b']))
        self.assertTrue(self.orca.automations['a']['enabled'])
        self.assertFalse(self.orca.automations['b']['enabled'])

    def test_a_refused_pause_undoes_what_it_paused(self):
        self.orca.automation('a', True)
        self.orca.automation('b', True)
        real = self.orca.__call__

        def refuse_b(*words):
            if words[:3] == ('automations', 'edit', 'b'):
                return {'ok': False, 'code': 'x', 'message': 'no'}
            return real(*words)
        with self.assertRaisesRegex(RuntimeError, 'auto b'):
            om.pause(refuse_b, om.inventory(self.orca)['automations'])
        self.assertTrue(self.orca.automations['a']['enabled'])


class DrainTests(Harness):
    def test_a_drain_waits_for_the_busy_turn_then_holds(self):
        self.orca.terminal('t1')
        self.orca.busy.add('t1')
        self.orca.automation('a', True)
        out = self.run_step('drain', on_tick=lambda: self.orca.busy.discard('t1'), hold_minutes=30)
        self.assertIn('Nothing in Orca is busy now', out['verdict'])
        self.assertIn('stay paused (auto a) until you resume.', out['verdict'])
        self.assertIn('30-minute hold time does not authorize an automatic release', out['verdict'])
        op = self.store.ops['op-aaaaaaaaaaaa']
        self.assertEqual(op['hold']['until'], self.clock.now + 1800)
        self.assertEqual([a['id'] for a in op['hold']['paused']], ['a'])
        self.assertFalse(self.orca.automations['a']['enabled'], 'new work stays held')
        self.assertEqual(op['progress']['phase'], 'held')
        self.assertEqual(self.dispatched, ['orca:hold'])

    def test_a_deadline_blocks_restarts_nothing_and_gives_the_hold_back(self):
        self.orca.terminal('t1')
        self.orca.busy.add('t1')
        self.orca.automation('a', True)
        with patch.object(om, 'restart') as restart, self.assertRaises(ex.StepError) as e:
            self.run_step('restart', wait_minutes=1)
        self.assertEqual(e.exception.code, 'blocked')
        self.assertTrue(e.exception.definite)
        self.assertIn('a turn is running', str(e.exception))
        restart.assert_not_called()
        self.assertTrue(self.orca.automations['a']['enabled'])

    def test_a_slow_update_census_leaves_only_the_remaining_time_for_the_next_sleep(self):
        self.orca.terminal('busy')
        self.orca.busy.add('busy')
        sleeps = []

        def read(*words):
            if words[:2] == ('terminal', 'wait'):
                self.clock.sleep(55)
            return self.orca(*words)

        def sleep(seconds):
            sleeps.append(seconds)
            self.clock.sleep(seconds)

        with patch.object(om, 'update') as update, self.assertRaises(ex.StepError) as failure:
            om.maintain_step(step('update', wait_minutes=1), read=read, store=self.store,
                             sleep=sleep, clock=self.clock)
        self.assertEqual(sleeps, [5])
        self.assertEqual(failure.exception.code, 'blocked')
        self.assertEqual(sum(call[:2] == ('terminal', 'wait') for call in self.orca.calls), 1)
        update.assert_not_called()

    def test_native_probe_timeout_is_capped_to_the_remaining_budget(self):
        budget = om.WaitBudget(60, self.clock, lambda **_fields: None)
        self.clock.sleep(58.5)
        with (budget.scope(), patch('om_core.as_owner', side_effect=lambda argv: argv),
              patch.object(om.subprocess, 'run') as run):
            run.return_value.returncode = 0
            run.return_value.stdout = b'{"ok": true, "result": {}}'
            self.assertTrue(om.owner_reader()('terminal', 'show', '--terminal', 'term_fixture')['ok'])
        self.assertEqual(run.call_args.kwargs['timeout'], 1.5)

    def test_a_cancel_or_a_stop_while_waiting_ends_definitely_and_reopens(self):
        for how in ('cancel', 'stop'):
            with self.subTest(how):
                self.setUp()
                self.orca.terminal('t1')
                self.orca.busy.add('t1')
                self.orca.automation('a', True)

                def tick():
                    if how == 'cancel':
                        self.store.ops['op-aaaaaaaaaaaa']['state'] = 'cancel-requested'
                    else:
                        self.store.mode = 'stopped'
                with patch.object(om, 'update') as update, self.assertRaises(ex.StepError) as e:
                    self.run_step('update', on_tick=tick)
                self.assertEqual(e.exception.code, 'cancelled' if how == 'cancel' else 'stopped')
                self.assertTrue(e.exception.definite)
                self.assertNotIn('Nothing was restarted', str(e.exception))
                update.assert_not_called()
                self.assertTrue(self.orca.automations['a']['enabled'])

    def test_resume_gives_back_a_held_drain_and_nothing_else(self):
        self.orca.automation('a', True)
        self.run_step('drain')
        self.store.ops['op-aaaaaaaaaaaa']['state'] = 'succeeded'
        self.store.ops['op-cccccccccccc'] = {'id': 'op-cccccccccccc', 'capability': 'dev.orca.maintain',
                                             'state': 'running', 'args': {}}
        out = om.maintain_step(dict(step('resume'), op='op-cccccccccccc'), read=self.orca, store=self.store)
        self.assertIn('auto a re-enabled', out['verdict'])
        self.assertTrue(self.orca.automations['a']['enabled'])
        self.assertEqual(self.store.ops['op-aaaaaaaaaaaa']['hold']['released']['by'], 'resume')
        again = om.maintain_step(dict(step('resume'), op='op-cccccccccccc'), read=self.orca, store=self.store)
        self.assertEqual(again['verdict'], 'Nothing was held by OS; new Orca work is already open.')
        self.assertEqual(self.store.ops['op-cccccccccccc']['progress']['phase'], 'resumed')

    def test_a_drain_with_nothing_enabled_says_so_and_resume_is_a_plain_no_op(self):
        # Review (UX blocker): the live machine has no enabled automation; the old verdict claimed a hold.
        self.orca.automation('a', False)
        out = self.run_step('drain')
        self.assertIn('No scheduled automation was enabled, so nothing needed pausing.', out['verdict'])
        self.assertNotIn('until you resume', out['verdict'])

    def test_a_second_drain_adopts_the_first_and_its_longer_hold_governs(self):
        self.orca.automation('a', True)
        self.run_step('drain', hold_minutes=5)
        self.store.ops['op-aaaaaaaaaaaa']['state'] = 'succeeded'
        self.store.ops['op-cccccccccccc'] = {'id': 'op-cccccccccccc', 'capability': 'dev.orca.maintain',
                                             'state': 'running', 'args': {}}
        om.maintain_step(dict(step('drain', hold_minutes=240), op='op-cccccccccccc'), read=self.orca,
                         store=self.store, sleep=self.clock.sleep, clock=self.clock)
        first, second = self.store.ops['op-aaaaaaaaaaaa']['hold'], self.store.ops['op-cccccccccccc']['hold']
        self.assertEqual(first['released']['by'], 'adopted')
        self.assertEqual([a['id'] for a in second['paused']], ['a'])
        self.assertEqual(second['until'], self.clock.now + 240 * 60)
        self.assertEqual(om.sweep(self.store, self.orca, now=self.clock.now + 600), [], 'the first 5 minutes end nothing')
        self.assertFalse(self.orca.automations['a']['enabled'])

    def test_the_hold_is_recorded_before_anything_is_paused(self):
        self.orca.automation('a', True)
        real = self.store.update
        def refuse(op_id, mutate):
            raise om_admin.st.StoreError('disk full')
        with patch.object(self.store, 'update', side_effect=refuse), self.assertRaises(ex.StepError) as e:
            self.run_step('drain')
        self.assertEqual((e.exception.code, e.exception.definite), ('hold', True))
        self.assertTrue(self.orca.automations['a']['enabled'], 'nothing paused without a record')
        del real

    def test_an_automation_that_cannot_be_reenabled_stays_held_and_is_retried(self):
        self.orca.automation('a', True)
        self.run_step('drain')
        self.store.ops['op-aaaaaaaaaaaa']['state'] = 'succeeded'
        real = self.orca.__call__
        refuse = lambda *words: ({'ok': False, 'code': 'orca_unavailable', 'message': 'down'}
                                 if words[:2] == ('automations', 'show') else real(*words))
        released = om.release_holds(self.store, refuse)
        self.assertEqual(released[0]['failed'], ['auto a'])
        hold = self.store.ops['op-aaaaaaaaaaaa']['hold']
        self.assertNotIn('released', hold)
        self.assertEqual([a['id'] for a in hold['paused']], ['a'])
        om.release_holds(self.store, self.orca)
        self.assertTrue(self.orca.automations['a']['enabled'])
        self.assertTrue(self.store.ops['op-aaaaaaaaaaaa']['hold']['released'])


class RestartAndUpdateTests(Harness):
    def setUp(self):
        super().setUp()
        # The gate's Orca window capture has its own tests (test_orca_window); here it records nothing.
        self.stack.enter_context(patch.object(om_orca_window, 'step', return_value=None))
        self.stack.enter_context(patch.object(om, 'verify', return_value={'server': 'PASS', 'policy': 'CURRENT',
                                                                          'terminals_after': 2, 'invocation_changed': True}))

    def governed_transaction(self, root, *, already_down=False, after_stopping=None, drain_card=None,
                             service_probe=None, read=None):
        import om_orca_resume

        instruction = step('update', wait_minutes=1)
        if drain_card is not None:
            instruction['args']['drain'] = True
            instruction['facts'].update(drain=True, drain_digest=drain_card['binding']['digest'])
        op_id = instruction['op']
        plan = {'facts': instruction['facts']}
        instruction['plan_digest'] = om_admin.st.digest(plan)
        store = om_admin.st.Store(root / 'admin', root / 'anchor')
        store.init()
        store.create(dict(id=op_id, capability='dev.orca.maintain', state='running', epoch=1,
                          args=instruction['args'], plan=plan, plan_digest=instruction['plan_digest'],
                          **({'drain_card': drain_card} if drain_card is not None else {})))
        current = {'version': 'v1.4.220', 'runtime': {'invocation_id': 'a' * 32}}
        report = {'action': 'update', 'latest': {'version': 'v1.4.221'}, 'current': current}
        service = {'ActiveState': 'inactive', 'MainPID': '0', 'InvocationID': '', 'ControlGroup': ''} if already_down else {
            'ActiveState': 'active', 'MainPID': '42', 'InvocationID': 'a' * 32,
            'ControlGroup': '/orca-serve.service' if drain_card else ''}
        previous = {'schema_version': 1, 'id': 'b' * 32, 'previous': 'v1.4.219',
                    'selected': {'version': current['version'], 'size': 1, 'sha256': 'c' * 64}}
        staged = root / 'staged'
        staged.mkdir()
        def journal_ownership(real_stat):
            def inspect(path, **kwargs):
                info = real_stat(path, **kwargs)
                if path == u.STATE or path.parent == u.STATE:
                    fields = list(info)
                    fields[4] = 0  # Temporary files stand in for the root-owned journal.
                    return os.stat_result(fields)
                return info
            return inspect

        stopping_progress = []
        save = u.save

        def observe_save(journal, phase):
            save(journal, phase)
            if phase == 'stopping':
                self.assertEqual(u.read_journal()['phase'], 'stopping')
                stopping_progress.append(store.read(op_id)['progress'])
                if after_stopping is not None:
                    after_stopping(store, op_id)

        with (
            contextlib.ExitStack() as transaction,
            patch.multiple(pathlib.Path, stat=journal_ownership(pathlib.Path.stat),
                           lstat=journal_ownership(pathlib.Path.lstat)),
            patch.multiple(u, STATE=root / 'journal', PUBLIC_STATE=root / 'update-status.json',
                           LOCK=root / 'update.lock', read_journal=READ_JOURNAL),
            patch.object(u, 'process_stamp', return_value=1),
            patch.object(om_orca_window, 'ROOT', root / 'windows'),
            patch.object(om_orca_resume, 'root_folder', return_value=root / 'resume'),
            patch.object(om_orca_window, 'executor_identity', return_value={'uid': 0, 'op': op_id}),
            patch.object(om, 'interrupted', new=INTERRUPTED),
            patch.object(om, '_service', return_value=service, side_effect=service_probe),
            patch.object(om, '_version', return_value=current['version']),
            patch.object(u, 'service', return_value=service),
            patch.object(u, 'plan', return_value=report),
            patch.object(u, 'select', return_value=report['latest']),
            patch.object(u, 'policy_snapshot', return_value={}),
            patch.object(u, 'prepare', return_value=staged),
            patch.object(u, 'installed', return_value=current),
            patch.object(u, 'launchers', return_value={}),
            patch.object(u, 'save', side_effect=observe_save),
            patch.object(u, 'capture', return_value=(0, '')) as native,
        ):
            for name in ('governed_admin', 'health', 'profile_paths', 'assert_policy', '_prepare_policy',
                         'backup_profiles', 'promote'):
                transaction.enter_context(patch.object(u, name))
            transaction.enter_context(patch.object(u, 'start_and_validate', side_effect=ValueError('forward start failed')))
            transaction.enter_context(patch.object(u, 'restore_profiles', side_effect=ValueError('profile restore failed')))
            u.save(previous, 'accepted')
            with self.assertRaises(ex.StepError) as failure:
                om.maintain_step(instruction, read=read or self.orca, store=store, sleep=self.clock.sleep, clock=self.clock)
            op = store.read(op_id)
            self.assertIn('progress', op, f'Transaction failed before recording progress: {failure.exception}')
            return (failure.exception, stopping_progress, op['progress'], u.read_journal(),
                    om.readback(op), native.call_args_list)

    def test_cancellation_after_the_stopping_journal_leaves_the_update_unknown(self):
        def cancel(store, op_id):
            store.update(op_id, lambda op: op.update(state='cancel-requested', cancel={'by': 'fixture'}))

        with tempfile.TemporaryDirectory() as temp:
            failure, at_stop, final, journal, readback, calls = self.governed_transaction(
                pathlib.Path(temp), after_stopping=cancel)
        self.assertEqual((failure.code, failure.definite), ('update_failed', False))
        self.assertNotIn('Nothing was restarted', str(failure))
        self.assertEqual([row['phase'] for row in at_stop], ['restarting'])
        for progress in (at_stop[0], final):
            self.assertEqual((progress['phase'], progress['before'], progress['journal_before']),
                             ('restarting', 'a' * 32, 'b' * 32))
        self.assertEqual(journal['phase'], 'stopping')
        self.assertIsNone(readback)
        self.assertEqual(calls, [])

    def test_already_down_failed_rollback_leaves_the_update_unknown(self):
        with tempfile.TemporaryDirectory() as temp:
            failure, at_stop, final, journal, readback, calls = self.governed_transaction(
                pathlib.Path(temp), already_down=True)
        self.assertEqual((failure.code, failure.definite), ('update_failed', False))
        self.assertIn('Update and rollback failed', str(failure))
        self.assertNotIn('Nothing was restarted', str(failure))
        self.assertEqual([row['phase'] for row in at_stop], ['restarting'])
        for progress in (at_stop[0], final):
            self.assertEqual((progress['phase'], progress.get('before'), progress['journal_before']),
                             ('restarting', '', 'b' * 32))
        self.assertEqual(journal['phase'], 'rollback-failed')
        self.assertIn('profile restore failed', journal['rollback_error'])
        self.assertIsNone(readback)
        self.assertEqual([call.args[0] for call in calls], [['systemctl', 'stop', 'orca-serve.service']] * 3)

    def test_expiry_after_the_stopping_journal_keeps_restart_progress_and_restores_the_receipt(self):
        with (tempfile.TemporaryDirectory() as temp,
              patch.object(om_orca_window, 'step', side_effect=lambda *_args: self.clock.sleep(60))):
            failure, at_stop, final, journal, _, calls = self.governed_transaction(pathlib.Path(temp))
        self.assertEqual((failure.code, failure.definite), ('blocked', True))
        self.assertIn('Nothing was restarted', str(failure))
        self.assertEqual([row['phase'] for row in at_stop], ['restarting'])
        self.assertEqual(final['phase'], 'restarting')
        self.assertEqual(final['journal_before'], 'b' * 32)
        self.assertEqual((journal['phase'], journal['id']), ('accepted', 'b' * 32))
        self.assertEqual(calls, [])

    def test_drained_census_timeout_after_stopping_settles_the_real_journal(self):
        import om_core as core

        invocation = 'a' * 32
        service = f'ActiveState=active\nInvocationID={invocation}\nMainPID=42\nControlGroup=/orca-serve.service'
        digest = om_admin.st.digest({'down': False, 'runtime': 'fixture', 'invocation': invocation, 'sessions': []})
        card = {'id': 'fixture', 'binding': {'digest': digest}}
        tap = {'answered_at': 1000, 'created_at': 1000, 'answer_source': {'date': 1000}}
        holds = {agent: {'agent': agent, 'owner': om.POD_DRAIN_OWNER, 'until': om_orca_window.utc(1900)}
                 for agent in om.POD_DRAIN_AGENTS}
        status = {'schema': 'pod-models/v1', 'status': {'preferences': {
            'status': 'ok', 'paused_meta': {}, 'paused_agents': [],
            'soft_drained_meta': holds, 'soft_drained_agents': list(holds),
        }}}
        processes = {'processes': {'42': 1}, 'tty_sessions': 0, 'fg_agents': 0, 'detached_agents': []}
        stop = u.stop

        def read(*words):
            reply = self.orca(*words)
            reply['_meta'] = {'runtimeId': 'fixture'}
            if words[:2] == ('terminal', 'list'):
                reply['result']['hostScope'] = {'hostIds': ['local'], 'omittedHostIds': []}
            return reply

        for source in ('pod', 'systemd', 'cgroup', 'window', 'seal'):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as temp:
                self.clock.now = 1000
                stopping = []
                wait_errors = []
                timeouts = []
                systemd_reads = 0

                def at_stopping(_store, _op):
                    stopping.append(u.read_journal()['id'])
                    self.clock.sleep(58.5)

                def capture(argv, *, timeout, stdin=None):
                    nonlocal systemd_reads
                    if argv[1:] == ['models', 'status', '--json']:
                        probe, result = 'pod', json.dumps(status)
                    else:
                        self.assertEqual(argv[:3], ['systemctl', 'show', 'orca-serve.service'])
                        probe, result = 'systemd', service
                        if stopping:
                            systemd_reads += 1
                        if systemd_reads != 2:  # Let not_running finish; timeout the census's invocation read.
                            return 0, result
                    if stopping and not timeouts and source == probe:
                        timeouts.append(timeout)
                        self.clock.sleep(timeout)
                        return 127, 'TimeoutExpired'
                    return 0, result

                def cgroup(_group):
                    if stopping and source == 'cgroup':
                        self.clock.sleep(1.5)
                        return None  # This probe reports an incomplete observation on expiry.
                    return processes

                def begin(**_kwargs):
                    if source == 'window':
                        self.clock.sleep(1.5)
                        return None
                    self.assertEqual(source, 'seal')
                    return {'id': 'window'}

                def seal(_handle):
                    self.assertEqual(source, 'seal')
                    self.clock.sleep(1.5)
                    raise ValueError('fixture seal failed')

                def observe_stop():
                    try:
                        stop()
                    except om.WaitExpired as error:
                        wait_errors.append(error)
                        raise

                root = pathlib.Path(temp)
                # Drain verification constructs an Admin before calling the mocked card check.
                config, policy = root / 'config.json', root / 'admin.json'
                config.write_text(json.dumps({'repos': [], 'writable_profiles': []}))
                policy.write_text('{}')
                with (
                    patch.object(core, 'CONFIG', config),
                    patch.object(om_admin, 'POLICY', policy),
                    patch.object(core, 'as_owner', side_effect=lambda argv: argv),
                    patch.object(core, 'capture', side_effect=capture),
                    patch.object(om, '_pod_hold_record', return_value={'card': card['id'], 'holds': holds}),
                    patch.object(om_admin.Admin, '_effect_drain_card', return_value=tap),
                    patch.object(om, '_cgroup_session_census', side_effect=cgroup),
                    patch.object(om_orca_window, 'begin', side_effect=begin),
                    patch.object(om_orca_window.LifecycleGrant, 'seal', side_effect=seal),
                    patch.object(u, 'stop', side_effect=observe_stop) as stop_port,
                    patch.object(u, 'rollback', side_effect=ValueError('unexpected rollback')) as rollback,
                ):
                    failure, _, final, journal, _, calls = self.governed_transaction(
                        root, after_stopping=at_stopping, drain_card=card, service_probe=SERVICE, read=read)
                self.assertEqual(len(stopping), 1)
                self.assertEqual(len(wait_errors), 1, str(failure))
                self.assertEqual(timeouts, [1.5] if source in ('pod', 'systemd') else [])
                self.assertEqual((failure.code, failure.definite), ('blocked', True))
                self.assertIn('Nothing was restarted', str(failure))
                self.assertEqual((final['phase'], final['journal_before']), ('restarting', 'b' * 32))
                self.assertEqual((journal['phase'], journal['id']), ('accepted', 'b' * 32))
                provisional = json.loads((root / 'journal' / (stopping[0] + '.json')).read_text())
                self.assertEqual(provisional['phase'], 'not-stopped')
                receipt = json.loads((root / 'update-status.json').read_text())
                self.assertEqual((receipt['phase'], receipt['transaction_id']), ('accepted', journal['id']))
                self.assertFalse((root / 'staged').exists())
                self.assertEqual(calls, [])
                stop_port.assert_called_once_with()
                rollback.assert_not_called()

    def test_drained_census_refusal_exits_cleanly_at_every_pre_stop_point(self):
        """Item 2 regression: every pre-stop census refusal (initial, gate.check, gate window, stop_check)
        must exit cleanly with definite=True and 'ask for a new drain card', never reaching rollback,
        final-stop, lifecycle_window_unknown, or hold_owed('rollback_failed')."""
        import om_core as core
        import om_orca_resume

        invocation = 'a' * 32
        service = f'ActiveState=active\nInvocationID={invocation}\nMainPID=42\nControlGroup=/orca-serve.service'
        digest = om_admin.st.digest({'down': False, 'runtime': 'fixture', 'invocation': invocation, 'sessions': []})
        card = {'id': 'fixture', 'binding': {'digest': digest}}
        tap = {'answered_at': 1000, 'created_at': 1000, 'answer_source': {'date': 1000}}
        holds = {agent: {'agent': agent, 'owner': om.POD_DRAIN_OWNER, 'until': om_orca_window.utc(1900)}
                 for agent in om.POD_DRAIN_AGENTS}
        status = {'schema': 'pod-models/v1', 'status': {'preferences': {
            'status': 'ok', 'paused_meta': {}, 'paused_agents': [],
            'soft_drained_meta': holds, 'soft_drained_agents': list(holds),
        }}}
        clean_cg = {'processes': {'42': 1}, 'tty_sessions': 0, 'fg_agents': 0, 'detached_agents': []}
        dirty_cg = {'processes': {'42': 1, '1780137': 2}, 'tty_sessions': 0, 'fg_agents': 0,
                    'detached_agents': ['agy:1780137', 'agy:1780775']}
        stop = u.stop

        def read(*words):
            reply = self.orca(*words)
            reply['_meta'] = {'runtimeId': 'fixture'}
            if words[:2] == ('terminal', 'list'):
                reply['result']['hostScope'] = {'hostIds': ['local'], 'omittedHostIds': []}
            return reply

        # Fail on the 1st (initial), 2nd (gate.check before stopping), 3rd (gate(capture_window=True)),
        # 4th (final_census before begin), and 5th (stop_check AFTER begin+seal+dispatch: exact Op 2 path!).
        for fail_on_call, label in (
            (1, 'initial_before_pause'),
            (2, 'gate_check_before_stopping'),
            (3, 'gate_window_first_census'),
            (4, 'gate_window_final_census'),
            (5, 'stop_check_after_seal_and_dispatch'),
        ):
            with self.subTest(point=label), tempfile.TemporaryDirectory() as temp:
                self.clock.now = 1000
                census_calls = [0]
                root = pathlib.Path(temp)
                config, policy = root / 'config.json', root / 'admin.json'
                config.write_text(json.dumps({'repos': [], 'writable_profiles': []}))
                policy.write_text('{}')
                win_dir = root / 'windows'
                win_dir.mkdir()
                intent_path = win_dir / 'fixture.win-111111111111.intent.json'
                handle = {'id': 'win-111111111111', 'path': str(intent_path), 'digest': 'sha256:' + '0' * 64,
                          'invocation': invocation, 'processes': {'42': 1},
                          'control_group': '/orca-serve.service', 'old_runtime': 'fixture', 'kind': 'restart'}

                def capture(argv, *, timeout, stdin=None):
                    if argv[1:] == ['models', 'status', '--json']:
                        return 0, json.dumps(status)
                    return 0, service

                def cgroup(_group):
                    # Always return dirty on the targeted census invocation (including across its settle polls).
                    return dirty_cg if census_calls[0] == fail_on_call else clean_cg

                real_drain_census = om.drain_census

                def counting_census(*args, **kwargs):
                    census_calls[0] += 1
                    kwargs['settle_s'] = 0.0
                    return real_drain_census(*args, **kwargs)

                def fake_begin(**_kwargs):
                    return handle

                with contextlib.ExitStack() as outer:
                    for ctx in (
                        patch.object(core, 'CONFIG', config),
                        patch.object(om_admin, 'POLICY', policy),
                        patch.object(core, 'as_owner', side_effect=lambda argv: argv),
                        patch.object(core, 'capture', side_effect=capture),
                        patch.object(om, '_pod_hold_record', return_value={'card': card['id'], 'holds': holds}),
                        patch.object(om_admin.Admin, '_effect_drain_card', return_value=tap),
                        patch.object(om, '_cgroup_session_census', side_effect=cgroup),
                        patch.object(om, 'drain_census', side_effect=counting_census),
                        patch.object(om_orca_window, 'begin', side_effect=fake_begin),
                        patch.object(om_orca_window, 'sealed', return_value=True),
                        patch.object(om_orca_window, '_read', return_value={
                            'old_runtime': 'fixture', 'invocation': invocation, 'live_handles': []}),
                        patch.object(om_orca_window, '_service', return_value={
                            'ActiveState': 'active', 'MainPID': '42',
                            'InvocationID': invocation, 'ControlGroup': '/orca-serve.service'}),
                        patch.object(om_orca_window, 'ROOT', win_dir),
                        patch.object(om_orca_resume, 'root_folder', return_value=root / 'resume'),
                        patch.object(om_orca_resume, 'load', return_value={'entries': []}),
                        patch.object(u, 'stop', side_effect=stop),
                    ):
                        outer.enter_context(ctx)
                    hold_owed = outer.enter_context(patch.object(om_orca_resume, 'hold_owed'))
                    rollback = outer.enter_context(patch.object(u, 'rollback', side_effect=ValueError('unexpected rollback')))
                    if fail_on_call <= 2:
                        # Points 1 and 2 fail before record_drain_restart writes progress; run maintain_step directly.
                        instruction = {
                            'op': f'op-{fail_on_call:012x}',
                            'n': 1,
                            'capability': 'dev.orca.maintain',
                            'args': {'action': 'update', 'target': 'latest', 'drain': True},
                            'facts': {'action': 'update', 'target': 'latest', 'drain': True, 'drain_digest': digest},
                        }
                        plan_doc = {'facts': instruction['facts']}
                        instruction['plan_digest'] = om_admin.st.digest(plan_doc)
                        store = om_admin.st.Store(root / 'admin', root / 'anchor')
                        store.init()
                        store.create(dict(id=instruction['op'], capability='dev.orca.maintain', state='running', epoch=1,
                                          args=instruction['args'], plan=plan_doc, plan_digest=instruction['plan_digest'],
                                          drain_card=card))
                        current = {'version': 'v1.4.220', 'runtime': {'invocation_id': invocation}}
                        report = {'action': 'update', 'latest': {'version': 'v1.4.221'}, 'current': current}
                        staged = root / 'staged'
                        staged.mkdir()
                        svc_map = {'ActiveState': 'active', 'MainPID': '42',
                                   'InvocationID': invocation, 'ControlGroup': '/orca-serve.service'}
                        with contextlib.ExitStack() as stack:
                            for ctx in (
                                patch.multiple(u, STATE=root / 'journal', PUBLIC_STATE=root / 'update-status.json',
                                               LOCK=root / 'update.lock', read_journal=READ_JOURNAL),
                                patch.object(u, 'process_stamp', return_value=1),
                                patch.object(om, 'interrupted', return_value=False),
                                patch.object(om, '_service', return_value=svc_map),
                                patch.object(om, '_version', return_value=current['version']),
                                patch.object(u, 'service', return_value=svc_map),
                                patch.object(u, 'plan', return_value=report),
                                patch.object(u, 'select', return_value=report['latest']),
                                patch.object(u, 'policy_snapshot', return_value={}),
                                patch.object(u, 'prepare', return_value=staged),
                                patch.object(u, 'installed', return_value=current),
                                patch.object(u, 'launchers', return_value={}),
                                patch.object(u, 'governed_admin'),
                                patch.object(u, 'health'),
                                patch.object(u, 'profile_paths'),
                                patch.object(u, 'assert_policy'),
                                patch.object(u, '_prepare_policy'),
                            ):
                                stack.enter_context(ctx)
                            native_calls = stack.enter_context(patch.object(u, 'capture', return_value=(0, '')))
                            with self.assertRaises(ex.StepError) as raised:
                                om.maintain_step(instruction, read=read, store=store, sleep=self.clock.sleep, clock=self.clock)
                        failure = raised.exception
                        calls = native_calls.call_args_list
                        journal = None
                    else:
                        failure, _, _, journal, _, calls = self.governed_transaction(
                            root, drain_card=card, service_probe=SERVICE, read=read)
                self.assertEqual(census_calls[0], fail_on_call, label)
                self.assertEqual((failure.code, failure.definite), ('drain_census_unreliable', True), str(failure))
                self.assertIn('ask for a new drain card', str(failure))
                self.assertIn('agy:1780137', str(failure))
                self.assertEqual(calls, [])
                rollback.assert_not_called()
                hold_owed.assert_not_called()
                if journal is not None:
                    self.assertEqual((journal['phase'], journal['id']), ('accepted', 'b' * 32))
                    self.assertFalse((root / 'staged').exists())

    def test_activate_now_skips_hold_owed_on_pre_stop_drain_refusal(self):
        import om_orca
        import om_orca_resume

        grant = Mock(crossed=False)
        capture_obj = Mock(drain=True, lifecycle=grant)
        refusal = ex.StepError('drain_census_unreliable', 'census failed; ask for a new drain card.', definite=True)
        with (om_orca_window.control(capture_obj),
              patch.object(om_orca, '_activate_now', side_effect=refusal),
              patch.object(om_orca_resume, 'hold_owed') as hold_owed,
              self.assertRaises(ex.StepError) as raised):
            om_orca.activate_now('restart', window=capture_obj)
        self.assertEqual(raised.exception.code, 'drain_census_unreliable')
        hold_owed.assert_not_called()

        # Once crossed, any failure still calls hold_owed('activation_unverified').
        grant.crossed = True
        with (om_orca_window.control(capture_obj),
              patch.object(om_orca, '_activate_now', side_effect=refusal),
              patch.object(om_orca_resume, 'hold_owed') as hold_owed,
              self.assertRaises(ex.StepError)):
            om_orca.activate_now('restart', window=capture_obj)
        hold_owed.assert_called_once_with('activation_unverified')

    def test_drain_stop_rechecks_durable_authority_after_census_settle(self):
        import om_hold as stage_d
        import om_core as core
        import om_orca_resume

        invocation = 'a' * 32
        service = f'ActiveState=active\nInvocationID={invocation}\nMainPID=42\nControlGroup=/orca-serve.service'
        digest = om_admin.st.digest({'down': False, 'runtime': 'fixture', 'invocation': invocation, 'sessions': []})
        card = {'id': 'fixture', 'binding': {'digest': digest}}
        tap = {'answered_at': 1000, 'created_at': 1000, 'answer_source': {'date': 1000}}
        holds = {agent: {'agent': agent, 'owner': om.POD_DRAIN_OWNER, 'until': om_orca_window.utc(1900)}
                 for agent in om.POD_DRAIN_AGENTS}
        status = {'schema': 'pod-models/v1', 'status': {'preferences': {
            'status': 'ok', 'paused_meta': {}, 'paused_agents': [],
            'soft_drained_meta': holds, 'soft_drained_agents': list(holds),
        }}}
        clean_cg = {'processes': {'42': 1}, 'tty_sessions': 0, 'fg_agents': 0, 'detached_agents': []}
        dirty_cg = {'processes': {'42': 1, '1780137': 2}, 'tty_sessions': 0, 'fg_agents': 0,
                    'detached_agents': ['agy:1780137']}
        stop = u.stop

        def read(*words):
            reply = self.orca(*words)
            reply['_meta'] = {'runtimeId': 'fixture'}
            if words[:2] == ('terminal', 'list'):
                reply['result']['hostScope'] = {'hostIds': ['local'], 'omittedHostIds': []}
            return reply

        for revocation in ('stage_d_hold', 'cancelled', 'drain_card'):
            with self.subTest(revocation=revocation), tempfile.TemporaryDirectory() as temp:
                self.clock.now = 1000
                root = pathlib.Path(temp)
                hold_root = root / 'stage_d'
                hold_file = hold_root / 'var/lib/om-hold/hold'
                hold_file.parent.mkdir(parents=True, exist_ok=True)
                config, policy = root / 'config.json', root / 'admin.json'
                config.write_text(json.dumps({'repos': [], 'writable_profiles': []}))
                policy.write_text('{}')
                win_dir = root / 'windows'
                win_dir.mkdir()
                intent_path = win_dir / 'fixture.win-111111111111.intent.json'
                handle = {'id': 'win-111111111111', 'path': str(intent_path), 'digest': 'sha256:' + '0' * 64,
                          'invocation': invocation, 'processes': {'42': 1},
                          'control_group': '/orca-serve.service', 'old_runtime': 'fixture', 'kind': 'restart'}
                card_revoked = [False]
                sleep_called = [0]
                census_calls = [0]
                polls_on_stop_check = [0]
                live_store = []

                def capture(argv, *, timeout, stdin=None):
                    if argv[1:] == ['models', 'status', '--json']:
                        return 0, json.dumps(status)
                    return 0, service

                def cgroup(_group):
                    # Census calls 1..4 pass immediately; call 5 (stop_check right before native systemctl stop)
                    # sees a transient helper on poll 1, sleeps (which revokes durable authority), then clears on poll 2.
                    if census_calls[0] == 5:
                        polls_on_stop_check[0] += 1
                        return dirty_cg if polls_on_stop_check[0] == 1 else clean_cg
                    return clean_cg

                real_drain_census = om.drain_census

                def counting_census(*args, **kwargs):
                    census_calls[0] += 1
                    kwargs = dict(kwargs, settle_s=5.0, settle_poll_s=0.25, sleep=sleep_and_revoke)
                    return real_drain_census(*args, **kwargs)

                def sleep_and_revoke(dt):
                    sleep_called[0] += 1
                    self.clock.sleep(dt)
                    if revocation == 'stage_d_hold':
                        hold_file.write_text('hold')
                    elif revocation == 'cancelled':
                        st_obj, op_id = live_store[0]
                        st_obj.update(op_id, lambda op: op.update(
                            state='cancel-requested', cancel={'by': 'fixture'}))
                    elif revocation == 'drain_card':
                        card_revoked[0] = True

                def check_card(_self, _op, _cap):
                    if card_revoked[0]:
                        raise om_admin.Refusal('drain_card', 'Drain card was revoked during settle wait.')
                    return tap

                def fake_begin(**_kw):
                    intent_path.write_text('{}')
                    return handle

                def capture_store(st_obj, op_id):
                    live_store.append((st_obj, op_id))

                with contextlib.ExitStack() as outer:
                    for ctx in (
                        patch.object(stage_d, 'HOLD_ROOT', hold_root),
                        patch.object(core, 'CONFIG', config),
                        patch.object(om_admin, 'POLICY', policy),
                        patch.object(core, 'as_owner', side_effect=lambda argv: argv),
                        patch.object(core, 'capture', side_effect=capture),
                        patch.object(om, '_pod_hold_record', return_value={'card': card['id'], 'holds': holds}),
                        patch.object(om_admin.Admin, '_effect_drain_card', check_card),
                        patch.object(om, '_cgroup_session_census', side_effect=cgroup),
                        patch.object(om, 'drain_census', side_effect=counting_census),
                        patch.object(om_orca_window, 'begin', side_effect=fake_begin),
                        patch.object(om_orca_window, 'sealed', return_value=True),
                        patch.object(om_orca_window, '_read', return_value={
                            'old_runtime': 'fixture', 'invocation': invocation, 'live_handles': []}),
                        patch.object(om_orca_window, '_service', return_value={
                            'ActiveState': 'active', 'MainPID': '42',
                            'InvocationID': invocation, 'ControlGroup': '/orca-serve.service'}),
                        patch.object(om_orca_window, 'ROOT', win_dir),
                        patch.object(om_orca_resume, 'root_folder', return_value=root / 'resume'),
                        patch.object(om_orca_resume, 'load', return_value={'entries': []}),
                        patch.object(u, 'stop', side_effect=stop),
                    ):
                        outer.enter_context(ctx)
                    hold_owed = outer.enter_context(patch.object(om_orca_resume, 'hold_owed'))
                    rollback = outer.enter_context(patch.object(u, 'rollback', side_effect=ValueError('unexpected rollback')))
                    failure, _, _, journal, _, calls = self.governed_transaction(
                        root, drain_card=card, service_probe=SERVICE, read=read, after_stopping=capture_store)
                self.assertEqual(census_calls[0], 5, revocation)
                self.assertGreaterEqual(sleep_called[0], 1, f'{revocation}: expected settle wait to run')
                self.assertEqual((failure.code, failure.definite), (revocation, True), str(failure))
                self.assertEqual(calls, [], f'native stop ran despite {revocation} during settle')
                rollback.assert_not_called()
                hold_owed.assert_not_called()
                self.assertEqual((journal['phase'], journal['id']), ('accepted', 'b' * 32))
                self.assertFalse((root / 'staged').exists())

    def test_drain_stop_blocks_arrivals_during_post_settle_pod_hold_read(self):
        import om_hold as stage_d
        import om_core as core
        import om_orca_resume

        invocation = 'a' * 32
        service = f'ActiveState=active\nInvocationID={invocation}\nMainPID=42\nControlGroup=/orca-serve.service'
        digest = om_admin.st.digest({'down': False, 'runtime': 'fixture', 'invocation': invocation, 'sessions': []})
        card = {'id': 'fixture', 'binding': {'digest': digest}}
        tap = {'answered_at': 1000, 'created_at': 1000, 'answer_source': {'date': 1000}}
        holds = {agent: {'agent': agent, 'owner': om.POD_DRAIN_OWNER, 'until': om_orca_window.utc(1900)}
                 for agent in om.POD_DRAIN_AGENTS}
        status = {'schema': 'pod-models/v1', 'status': {'preferences': {
            'status': 'ok', 'paused_meta': {}, 'paused_agents': [],
            'soft_drained_meta': holds, 'soft_drained_agents': list(holds),
        }}}
        clean_cg = {'processes': {'42': 1}, 'tty_sessions': 0, 'fg_agents': 0, 'detached_agents': []}
        dirty_cg = {'processes': {'42': 1, '1780137': 2}, 'tty_sessions': 0, 'fg_agents': 0,
                    'detached_agents': ['agy:1780137']}
        extra_term_cg = {'processes': {'42': 1, '500': 3}, 'tty_sessions': 1, 'fg_agents': 0, 'detached_agents': []}
        stop = u.stop

        for arrival, expected_code in (
            ('new_terminal', 'drain_sessions_changed'),
            ('stage_d_hold', 'stage_d_hold'),
            ('cancelled', 'cancelled'),
        ):
            with self.subTest(arrival=arrival), tempfile.TemporaryDirectory() as temp:
                self.clock.now = 1000
                root = pathlib.Path(temp)
                hold_root = root / 'stage_d'
                hold_file = hold_root / 'var/lib/om-hold/hold'
                hold_file.parent.mkdir(parents=True, exist_ok=True)
                config, policy = root / 'config.json', root / 'admin.json'
                config.write_text(json.dumps({'repos': [], 'writable_profiles': []}))
                policy.write_text('{}')
                win_dir = root / 'windows'
                win_dir.mkdir()
                intent_path = win_dir / 'fixture.win-111111111111.intent.json'
                handle = {'id': 'win-111111111111', 'path': str(intent_path), 'digest': 'sha256:' + '0' * 64,
                          'invocation': invocation, 'processes': {'42': 1},
                          'control_group': '/orca-serve.service', 'old_runtime': 'fixture', 'kind': 'restart'}
                local_orca = FakeOrca()
                census_calls = [0]
                polls_on_stop_check = [0]
                in_post_settle = [False]
                pod_read_order = []
                new_term_opened = [False]
                live_store = []

                def read(*words):
                    reply = local_orca(*words)
                    reply['_meta'] = {'runtimeId': 'fixture'}
                    if words[:2] == ('terminal', 'list'):
                        reply['result']['hostScope'] = {'hostIds': ['local'], 'omittedHostIds': []}
                        if in_post_settle[0]:
                            pod_read_order.append('closing_terminal_list')
                    return reply

                def capture(argv, *, timeout, stdin=None):
                    if argv[1:] == ['models', 'status', '--json']:
                        if in_post_settle[0]:
                            pod_read_order.append('post_settle_pod_hold_read')
                            if arrival == 'new_terminal':
                                local_orca.terminals.append({
                                    'handle': 'term_late_1', 'incarnationId': 'inc-late-1',
                                    'executionHostId': 'local', 'agentIdentity': '',
                                    'title': 'zsh', 'worktreePath': '/home/j3w1/dev/theme',
                                    'lastOutputAt': 1000, 'connected': True, 'orphaned': False,
                                })
                                new_term_opened[0] = True
                            elif arrival == 'stage_d_hold':
                                hold_file.write_text('hold')
                            elif arrival == 'cancelled':
                                st_obj, op_id = live_store[0]
                                st_obj.update(op_id, lambda op: op.update(
                                    state='cancel-requested', cancel={'by': 'owner'}))
                        return 0, json.dumps(status)
                    return 0, service

                def cgroup(_group):
                    if census_calls[0] == 5:
                        polls_on_stop_check[0] += 1
                        if polls_on_stop_check[0] == 1:
                            return dirty_cg
                        if new_term_opened[0]:
                            return extra_term_cg
                    return clean_cg

                real_drain_census = om.drain_census

                def counting_census(*args, **kwargs):
                    census_calls[0] += 1
                    if census_calls[0] == 5:
                        def mark_settle(dt):
                            in_post_settle[0] = True
                            self.clock.sleep(dt)
                        kwargs = dict(kwargs, settle_s=5.0, settle_poll_s=0.25, sleep=mark_settle)
                    else:
                        kwargs = dict(kwargs, settle_s=0)
                    return real_drain_census(*args, **kwargs)

                def fake_begin(**_kw):
                    intent_path.write_text('{}')
                    return handle

                with contextlib.ExitStack() as outer:
                    for ctx in (
                        patch.object(stage_d, 'HOLD_ROOT', hold_root),
                        patch.object(core, 'CONFIG', config),
                        patch.object(om_admin, 'POLICY', policy),
                        patch.object(core, 'as_owner', side_effect=lambda argv: argv),
                        patch.object(core, 'capture', side_effect=capture),
                        patch.object(om, '_pod_hold_record', return_value={'card': card['id'], 'holds': holds}),
                        patch.object(om_admin.Admin, '_effect_drain_card', return_value=tap),
                        patch.object(om, '_cgroup_session_census', side_effect=cgroup),
                        patch.object(om, 'drain_census', side_effect=counting_census),
                        patch.object(om_orca_window, 'begin', side_effect=fake_begin),
                        patch.object(om_orca_window, 'sealed', return_value=True),
                        patch.object(om_orca_window, '_read', return_value={
                            'old_runtime': 'fixture', 'invocation': invocation, 'live_handles': []}),
                        patch.object(om_orca_window, '_service', return_value={
                            'ActiveState': 'active', 'MainPID': '42',
                            'InvocationID': invocation, 'ControlGroup': '/orca-serve.service'}),
                        patch.object(om_orca_window, 'ROOT', win_dir),
                        patch.object(om_orca_resume, 'root_folder', return_value=root / 'resume'),
                        patch.object(om_orca_resume, 'load', return_value={'entries': []}),
                        patch.object(u, 'stop', side_effect=stop),
                    ):
                        outer.enter_context(ctx)
                    hold_owed = outer.enter_context(patch.object(om_orca_resume, 'hold_owed'))
                    rollback = outer.enter_context(patch.object(u, 'rollback', side_effect=ValueError('unexpected rollback')))
                    failure, _, _, journal, _, calls = self.governed_transaction(
                        root, drain_card=card, service_probe=SERVICE, read=read,
                        after_stopping=lambda st_obj, op_id: live_store.append((st_obj, op_id)))
                self.assertEqual(census_calls[0], 5, arrival)
                self.assertEqual((failure.code, failure.definite), (expected_code, True), str(failure))
                self.assertEqual(calls, [], f'native stop ran despite {arrival} during post-settle pod hold read')
                # The blocking post-settle Pod hold read must occur at most once and strictly before the closing snapshot.
                self.assertEqual(pod_read_order.count('post_settle_pod_hold_read'), 1, pod_read_order)
                if 'closing_terminal_list' in pod_read_order:
                    self.assertLess(pod_read_order.index('post_settle_pod_hold_read'),
                                    pod_read_order.index('closing_terminal_list'))
                rollback.assert_not_called()
                hold_owed.assert_not_called()
                self.assertEqual((journal['phase'], journal['id']), ('accepted', 'b' * 32))
                self.assertFalse((root / 'staged').exists())

    def test_clean_final_drain_census_blocks_cancel_and_stage_d_hold_without_store_lock(self):
        import om_hold as stage_d
        import om_core as core
        import om_orca_resume

        invocation = 'a' * 32
        service = f'ActiveState=active\nInvocationID={invocation}\nMainPID=42\nControlGroup=/orca-serve.service'
        digest = om_admin.st.digest({'down': False, 'runtime': 'fixture', 'invocation': invocation, 'sessions': []})
        card = {'id': 'fixture', 'binding': {'digest': digest}}
        tap = {'answered_at': 1000, 'created_at': 1000, 'answer_source': {'date': 1000}}
        holds = {agent: {'agent': agent, 'owner': om.POD_DRAIN_OWNER, 'until': om_orca_window.utc(1900)}
                 for agent in om.POD_DRAIN_AGENTS}
        status = {'schema': 'pod-models/v1', 'status': {'preferences': {
            'status': 'ok', 'paused_meta': {}, 'paused_agents': [],
            'soft_drained_meta': holds, 'soft_drained_agents': list(holds),
        }}}
        clean_cg = {'processes': {'42': 1}, 'tty_sessions': 0, 'fg_agents': 0, 'detached_agents': []}
        stop = u.stop

        for arrival in ('cancelled', 'stage_d_hold', 'epoch'):
            with self.subTest(arrival=arrival), tempfile.TemporaryDirectory() as temp:
                self.clock.now = 1000
                root = pathlib.Path(temp)
                hold_root = root / 'stage_d'
                hold_file = hold_root / 'var/lib/om-hold/hold'
                hold_file.parent.mkdir(parents=True, exist_ok=True)
                config, policy = root / 'config.json', root / 'admin.json'
                config.write_text(json.dumps({'repos': [], 'writable_profiles': []}))
                policy.write_text('{}')
                win_dir = root / 'windows'
                win_dir.mkdir()
                intent_path = win_dir / 'fixture.win-111111111111.intent.json'
                handle = {'id': 'win-111111111111', 'path': str(intent_path), 'digest': 'sha256:' + '0' * 64,
                          'invocation': invocation, 'processes': {'42': 1},
                          'control_group': '/orca-serve.service', 'old_runtime': 'fixture', 'kind': 'restart'}
                local_orca = FakeOrca()
                census_calls = [0]
                live_store = []
                lock_after_snapshot = [False]
                snapshot_done = [False]

                def read(*words):
                    reply = local_orca(*words)
                    reply['_meta'] = {'runtimeId': 'fixture'}
                    if words[:2] == ('terminal', 'list'):
                        reply['result']['hostScope'] = {'hostIds': ['local'], 'omittedHostIds': []}
                        if census_calls[0] == 5:
                            st_obj, op_id = live_store[0]
                            if arrival == 'cancelled':
                                st_obj.update(op_id, lambda op: op.update(
                                    state='cancel-requested', cancel={'by': 'owner'}))
                            elif arrival == 'stage_d_hold':
                                hold_file.write_text('hold')
                            elif arrival == 'epoch':
                                st_obj.update_state(lambda s: s.update(epoch=s['epoch'] + 1))
                            snapshot_done[0] = True
                    return reply

                def capture(argv, *, timeout, stdin=None):
                    if argv[1:] == ['models', 'status', '--json']:
                        return 0, json.dumps(status)
                    return 0, service

                real_drain_census = om.drain_census

                def counting_census(*args, **kwargs):
                    census_calls[0] += 1
                    kwargs = dict(kwargs, settle_s=0)
                    return real_drain_census(*args, **kwargs)

                real_store_lock = om_admin.st.Store.lock
                cleanup_started = [False]
                real_give_back = om._give_back

                def spy_give_back(*a, **kw):
                    cleanup_started[0] = True
                    return real_give_back(*a, **kw)

                @contextlib.contextmanager
                def spy_lock(store_self, *a, **kw):
                    if snapshot_done[0] and not cleanup_started[0]:
                        lock_after_snapshot[0] = True
                    with real_store_lock(store_self, *a, **kw):
                        yield

                def fake_begin(**_kw):
                    intent_path.write_text('{}')
                    return handle

                with contextlib.ExitStack() as outer:
                    for ctx in (
                        patch.object(stage_d, 'HOLD_ROOT', hold_root),
                        patch.object(om_admin.st.Store, 'lock', spy_lock),
                        patch.object(om, '_give_back', side_effect=spy_give_back),
                        patch.object(core, 'CONFIG', config),
                        patch.object(om_admin, 'POLICY', policy),
                        patch.object(core, 'as_owner', side_effect=lambda argv: argv),
                        patch.object(core, 'capture', side_effect=capture),
                        patch.object(om, '_pod_hold_record', return_value={'card': card['id'], 'holds': holds}),
                        patch.object(om_admin.Admin, '_effect_drain_card', return_value=tap),
                        patch.object(om, '_cgroup_session_census', return_value=clean_cg),
                        patch.object(om, 'drain_census', side_effect=counting_census),
                        patch.object(om_orca_window, 'begin', side_effect=fake_begin),
                        patch.object(om_orca_window, 'sealed', return_value=True),
                        patch.object(om_orca_window, '_read', return_value={
                            'old_runtime': 'fixture', 'invocation': invocation, 'live_handles': []}),
                        patch.object(om_orca_window, '_service', return_value={
                            'ActiveState': 'active', 'MainPID': '42',
                            'InvocationID': invocation, 'ControlGroup': '/orca-serve.service'}),
                        patch.object(om_orca_window, 'ROOT', win_dir),
                        patch.object(om_orca_resume, 'root_folder', return_value=root / 'resume'),
                        patch.object(om_orca_resume, 'load', return_value={'entries': []}),
                        patch.object(u, 'stop', side_effect=stop),
                    ):
                        outer.enter_context(ctx)
                    hold_owed = outer.enter_context(patch.object(om_orca_resume, 'hold_owed'))
                    rollback = outer.enter_context(patch.object(u, 'rollback', side_effect=ValueError('unexpected rollback')))
                    failure, _, _, journal, _, calls = self.governed_transaction(
                        root, drain_card=card, service_probe=SERVICE, read=read,
                        after_stopping=lambda st_obj, op_id: live_store.append((st_obj, op_id)))
                self.assertEqual(census_calls[0], 5, arrival)
                self.assertEqual((failure.code, failure.definite), (arrival, True), str(failure))
                self.assertEqual(calls, [], f'native stop ran despite {arrival} on clean final census')
                self.assertFalse(lock_after_snapshot[0], f'Store.lock acquired after clean snapshot on {arrival}')
                rollback.assert_not_called()
                hold_owed.assert_not_called()
                self.assertEqual((journal['phase'], journal['id']), ('accepted', 'b' * 32))

    def test_settled_final_drain_census_never_acquires_store_lock_after_closing_snapshot(self):
        import om_core as core
        import om_orca_resume

        invocation = 'a' * 32
        service = f'ActiveState=active\nInvocationID={invocation}\nMainPID=42\nControlGroup=/orca-serve.service'
        digest = om_admin.st.digest({'down': False, 'runtime': 'fixture', 'invocation': invocation, 'sessions': []})
        card = {'id': 'fixture', 'binding': {'digest': digest}}
        tap = {'answered_at': 1000, 'created_at': 1000, 'answer_source': {'date': 1000}}
        holds = {agent: {'agent': agent, 'owner': om.POD_DRAIN_OWNER, 'until': om_orca_window.utc(1900)}
                 for agent in om.POD_DRAIN_AGENTS}
        status = {'schema': 'pod-models/v1', 'status': {'preferences': {
            'status': 'ok', 'paused_meta': {}, 'paused_agents': [],
            'soft_drained_meta': holds, 'soft_drained_agents': list(holds),
        }}}
        clean_cg = {'processes': {'42': 1}, 'tty_sessions': 0, 'fg_agents': 0, 'detached_agents': []}
        dirty_cg = {'processes': {'42': 1, '1780137': 2}, 'tty_sessions': 0, 'fg_agents': 0,
                    'detached_agents': ['agy:1780137']}
        stop = u.stop

        with tempfile.TemporaryDirectory() as temp:
            self.clock.now = 1000
            root = pathlib.Path(temp)
            config, policy = root / 'config.json', root / 'admin.json'
            config.write_text(json.dumps({'repos': [], 'writable_profiles': []}))
            policy.write_text('{}')
            win_dir = root / 'windows'
            win_dir.mkdir()
            intent_path = win_dir / 'fixture.win-111111111111.intent.json'
            handle = {'id': 'win-111111111111', 'path': str(intent_path), 'digest': 'sha256:' + '0' * 64,
                      'invocation': invocation, 'processes': {'42': 1},
                      'control_group': '/orca-serve.service', 'old_runtime': 'fixture', 'kind': 'restart'}
            local_orca = FakeOrca()
            census_calls = [0]
            polls_on_stop_check = [0]
            in_post_settle = [False]
            closing_snapshot_started = [False]
            locks_after_closing = []

            def read(*words):
                reply = local_orca(*words)
                reply['_meta'] = {'runtimeId': 'fixture'}
                if words[:2] == ('terminal', 'list'):
                    reply['result']['hostScope'] = {'hostIds': ['local'], 'omittedHostIds': []}
                    if in_post_settle[0]:
                        closing_snapshot_started[0] = True
                return reply

            def capture(argv, *, timeout, stdin=None):
                if argv[1:] == ['models', 'status', '--json']:
                    return 0, json.dumps(status)
                return 0, service

            def cgroup(_group):
                if census_calls[0] == 5:
                    polls_on_stop_check[0] += 1
                    return dirty_cg if polls_on_stop_check[0] == 1 else clean_cg
                return clean_cg

            real_drain_census = om.drain_census

            def counting_census(*args, **kwargs):
                census_calls[0] += 1
                if census_calls[0] == 5:
                    def mark_settle(dt):
                        in_post_settle[0] = True
                        self.clock.sleep(dt)
                    kwargs = dict(kwargs, settle_s=5.0, settle_poll_s=0.25, sleep=mark_settle)
                else:
                    kwargs = dict(kwargs, settle_s=0)
                return real_drain_census(*args, **kwargs)

            real_store_lock = om_admin.st.Store.lock
            real_root_binding = om.root_binding
            pre_snapshot_rechecks = []

            @contextlib.contextmanager
            def spy_lock(store_self, *a, **kw):
                if closing_snapshot_started[0]:
                    locks_after_closing.append('store_lock')
                with real_store_lock(store_self, *a, **kw):
                    yield

            def lock_taking_drain_card(admin_self, _op, _cap, **_kw):
                # Real Admin._effect_drain_card reads Requests.get() under Store.lock().
                if in_post_settle[0] and not closing_snapshot_started[0]:
                    pre_snapshot_rechecks.append('effect_drain_card')
                if closing_snapshot_started[0]:
                    locks_after_closing.append('effect_drain_card')
                with admin_self.store.lock():
                    return tap

            def spy_root_binding(*a, **kw):
                if in_post_settle[0] and not closing_snapshot_started[0]:
                    pre_snapshot_rechecks.append('root_binding')
                if closing_snapshot_started[0]:
                    locks_after_closing.append('root_binding')
                return real_root_binding(*a, **kw)

            def fake_begin(**_kw):
                intent_path.write_text('{}')
                return handle

            with contextlib.ExitStack() as outer:
                for ctx in (
                    patch.object(om_admin.st.Store, 'lock', spy_lock),
                    patch.object(om, 'root_binding', side_effect=spy_root_binding),
                    patch.object(core, 'CONFIG', config),
                    patch.object(om_admin, 'POLICY', policy),
                    patch.object(core, 'as_owner', side_effect=lambda argv: argv),
                    patch.object(core, 'capture', side_effect=capture),
                    patch.object(om, '_pod_hold_record', return_value={'card': card['id'], 'holds': holds}),
                    patch.object(om_admin.Admin, '_effect_drain_card', lock_taking_drain_card),
                    patch.object(om, '_cgroup_session_census', side_effect=cgroup),
                    patch.object(om, 'drain_census', side_effect=counting_census),
                    patch.object(om_orca_window, 'begin', side_effect=fake_begin),
                    patch.object(om_orca_window, 'sealed', return_value=True),
                    patch.object(om_orca_window, '_read', return_value={
                        'old_runtime': 'fixture', 'invocation': invocation, 'live_handles': []}),
                    patch.object(om_orca_window, '_service', return_value={
                        'ActiveState': 'active', 'MainPID': '42',
                        'InvocationID': invocation, 'ControlGroup': '/orca-serve.service'}),
                    patch.object(om_orca_window, 'ROOT', win_dir),
                    patch.object(om_orca_resume, 'root_folder', return_value=root / 'resume'),
                    patch.object(om_orca_resume, 'load', return_value={'entries': []}),
                    patch.object(u, 'stop', side_effect=stop),
                ):
                    outer.enter_context(ctx)
                # Abort right when native systemctl stop runs so we inspect the exact lock trace up to dispatch.
                reached_stop = [False]
                locks_before_stop = []

                def stop_sentinel(argv, timeout=60):
                    if argv == ['systemctl', 'stop', 'orca-serve.service']:
                        reached_stop[0] = True
                        locks_before_stop.extend(locks_after_closing)
                        raise RuntimeError('reached_native_stop')
                    return 0, ''
                outer.enter_context(patch.object(u, '_probe_capture', side_effect=stop_sentinel))
                self.governed_transaction(root, drain_card=card, service_probe=SERVICE, read=read)
            self.assertTrue(closing_snapshot_started[0])
            self.assertTrue(reached_stop[0])
            self.assertIn('root_binding', pre_snapshot_rechecks)
            self.assertIn('effect_drain_card', pre_snapshot_rechecks)
            self.assertEqual(locks_before_stop, [])

    def test_no_stop_governed_recovery_before_failure_does_not_claim_orca_restarted(self):
        self.orca.automation('a', True)
        with (patch.object(om, 'interrupted', return_value=True),
              patch.object(om, '_version', return_value='v1.4.304'),
              patch.object(u, 'recover_governed', return_value={
                  'action': 'no-stop-settled', 'version': 'v1.4.304', 'server': 'PASS'}),
              patch.object(om, 'update', side_effect=ValueError('upstream unreachable')),
              self.assertRaises(ex.StepError) as raised):
            self.run_step('update')
        message = str(raised.exception)
        self.assertIn('settled on v1.4.304 without restarting it', message)
        self.assertIn('the requested update did not run', message)
        self.assertNotIn('was rolled back first, so Orca restarted', message)

    def test_expiry_with_an_unsettled_stopping_journal_keeps_restart_progress_and_is_unknown(self):
        atomic = u._native_atomic

        def fail_receipt_restore(path, data, mode):
            if self.clock.now == 1060 and path == u.PUBLIC_STATE:
                raise OSError('could not restore previous receipt')
            return atomic(path, data, mode)

        with (tempfile.TemporaryDirectory() as temp, patch.object(u, '_native_atomic', side_effect=fail_receipt_restore),
              patch.object(om_orca_window, 'step', side_effect=lambda *_args: self.clock.sleep(60))):
            failure, _, final, journal, readback, calls = self.governed_transaction(pathlib.Path(temp))
        self.assertEqual((failure.code, failure.definite), ('journal_unsettled', False))
        self.assertNotIn('Nothing was restarted', str(failure))
        self.assertEqual((final['phase'], final['journal_before']), ('restarting', 'b' * 32))
        self.assertEqual(journal['phase'], 'stopping')
        self.assertIsNone(readback)
        self.assertEqual(calls, [])

    def test_expiry_before_recording_a_pause_intent_keeps_the_earlier_hold(self):
        self.orca.automation('a', True)
        self.run_step('drain')
        old_op, new_op = 'op-aaaaaaaaaaaa', 'op-bbbbbbbbbbbb'
        self.store.ops[old_op]['state'] = 'succeeded'
        earlier_hold = copy.deepcopy(self.store.ops[old_op]['hold'])
        self.store.ops[new_op] = dict(id=new_op, capability='dev.orca.maintain', state='running')
        self.orca.automation('b', True)
        self.orca.calls.clear()
        adoptable = om.adoptable

        def expire_at_hold_inventory(*args):
            adoption = adoptable(*args)
            self.clock.sleep(60)
            return adoption

        with patch.object(om, 'adoptable', side_effect=expire_at_hold_inventory), self.assertRaises(ex.StepError) as error:
            om.maintain_step(dict(step('update', wait_minutes=1), op=new_op), read=self.orca, store=self.store,
                             sleep=self.clock.sleep, clock=self.clock)
        self.assertEqual((error.exception.code, error.exception.definite), ('blocked', True))
        self.assertIn('Nothing was paused or restarted', str(error.exception))
        self.assertNotIn('hold', self.store.ops[new_op])
        self.assertEqual(self.store.ops[old_op]['hold'], earlier_hold)
        self.assertFalse(self.orca.automations['a']['enabled'])
        self.assertTrue(self.orca.automations['b']['enabled'])
        self.assertFalse(any(call[:2] == ('automations', 'edit') for call in self.orca.calls))

    def test_expired_update_busy_retry_does_not_census_or_stage_again(self):
        self.orca.terminal('t1')
        self.orca.automation('a', True)
        attempts = []
        reads = []

        def read(*words):
            if words[:2] == ('terminal', 'list'):
                reads.append(self.clock())
            return self.orca(*words)

        def update(_target, gate):
            attempts.append(self.clock())
            self.orca.busy.add('t1')
            try:
                gate()
            finally:
                self.orca.busy.clear()
                self.clock.sleep(60)

        with patch.object(om, 'update', side_effect=update), self.assertRaises(ex.StepError) as failure:
            om.maintain_step(step('update', wait_minutes=1), read=read, store=self.store,
                             sleep=self.clock.sleep, clock=self.clock)
        self.assertEqual(attempts, [1000])
        self.assertEqual(reads, [1000, 1000])
        self.assertEqual(failure.exception.code, 'blocked')
        self.assertTrue(failure.exception.definite)
        self.assertIn('Nothing was restarted', str(failure.exception))
        self.assertTrue(self.orca.automations['a']['enabled'])

    def test_update_expiring_during_the_hold_gives_back_the_recorded_pause(self):
        self.orca.automation('a', True)
        self.orca.automation('b', True)

        def read(*words):
            reply = self.orca(*words)
            if words == ('automations', 'edit', 'a', '--disabled'):
                self.clock.sleep(60)
            return reply

        with patch.object(om, 'update') as update, self.assertRaises(ex.StepError) as failure:
            om.maintain_step(step('update', wait_minutes=1), read=read, store=self.store,
                             sleep=self.clock.sleep, clock=self.clock)
        self.assertEqual(failure.exception.code, 'blocked')
        self.assertTrue(failure.exception.definite)
        self.assertIn('Nothing was restarted', str(failure.exception))
        self.assertEqual([call[2:] for call in self.orca.calls if call[:2] == ('automations', 'edit')],
                         [('a', '--disabled'), ('a', '--enabled')])
        self.assertTrue(self.orca.automations['a']['enabled'])
        self.assertTrue(self.orca.automations['b']['enabled'])
        update.assert_not_called()

    def test_real_governed_staging_stops_rechecking_after_the_wait_deadline(self):
        self.orca.automation('a', True)
        probes = []
        current = {'version': 'v1.4.220', 'runtime': {'invocation_id': 'old'}}
        report = {'action': 'update', 'latest': {'version': 'v1.4.221'}, 'current': current}

        def check(_grant):
            probes.append(self.clock())
            self.clock.sleep(20)

        def prepare(*_args):
            for _ in range(8):
                u._effect_check(mutating=True)
            raise ValueError('fixture reached the end of staging')

        with (
            patch.object(u, 'governed_admin'),
            patch.object(u, 'lock', return_value=contextlib.nullcontext()),
            patch.object(u, 'plan', return_value=report),
            patch.object(u, 'select', return_value=report['latest']),
            patch.object(u, 'policy_snapshot', return_value={}),
            patch.object(u, 'health'),
            patch.object(u, 'profile_paths'),
            patch.object(u, 'retire_rolled_back'),
            patch.object(u, 'prepare', side_effect=prepare),
            patch.object(om_orca_window.LifecycleGrant, 'before_stop', autospec=True, side_effect=check),
            patch.object(om, '_version', return_value=current['version']),
            patch.object(u, 'stop') as stop,
            patch.object(u, 'rollback') as rollback,
            self.assertRaises(ex.StepError) as failure,
        ):
            self.run_step('update', wait_minutes=1)
        self.assertEqual(probes, [1000, 1020, 1040])
        self.assertEqual(failure.exception.code, 'blocked')
        self.assertTrue(failure.exception.definite)
        self.assertIn('Nothing was restarted', str(failure.exception))
        self.assertTrue(self.orca.automations['a']['enabled'])
        stop.assert_not_called()
        rollback.assert_not_called()

    def test_verified_requester_is_excluded_from_the_idle_census(self):
        import om_admin_callers as callers
        import om_admin_store as st

        director = 'term_requester'
        target = {'terminal': director, 'worktree': '/home/j3w1/dev/theme', 'run': 'run_director'}
        identity = {'incarnationId': 'requester-incarnation', 'executionHostId': 'local',
                    'agentIdentity': 'claude'}
        caller = {'role': 'director', 'target': target, 'identity': identity}
        instruction = step('update', wait_minutes=1)
        source = {'kind': 'monitor', 'by': callers.DIRECTOR_DUTY}
        self.store.ops[instruction['op']].update(
            args=instruction['args'], plan={'facts': instruction['facts']}, epoch=1, source=source,
            initiator={'kind': 'typed-caller', 'scope': st.digest(caller)},
            verified_caller={'schema': callers.SCHEMA, 'source': source, 'epoch': 1, 'caller': caller,
                             'authority': {'duty': callers.DIRECTOR_DUTY}})
        self.orca.terminal(director)
        self.orca.busy.add(director)
        results = []

        def read(*words):
            if words[:2] == ('terminal', 'show') and words[3] == director:
                return {'ok': True, 'result': {'terminal': dict(
                    identity, handle=director, worktreePath=target['worktree'], connected=True)}}
            if words[:2] == ('terminal', 'wait') and words[3] == director:
                self.fail('the verified requester must not receive an idle probe')
            return self.orca(*words)

        def update(_target, gate):
            gate()
            results.append(self.store.read('op-aaaaaaaaaaaa')['progress']['detail'])
            return {'action': 'update', 'previous': 'v1.4.220', 'version': 'v1.4.221'}

        with (patch.object(om, 'root_binding', side_effect=ROOT_BINDING), patch.object(om_admin, 'Admin') as admin,
              patch.object(om, 'update', side_effect=update)):
            om.maintain_step(instruction, read=read, store=self.store,
                             sleep=self.clock.sleep, clock=self.clock)
        admin.return_value.effect_binding.assert_called()
        self.assertIn('requesting Director excluded from the idle census', results[0])

    def test_other_agents_active_requester_workers_and_unknown_identity_still_hold_the_gate(self):
        requester = 'term_requester'
        identity = {'incarnationId': 'exact-incarnation', 'executionHostId': 'local', 'agentIdentity': 'claude'}
        caller = {'role': 'director', 'target': {'terminal': requester, 'worktree': '/home/j3w1/dev/theme'},
                  'identity': identity}
        self.orca.terminal(requester)
        self.orca.terminal('term_other_director')
        self.orca.terminal('term_worker')
        self.orca.workers = [{'agentTerminalHandle': 'term_worker', 'terminalState': 'active'}]
        self.orca.busy.update((requester, 'term_other_director'))

        def read(*words):
            if words[:2] == ('terminal', 'show') and words[3] == requester:
                return {'ok': True, 'result': {'terminal': dict(
                    identity, handle=requester, worktreePath=caller['target']['worktree'], connected=True)}}
            return self.orca(*words)

        inv = om.inventory(read, root_view=True, requester=caller)
        self.assertFalse(om.safe(inv))
        self.assertTrue(inv['requester_excluded'])
        self.assertTrue(any('active Orca worker resource' in item for item in inv['busy']))
        self.assertIn(('terminal', 'wait', '--terminal', 'term_other_director', '--for', 'tui-idle',
                       '--timeout-ms', str(om.TUI_IDLE_MS)), self.orca.calls)
        self.assertFalse(any(call[:4] == ('terminal', 'wait', '--terminal', requester)
                             for call in self.orca.calls))
        identity['incarnationId'] = 'replaced-incarnation'
        inv = om.inventory(read, root_view=True, requester={
            **caller, 'identity': dict(identity, incarnationId='exact-incarnation')})
        self.assertFalse(inv['complete'])
        self.assertTrue(any('requesting Director identity unverified' in item for item in inv['unknown']))
        identity['incarnationId'] = 'exact-incarnation'
        self.orca.workers = [{'agentTerminalHandle': requester, 'terminalState': 'active'}]
        inv = om.inventory(read, root_view=True, requester=caller)
        self.assertFalse(om.safe(inv))
        self.assertNotIn('requester_excluded', inv)
        self.assertTrue(any('active Orca worker resource' in item for item in inv['busy']))

    def test_the_gate_reads_again_at_the_stop_and_waits_when_work_arrives(self):
        self.orca.terminal('t1')
        self.orca.automation('a', True)
        attempts = []

        def restart(gate):
            attempts.append(1)
            if len(attempts) == 1:
                self.orca.busy.add('t1')                  # a turn starts at the last moment
                self.clock.sleep(1)
            gate()
            return {'action': 'restart', 'version': 'v1.4.219', 'before': 'a' * 32}
        with patch.object(om, 'restart', side_effect=restart):
            out = self.run_step('restart', on_tick=lambda: self.orca.busy.discard('t1'))
        self.assertEqual(len(attempts), 2)
        self.assertIn('Orca restarted on v1.4.219', out['verdict'])
        self.assertIn('new work is open again: auto a re-enabled', out['verdict'])
        self.assertIn('Orca reports 2 terminal(s)', out['verdict'])
        self.assertTrue(self.orca.automations['a']['enabled'])

    def test_an_update_ends_an_earlier_drain_hold_too(self):
        self.orca.automation('a', True)
        self.run_step('drain')
        self.store.ops['op-aaaaaaaaaaaa']['state'] = 'succeeded'
        self.store.ops['op-dddddddddddd'] = {'id': 'op-dddddddddddd', 'capability': 'dev.orca.maintain',
                                             'state': 'running', 'args': {}}
        with patch.object(om, 'update', side_effect=lambda target, gate: (gate(), {'action': 'update', 'previous': 'v1.4.219',
                                                                                     'version': 'v1.4.221', 'before': 'x'})[1]):
            out = om.maintain_step(dict(step('update'), op='op-dddddddddddd'), read=self.orca, store=self.store,
                                   sleep=self.clock.sleep, clock=self.clock)
        self.assertIn('Orca updated from v1.4.219 to v1.4.221', out['verdict'])
        self.assertIn('Running policy is current', out['verdict'])
        self.assertTrue(self.orca.automations['a']['enabled'], 'admission is restored after the maintenance')
        self.assertTrue(self.store.ops['op-aaaaaaaaaaaa']['hold'].get('released'))

    def test_update_failures_say_whether_the_previous_release_runs(self):
        self.orca.automation('a', True)
        for message, definite in (('Update failed; previous release restored and validated. Transaction evidence retained.', True),
                                  ('Update and rollback failed; protected transaction evidence retained.', False)):
            with self.subTest(definite=definite):
                self.orca.automations['a']['enabled'] = True

                def apply_governed(target, gate, message=message):
                    gate()
                    om._service.return_value = {'ActiveState': 'failed'}     # Orca was stopped for the update
                    raise ValueError(message)
                om._service.return_value = {'InvocationID': 'a' * 32, 'ActiveState': 'active'}
                with patch.object(u, 'apply_governed', side_effect=apply_governed), \
                        patch.object(om, '_version', return_value='v1.4.219'), self.assertRaises(ex.StepError) as e:
                    self.run_step('update')
                self.assertEqual((e.exception.code, e.exception.definite), ('update_failed', definite))
                self.assertTrue(self.orca.automations['a']['enabled'], 'the window ends: the pause comes back')

    def test_a_refusal_after_the_gate_that_restarted_nothing_is_definite(self):
        # Review (lifecycle M4): activate_now refusing before systemctl restart must not strand the orca lock.
        self.orca.automation('a', True)
        def restart(gate):
            gate()
            raise ex.StepError('restart_failed', 'Orca did not come back as a ready invocation: policy blocked')
        with patch.object(om, 'restart', side_effect=restart), self.assertRaises(ex.StepError) as e:
            self.run_step('restart')
        self.assertTrue(e.exception.definite)
        self.assertIn('Nothing was restarted', str(e.exception))
        def restarted(gate):
            gate()
            om._service.return_value = {'InvocationID': 'b' * 32, 'ActiveState': 'active'}
            raise ex.StepError('restart_failed', 'Orca did not come back as a ready invocation: no readiness')
        with patch.object(om, 'restart', side_effect=restarted), self.assertRaises(ex.StepError) as e:
            self.run_step('restart')
        self.assertFalse(e.exception.definite, 'Orca restarted: its readback decides')
        om._service.return_value = {'InvocationID': 'a' * 32, 'ActiveState': 'active'}

    def test_an_update_to_the_installed_release_changes_nothing(self):
        # Review: it paused automations and waited up to 30 minutes for a no-op.
        self.orca.automation('a', True)
        self.orca.terminal('t1')
        self.orca.busy.add('t1')
        with patch.object(om, 'already', return_value='v1.4.221'):
            out = self.run_step('update')
        self.assertIn('already at v1.4.221', out['verdict'])
        self.assertEqual(self.dispatched, [])
        self.assertTrue(self.orca.automations['a']['enabled'])

    def test_a_failed_restart_keeps_an_adopted_drain_held(self):
        self.orca.automation('a', True)
        self.run_step('drain')
        self.store.ops['op-aaaaaaaaaaaa']['state'] = 'succeeded'
        self.store.ops['op-dddddddddddd'] = {'id': 'op-dddddddddddd', 'capability': 'dev.orca.maintain',
                                             'state': 'running', 'args': {}}
        with patch.object(om, 'restart', side_effect=OSError('lock busy')), self.assertRaises(ex.StepError) as e:
            om.maintain_step(dict(step('restart'), op='op-dddddddddddd'), read=self.orca, store=self.store,
                             sleep=self.clock.sleep, clock=self.clock)
        self.assertIn('The earlier drain stays held', str(e.exception))
        self.assertFalse(self.orca.automations['a']['enabled'])
        self.assertEqual([h['op'] for h in om.holds(self.store)], ['op-dddddddddddd'])
        # Review (delta N2): the failed operation's sweep must not give the drain back before its end.
        self.store.ops['op-dddddddddddd']['state'] = 'failed'
        reported=om.sweep(self.store, self.orca, now=self.clock.now + 60)
        self.assertTrue(all(row.get('manual') for row in reported))
        self.assertFalse(self.orca.automations['a']['enabled'])
        self.assertEqual(len(om.sweep(self.store, self.orca, now=self.clock.now + 3601)), 1, 'its end is reported')
        self.assertFalse(self.orca.automations['a']['enabled'])

    def test_a_failed_reenable_after_a_successful_restart_is_reported_by_the_sweep(self):
        # A10 cut: a deferred actor reports, while a fresh resume owns release.
        self.orca.automation('a', True)
        real = self.orca.__call__
        down = {'on': True}
        flaky = lambda *words: ({'ok': False, 'code': 'orca_unavailable', 'message': 'settling'}
                                if down['on'] and words[:2] == ('automations', 'show') else real(*words))
        with patch.object(om, 'restart', side_effect=lambda gate: (gate(), {'action': 'restart', 'version': 'v1',
                                                                              'before': 'x'})[1]):
            out = om.maintain_step(step('restart'), read=flaky, store=self.store, sleep=self.clock.sleep, clock=self.clock)
        self.assertIn('still paused (ask the Director for a freshly authorized resume): auto a', out['verdict'])
        self.store.ops['op-aaaaaaaaaaaa']['state'] = 'succeeded'
        down['on'] = False
        self.assertEqual(len(om.sweep(self.store, self.orca, now=self.clock.now + 60)), 1)
        self.assertFalse(self.orca.automations['a']['enabled'])

    def test_an_adoption_marks_the_earlier_hold_only_after_recording_its_own(self):
        # Review (delta N11): a failed record must leave the earlier drain's hold in place.
        self.orca.automation('a', True)
        self.run_step('drain')
        self.store.ops['op-aaaaaaaaaaaa']['state'] = 'succeeded'
        self.store.ops['op-dddddddddddd'] = {'id': 'op-dddddddddddd', 'capability': 'dev.orca.maintain',
                                             'state': 'running', 'args': {}}
        real = self.store.update
        def refuse(op_id, mutate):
            if op_id == 'op-dddddddddddd':
                raise om_admin.st.StoreError('disk full')
            return real(op_id, mutate)
        with patch.object(self.store, 'update', side_effect=refuse), self.assertRaises(ex.StepError):
            om.maintain_step(dict(step('restart'), op='op-dddddddddddd'), read=self.orca, store=self.store,
                             sleep=self.clock.sleep, clock=self.clock)
        self.assertNotIn('released', self.store.ops['op-aaaaaaaaaaaa']['hold'])
        self.assertEqual([h['op'] for h in om.holds(self.store)], ['op-aaaaaaaaaaaa'])

    def test_an_older_target_is_refused_before_anything_is_paused(self):
        # Review (delta N13): a downgrade waited up to wait_minutes before the updater refused it.
        self.orca.automation('a', True)
        om.already.side_effect = ex.StepError('downgrade', 'older; nothing paused', definite=True)
        with self.assertRaises(ex.StepError) as e:
            self.run_step('update', target='reviewed')
        om.already.side_effect = None
        self.assertEqual(e.exception.code, 'downgrade')
        self.assertEqual(self.dispatched, [])
        self.assertTrue(self.orca.automations['a']['enabled'])
        with patch.object(u, 'select', return_value={'version': 'v1.4.219'}), \
                patch.object(om, '_version', return_value='v1.4.221'), self.assertRaises(ex.StepError) as e:
            ALREADY('reviewed')
        self.assertIn('older than the installed v1.4.221', str(e.exception))

    def test_a_stopped_orca_has_nothing_busy_and_is_recovered_then_updated(self):
        # 2026-10-06 live: a failed update left Orca down (rollback-failed). The gate read an unreachable Orca as
        # busy and would have waited forever; a stopped Orca has nothing running in it.
        inv = om.inventory(self.orca, store=self.store, down=True)
        self.assertTrue(om.safe(inv))
        self.assertEqual(om.describe(inv), 'Orca is not running, so nothing in it is busy.')
        self.store.ops['op-bbbbbbbbbbbb'] = {'id': 'op-bbbbbbbbbbbb', 'capability': 'pod.objective.start',
                                             'state': 'running', 'args': {'project': 'demo-radio'}}
        self.assertFalse(om.safe(om.inventory(self.orca, store=self.store, down=True)), 'a Pod start CE runs still counts')
        del self.store.ops['op-bbbbbbbbbbbb']
        self.orca.automation('a', True)
        down = iter([True, True])
        interrupted = iter([True, True, False, False, False])
        events = []
        def recover(gate):
            gate()
            events.append('recovered')
            return {'action': 'rolled-back'}
        def update(target, gate):
            gate()
            events.append('updated, automation a ' + ('paused' if not self.orca.automations['a']['enabled'] else 'ON'))
            return {'action': 'update', 'previous': 'v1.4.219', 'version': 'v1.4.221', 'before': 'x'}
        with patch.object(om, 'not_running', side_effect=lambda: next(down, False)), \
                patch.object(om, 'interrupted', side_effect=lambda: next(interrupted, False)), \
                patch.object(u, 'recover_governed', side_effect=recover), patch.object(om, 'update', side_effect=update), \
                patch.object(om, '_version', return_value='v1.4.219'):
            out = self.run_step('update')
        self.assertEqual(events, ['recovered', 'updated, automation a paused'])
        self.assertIn('rolled back first. Orca updated from v1.4.219 to v1.4.221', out['verdict'])
        self.assertTrue(self.orca.automations['a']['enabled'], 'reopened after the update')

    def test_a_recovery_before_a_blocked_update_is_told(self):
        # Review (delta N12): the rollback restart was hidden behind a plain "blocked".
        self.orca.terminal('t1')
        states = iter([True, True, False, False, False, False])
        def recover(gate):
            gate()
            self.orca.busy.add('t1')              # a turn starts right after the recovery restart
            return {'action': 'rolled-back'}
        with patch.object(om, 'interrupted', side_effect=lambda: next(states, False)), \
                patch.object(u, 'recover_governed', side_effect=recover), \
                patch.object(om, '_version', return_value='v1.4.219'), self.assertRaises(ex.StepError) as e:
            self.run_step('update', wait_minutes=1)
        self.assertIn('An interrupted earlier update was rolled back first, so Orca restarted on v1.4.219; the '
                      'requested update did not run', str(e.exception))

    def test_a_recovery_then_an_update_failing_in_staging_is_a_definite_failure(self):
        # 2026-10-06 live: the recovery restarted Orca on v1.4.219, then staging v1.4.221 refused ("Target release
        # directory already exists") before anything stopped. CE settled it unknown although Orca was untouched.
        states = iter([True, True, False, False, False, False])
        def recover(gate):
            gate()
            om._service.return_value = {'InvocationID': 'b' * 32, 'ActiveState': 'active'}   # restarted on v1.4.219
            return {'action': 'rolled-back'}
        with patch.object(om, 'interrupted', side_effect=lambda: next(states, False)), \
                patch.object(u, 'recover_governed', side_effect=recover), \
                patch.object(u, 'apply_governed', side_effect=ValueError('Target release directory already exists; '
                                                                          'inspect it, never overwrite it.')), \
                patch.object(om, '_version', return_value='v1.4.219'), self.assertRaises(ex.StepError) as e:
            self.run_step('update')
        self.assertEqual((e.exception.code, e.exception.definite), ('update_failed', True))
        self.assertIn('rolled back first, so Orca restarted on v1.4.219; the requested update did not run',
                      str(e.exception))

    def test_anything_failing_before_the_stop_is_a_definite_failure(self):
        with patch.object(u, 'apply_governed', side_effect=ValueError('Latest stable discovery failed')), \
                patch.object(om, '_version', return_value='v1.4.219'), self.assertRaises(ex.StepError) as e:
            self.run_step('update')
        self.assertTrue(e.exception.definite)
        with patch.object(om, 'restart', side_effect=OSError('lock busy')), self.assertRaises(ex.StepError) as e:
            self.run_step('restart')
        self.assertEqual((e.exception.code, e.exception.definite), ('failed', True))

    def test_an_interrupted_update_is_recovered_through_the_same_gate_then_the_update_runs(self):
        states = iter([True, True, False, False, False])
        with patch.object(om, 'interrupted', side_effect=lambda: next(states, False)), \
                patch.object(u, 'recover_governed', side_effect=lambda gate: (gate(), {'action': 'rolled-back'})[1]), \
                patch.object(om, 'update', side_effect=lambda target, gate: (gate(), {'action': 'update', 'previous': 'v1.4.219',
                                                                                     'version': 'v1.4.221', 'before': 'x'})[1]), \
                patch.object(om, '_version', return_value='v1.4.219'):
            out = self.run_step('update')
        self.assertIn('An interrupted earlier update was rolled back first. Orca updated from v1.4.219 to v1.4.221',
                      out['verdict'])
        self.assertIn('readiness, IPC and listener checks passed', out['verdict'], 'never lower-cased')


    def test_governed_update_reuses_the_vendor_transfer_from_preflight_through_staging(self):
        payload = b'vendor AppImage'
        target = 'v1.4.263'
        current = {'version': 'v1.4.261', 'runtime': {'invocation_id': 'old'}}
        for name in ('governed_admin', 'policy_snapshot', 'health', 'profile_paths', 'retire_rolled_back'):
            self.stack.enter_context(patch.object(u, name))
        self.stack.enter_context(patch.object(om_orca_window, 'lifecycle_check'))

        def response(url, *, image_timing=None):
            if url == u.API:
                raise OSError('offline fixture')
            self.assertEqual(url, u.VENDOR)
            return io.BytesIO(payload)

        with tempfile.TemporaryDirectory(prefix='om-orca-input-', dir='/var/tmp') as directory:
            root = pathlib.Path(directory)
            templates = root / 'templates'
            templates.mkdir()
            (templates / 'toolchain.json').write_text(json.dumps({
                'orca': target, 'orca_size': len(payload), 'orca_sha256': hashlib.sha256(payload).hexdigest(),
            }))
            staged = root / 'image'

            def prepare(selected, transaction_id):
                u.download(selected, staged)
                self.assertTrue(staged.samefile(probe.call_args.args[0]))
                raise ValueError('mock staging complete')

            with (
                patch.object(om, 'already', side_effect=ALREADY),
                patch.object(om, '_version', return_value=current['version']),
                patch.object(u, '__file__', str(root / 'lib' / 'om_orca_update.py')),
                patch.object(u, 'lock', return_value=contextlib.nullcontext()),
                patch.object(u, 'installed', return_value=current),
                patch.object(u, 'public_state', return_value=None),
                patch.object(u, 'observed_versions', return_value={}),
                patch.object(u, 'response', side_effect=response) as request,
                patch.object(u, 'require_unsquashfs'),
                patch.object(u, 'appimage_version', return_value=target) as probe,
                patch.object(u, 'digest_file', wraps=u.digest_file) as digest,
                patch.object(u, 'verify_pin', wraps=u.verify_pin) as verify_pin,
                patch.object(u, 'prepare', side_effect=prepare),
                patch.object(u, 'save') as save,
                patch.object(u, 'stop') as stop,
            ):
                with self.assertRaisesRegex(ex.StepError, 'mock staging complete') as failure:
                    self.run_step('update')
                self.assertTrue(failure.exception.definite)
                self.assertEqual(staged.read_bytes(), payload)
                self.assertEqual([call.args[0] for call in request.call_args_list], [u.API, u.VENDOR, u.API])
                self.assertEqual(verify_pin.call_count, 4)
                probe.assert_called_once()
                digest.assert_called_once_with(probe.call_args.args[0])
                self.assertFalse(probe.call_args.args[0].exists())
                save.assert_not_called()
                stop.assert_not_called()

    def test_private_prepare_does_not_bind_or_census_and_then_runs_one_real_pre_stop_gate(self):
        current = {'version': 'v1.4.261', 'runtime': {'invocation_id': 'old'}}
        selected = {'version': 'v1.4.263', 'url': 'https://github.com/fixture', 'size': 3,
                    'sha256': hashlib.sha256(b'abc').hexdigest()}
        real_prepare, real_apply = u.prepare, u.apply_governed
        events = []

        def extract(args, **kwargs):
            extracted = pathlib.Path(args[-2]) / 'squashfs-root'
            extracted.mkdir()
            (extracted / 'artifact').write_bytes(b'private release')

        def prepare(*args):
            before = (bind.call_count, census.call_count)
            self.assertEqual(events, [])
            result = real_prepare(*args)
            self.assertEqual((bind.call_count, census.call_count), before)
            full.assert_not_called()
            self.assertEqual((result / 'artifact').read_bytes(), b'private release')
            events.append('prepared')
            return result

        def apply(target, gate):
            real_check = gate.check

            def check():
                self.assertEqual(events, ['prepared'])
                before = (bind.call_count, census.call_count)
                real_check()
                self.assertGreater(bind.call_count, before[0])
                self.assertGreater(census.call_count, before[1])
                events.append('gate')

            gate.check = check
            return real_apply(target, gate)

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / 'releases').mkdir()
            with (
                patch.multiple(u, ROOT=root, STAGING=root / 'staging', LOCK=root / 'lock'),
                patch.multiple(u, governed_admin=Mock(), health=Mock(), profile_paths=Mock(), policy_snapshot=Mock()),
                patch.object(u, 'select', return_value=selected),
                patch.object(u, 'plan', return_value={'action': 'update', 'latest': selected, 'current': current}),
                patch.object(u, 'installed', return_value=None),  # refuse after the gate, before any effects
                patch.object(u, 'apply_governed', side_effect=apply),
                patch.object(u, 'prepare', side_effect=prepare),
                patch.object(u, 'response', return_value=io.BytesIO(b'abc')),
                patch.object(u, 'validate_release'),
                patch.object(u, '_run_checked', side_effect=extract),
                patch.object(u, 'as_owner', side_effect=lambda args: args),
                patch.object(u, 'uidgid', return_value=(os.getuid(), os.getgid())),
                patch.object(u.os, 'chown'),
                patch.object(om, 'root_binding') as bind,
                patch.object(om, 'inventory', wraps=om.inventory) as census,
                patch.object(om_orca_window.LifecycleGrant, 'before_stop') as full,
                patch.object(u, 'stop') as stop,
                self.assertRaisesRegex(ex.StepError, 'Installed/runtime state changed during staging'),
            ):
                self.run_step('update')
            self.assertEqual(events, ['prepared', 'gate'])
            full.assert_not_called()
            stop.assert_not_called()

    def test_governed_update_observes_cancellation_before_inspecting_the_download(self):
        self.orca.automation('a', True)
        reads = []
        written = []
        op = self.store.ops['op-aaaaaaaaaaaa']
        stream_image = u.stream_image

        def record_partial(source, dest, *args, **kwargs):
            try:
                return stream_image(source, dest, *args, **kwargs)
            finally:
                written.append(dest.stat().st_size)

        class CancelledImage(io.BytesIO):
            def read(source, size=-1):
                reads.append(size)
                if len(reads) == 2:
                    op['state'] = 'cancel-requested'
                return super().read(size)

        source = CancelledImage(b'x' * (2 * 1024**2 + 1))
        with (
            patch.object(om, 'already', side_effect=ALREADY),
            patch.object(u, 'response', side_effect=[OSError('offline fixture'), source]),
            patch.object(u, 'time', Mock(monotonic=lambda: 0.25 * len(reads))),
            patch.object(u, 'stream_image', side_effect=record_partial),
            patch.object(u, 'require_unsquashfs'),
            patch.object(u, 'appimage_version') as probe,
            patch.object(om, 'update') as update,
        ):
            with self.assertRaises(ex.StepError) as failure:
                self.run_step('update')
        self.assertEqual(failure.exception.code, 'cancelled')
        self.assertEqual(len(reads), 4)
        self.assertEqual(written, [2 * 1024**2 + 1])
        self.assertEqual(self.dispatched, [])
        self.assertTrue(self.orca.automations['a']['enabled'])
        probe.assert_not_called()
        self.assertTrue(source.closed)
        update.assert_not_called()

    def test_governed_vendor_observation_checks_durable_fences_before_inspection(self):
        import om_hold as stage_d

        op = self.store.ops['op-aaaaaaaaaaaa']
        hold = stage_d.HOLD_ROOT / 'var/lib/om-hold/hold'
        payload = b'a' * 1024**2 + b'b'
        selected = {'url': u.VENDOR, 'version': 'v1.4.263', 'size': len(payload),
                    'sha256': hashlib.sha256(payload).hexdigest()}
        for fence in ('cancelled', 'epoch', 'stage_d_hold', 'blocked'):
            with self.subTest(fence=fence), tempfile.TemporaryDirectory() as directory:
                reads = []

                class StagingImage(io.BytesIO):
                    def read(source, size=-1):
                        reads.append(size)
                        if len(reads) == 2:
                            if fence == 'cancelled':
                                op['cancel'] = {'reason': 'withdrawn'}
                            elif fence == 'epoch':
                                self.store.epoch += 1
                            elif fence == 'stage_d_hold':
                                hold.write_text('hold')
                            else:
                                self.clock.sleep(60)
                        return super().read(size)

                dest = pathlib.Path(directory) / 'staged'
                try:
                    with (
                        patch.object(om, 'update', side_effect=lambda *_: u.download(selected, dest)),
                        patch.object(u, 'response', return_value=StagingImage(payload)),
                        patch.object(u, 'require_unsquashfs'),
                        patch.object(u, 'appimage_version') as probe,
                        patch.object(u, 'time', Mock(monotonic=lambda: 0.25 * len(reads))),
                        patch.object(u, '_effect_check') as full_check,
                    ):
                        with self.assertRaises(ex.StepError) as failure:
                            self.run_step('update', wait_minutes=1)
                    self.assertEqual(failure.exception.code, fence)
                    self.assertEqual(len(reads), 3)
                    self.assertFalse(dest.exists())
                    probe.assert_not_called()
                    full_check.assert_not_called()
                finally:
                    op.pop('cancel', None)
                    self.store.epoch = 1
                    hold.unlink(missing_ok=True)

    def test_vendor_can_confirm_the_current_release_after_recovery(self):
        target = 'v1.4.263'
        prior = iter([True, True])

        def recover(gate):
            gate()
            return {'action': 'rolled-back', 'version': target}

        def lifecycle_check(*, mutating=False):
            if mutating:
                raise ValueError('lifecycle_effect_scope_missing')

        def response(url, *, image_timing=None):
            if url != u.VENDOR:
                raise OSError('offline fixture')
            return io.BytesIO(b'vendor AppImage')

        def plan(*, allow_pending, selected):
            return {'action': 'current', 'current': {'version': selected['version']}}

        with patch.object(om, 'interrupted', side_effect=lambda: next(prior, False)), \
             patch.object(om, '_version', return_value=target), patch.object(u, 'recover_governed', side_effect=recover), \
             patch.object(u, 'governed_admin'), patch.object(u, 'lock', return_value=contextlib.nullcontext()), \
             patch.object(om_orca_window, 'lifecycle_check', side_effect=lifecycle_check), \
             patch.object(u, 'response', side_effect=response) as request, patch.object(u, 'require_unsquashfs'), \
             patch.object(u, 'appimage_version', return_value=target), patch.object(u, 'verify_pin') as verify_pin, \
             patch.object(u, 'plan', side_effect=plan), patch.object(u, 'health'), patch.object(u, 'prepare') as prepare:
            out = self.run_step('update')
        self.assertEqual(out['native']['action'], 'current')
        self.assertTrue(out['native']['recovered_first'])
        self.assertEqual([call.args[0] for call in request.call_args_list], [u.API, u.VENDOR])
        verify_pin.assert_called_once()
        prepare.assert_not_called()


class ReadbackAndSweepTests(Harness):
    def op(self, action, phase, before=None, journal_before=None, own=None):
        # own: this operation's sealed lifecycle grant (crossed at the stop of `own`'s invocation, pinning its journal),
        # as production records it in orca_lifecycle; readback proves success only from these facts (A12-16/A12-17).
        op = {'id': 'op-aaaaaaaaaaaa', 'plan': {'facts': {'action': action}},
              'progress': {'phase': phase, 'before': before, 'journal_before': journal_before}}
        if own:
            op['orca_lifecycle'] = dict(ReadbackOwnershipTests.own(own[1], own[0]),
                                        admission=om_orca_window._lifecycle_admission(op))
        return op

    def test_readback_never_guesses_success(self):
        import om_orca
        ready = patch.object(om_orca, 'latest_ready', return_value={'runtimeId': 'r'})
        with ready, patch.object(u, 'read_journal', return_value={'id': 'new', 'phase': 'accepted'}):
            self.assertEqual(om.readback(self.op('restart', 'waiting')), 'failed')
            self.assertEqual(om.readback(self.op('update', 'accepted', before='b' * 32, journal_before='old',
                                                 own=('b' * 32, 'new'))), 'succeeded')
            self.assertIsNone(om.readback(self.op('update', 'accepted', before='a' * 32, journal_before='old',
                                                  own=('a' * 32, 'new'))))
        with ready, patch.object(u, 'read_journal', return_value={'id': 'new', 'phase': 'rolled-back'}):
            self.assertEqual(om.readback(self.op('update', 'restarting', before='b' * 32, journal_before='old',
                                                 own=('b' * 32, 'new'))), 'failed')
        with patch.object(om, '_service', return_value={'ActiveState': 'failed'}):
            self.assertIsNone(om.readback(self.op('update', 'restarting')), 'Orca down: a person looks')
        self.assertEqual(om.readback(self.op('drain', 'held')), 'succeeded')
        self.assertEqual(om.readback(self.op('drain', 'waiting')), 'failed')
        self.assertEqual(om.readback(self.op('resume', 'resumed')), 'succeeded')

    def test_readback_uses_only_this_operations_facts(self):
        # Review (lifecycle M3): an old rolled-back journal, and a restart that is not ready, prove nothing.
        import om_orca
        stale = patch.object(u, 'read_journal', return_value={'id': 'last-week', 'phase': 'rolled-back'})
        with stale, patch.object(om_orca, 'latest_ready', return_value={'runtimeId': 'r'}):
            self.assertEqual(om.readback(self.op('restart', 'accepted', before='b' * 32, journal_before='last-week',
                                                 own=('b' * 32, None))),
                             'succeeded')
            self.assertEqual(om.readback(self.op('restart', 'restarting', before='a' * 32, journal_before='last-week')),
                             'failed', 'the same invocation runs: nothing restarted')
        with stale, patch.object(om_orca, 'latest_ready', side_effect=ValueError('No readiness record')):
            self.assertIsNone(om.readback(self.op('restart', 'accepted', before='b' * 32, journal_before='last-week',
                                                  own=('b' * 32, None))))

    def test_the_sweep_reports_ended_or_expired_holds_without_reopening(self):
        self.orca.automation('a', False)
        hold = {'paused': [{'id': 'a', 'name': 'auto a', 'updatedAt': 't0'}]}
        self.store.ops = {
            'op-running0000': {'id': 'op-running0000', 'capability': 'dev.orca.maintain', 'state': 'running',
                               'hold': dict(hold, until=None)},
            'op-heldfuture0': {'id': 'op-heldfuture0', 'capability': 'dev.orca.maintain', 'state': 'succeeded',
                               'hold': dict(hold, until=5000)}}
        reported=om.sweep(self.store, self.orca, now=1000)
        self.assertEqual([row['op'] for row in reported],['op-heldfuture0'])
        self.assertFalse(self.orca.automations['a']['enabled'])
        self.assertEqual(len(om.sweep(self.store, self.orca, now=6000)), 1, 'the hold ran out')
        self.store.ops['op-unknown0000'] = {'id': 'op-unknown0000', 'capability': 'dev.orca.maintain',
                                            'state': 'unknown', 'hold': dict(hold, until=None)}
        released = om.sweep(self.store, self.orca, now=1000)
        self.assertEqual([r['op'] for r in released], ['op-heldfuture0','op-unknown0000'],
                         'ended operations are reported, never reopened')
        self.assertFalse(self.orca.automations['a']['enabled'])


class DeferredSweepCutTests(Harness):
    def held(self, *, capability='dev.orca.maintain', state='succeeded', until=1):
        self.orca.automation('a', False)
        self.store.ops['op-bbbbbbbbbbbb'] = {
            'id':'op-bbbbbbbbbbbb', 'capability':capability, 'state':state,
            'epoch':1, 'source':{'kind':'chat','reference':'original'}, 'cancel':None,
            'hold':{'paused':[{'id':'a','name':'auto a','updatedAt':'t0'}], 'until':until}}
        return self.store.ops['op-bbbbbbbbbbbb']

    def test_expired_or_terminal_maintenance_hold_is_reported_but_never_reopened(self):
        for state in ('succeeded','failed','unknown','cancelled','running'):
            with self.subTest(state=state):
                self.setUp()
                self.held(state=state)
                om.sweep(self.store, self.orca, now=1000)
                self.assertFalse(self.orca.automations['a']['enabled'])
                self.assertFalse(any(call[:2]==('automations','edit') for call in self.orca.calls))
                held=om.holds(self.store)
                self.assertEqual([row['op'] for row in held],['op-bbbbbbbbbbbb'])
                self.assertTrue(held[0].get('manual'), 'held automation must have the supported fresh-release instruction')

    def test_explicit_fresh_resume_still_releases_maintenance_holds(self):
        self.held(state='failed')
        self.store.ops['op-bbbbbbbbbbbb']['cancel']={'by':'old owner'}
        self.run_step('resume')
        self.assertTrue(self.orca.automations['a']['enabled'])
        self.assertEqual(om.holds(self.store),[])

    def test_non_maintenance_record_keeps_its_existing_ignored_behavior(self):
        before=self.held(capability='unrelated.drain')
        import copy
        saved=copy.deepcopy(before)
        self.assertEqual(om.sweep(self.store,self.orca,now=1000),[])
        self.assertFalse(self.orca.automations['a']['enabled'])
        self.assertEqual(self.store.ops['op-bbbbbbbbbbbb'],saved)

    def test_deferred_sweep_actor_has_no_automation_reopen_effect(self):
        # Independent native-effect invariant over settled/open/revoked records;
        # the actor executes the real sweep, never a simulated guard verdict.
        for state in ('succeeded','failed','unknown','running'):
            for until in (None,1,5000):
                for changed in ('none','cancel','epoch','source'):
                    with self.subTest(state=state,until=until,changed=changed):
                        self.setUp()
                        row=self.held(state=state,until=until)
                        if changed=='cancel':row['cancel']={'by':'owner'}
                        elif changed=='epoch':row['epoch']=0
                        elif changed=='source':row['source']={'kind':'withdrawn'}
                        om.sweep(self.store,self.orca,now=1000)
                        self.assertFalse(self.orca.automations['a']['enabled'])
                        self.assertFalse(any(call[:2]==('automations','edit') for call in self.orca.calls))


class PlanTests(Harness):
    def test_the_plan_binds_only_what_was_asked_and_the_notice_says_what_runs(self):
        self.orca.terminal('t1')
        self.orca.busy.add('t1')
        self.orca.terminal('t2')
        with patch.object(om, 'broker_reader', return_value=self.orca):
            facts = om.plan({'action': 'update'}, {'store': self.store})
        notice = facts.pop('notice')
        self.assertEqual(facts, {'action': 'update', 'target': 'latest'})
        for part in ('Orca has 2 terminals', '1 busy', 'a turn is running', '1 idle', 'No action needed from you'):
            self.assertIn(part, notice)
        self.orca.busy.clear()                      # the notice changes, the bound plan does not
        with patch.object(om, 'broker_reader', return_value=self.orca):
            again = om.plan({'action': 'update'}, {'store': self.store})
        again.pop('notice')
        self.assertEqual(again, facts)

    def test_resume_without_a_hold_is_planned_as_a_plain_no_op(self):
        facts = om.plan({'action': 'resume'}, {'store': self.store})
        self.assertEqual(facts, {'action': 'resume', 'notice': 'Nothing is held by OS; new Orca work is already open.'})

    def test_restart_and_update_notices_describe_the_drain_and_manual_holds(self):
        with patch.object(om, 'broker_reader', return_value=self.orca):
            for action in ('restart', 'update'):
                with self.subTest(action=action):
                    notice = om.plan({'action': action}, {'store': self.store})['notice']
                    self.assertIn('only after a complete, idle inventory', notice)
                    self.assertIn('come back by themselves once Orca runs again', notice)
                    self.assertNotIn('return automatically', notice)

    def test_a_replan_does_not_probe_orca_again(self):
        with patch.object(om, 'broker_reader', side_effect=AssertionError('probed')):
            facts = om.plan({'action': 'restart'}, {'store': self.store, 'replan': True})
        self.assertEqual(facts['action'], 'restart')


class ExecutorTests(unittest.TestCase):
    def test_a_definite_failure_after_the_first_effect_is_failed_not_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            payload = json.dumps({'op': 'op-aaaaaaaaaaaa', 'n': 1, 'capability': 'dev.orca.maintain',
                                  'args': {'action': 'drain'}, 'facts': {'action': 'drain'}}).encode()

            def blocked(step, open_=None):
                ex.dispatch('orca:hold')
                raise ex.StepError('blocked', 'busy', definite=True)
            for raiser, outcome in ((blocked, 'failed'),
                                    (lambda step, open_=None: (ex.dispatch('orca:hold'), 1 / 0), 'unknown')):
                with self.subTest(outcome), patch.dict(os.environ, STATE_DIRECTORY=d), \
                        patch.object(ex, 'trusted_path'), patch.object(ex, 'credential', return_value=payload), \
                        patch.object(ex, 'steps', return_value={'dev.orca.maintain': (raiser, None)}), \
                        contextlib.redirect_stdout(io.StringIO()):
                    ex.main(['op-aaaaaaaaaaaa', '1'])
                    result = json.loads((pathlib.Path(d) / 'result.json').read_text())
                    self.assertEqual(result['outcome'], outcome)

    def test_the_row_records_its_own_dispatch(self):
        self.assertIn('dev.orca.maintain', ex.SELF_DISPATCH)


class RowTests(unittest.TestCase):
    def test_rows_locks_and_timeouts(self):
        maintain, status = caps.get('dev.orca.maintain'), caps.get('dev.orca.status')
        self.assertEqual((maintain.cls, maintain.profile, maintain.locks), ('D', 'root', ('orca',)))
        self.assertEqual((status.cls, status.profile), ('O', 'root'))
        self.assertIn('dev.orca.maintain', om_admin.TRANSACTION_ROWS)
        self.assertEqual(om_admin.cap_timeout(maintain, {'action': 'drain', 'wait_minutes': 60}), 3600 + 1800)
        self.assertEqual(om_admin.cap_timeout(status), 300)
        with self.assertRaises(caps.Invalid):
            caps.get('dev.orca.restart')


class GovernedUpdaterTests(unittest.TestCase):
    def test_only_a_om_root_operation_unit_qualifies(self):
        good = '0::/om.slice/om-gov.slice/om-govr-aaaaaaaaaaaa-1.service\n'
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / 'cgroup'
            for text, euid, ok in ((good, 0, True), (good, 1000, False),
                                   ('0::/om-workloads.slice/orca-serve.service\n', 0, False),
                                   ('0::/user.slice/user-1000.slice/session-3.scope\n', 0, False),
                                   ('0::/om.slice/om-gov.slice/om-govx-aaaaaaaaaaaa-1.service\n', 0, False)):
                with self.subTest(text=text, euid=euid):
                    path.write_text(text)
                    with patch.object(u, 'require_host'), patch.object(u.os, 'geteuid', return_value=euid):
                        if ok:
                            u.governed_admin(path)
                        else:
                            with self.assertRaises(ValueError):
                                u.governed_admin(path)

    def test_the_gate_replaces_the_word_and_a_refusal_leaves_no_staged_copy(self):
        current = {'version': 'v1.4.219', 'runtime': {'invocation_id': 'old'}, 'service': 'active'}
        latest = {'version': 'v1.4.221'}
        with tempfile.TemporaryDirectory() as d:
            staged = pathlib.Path(d) / '.update-x'
            staged.mkdir()
            stack = contextlib.ExitStack()
            with stack:
                for name in ('read_journal', 'health', 'policy_snapshot', 'save', 'stop', 'backup_profiles', 'promote',
                             'launchers', 'profile_paths'):
                    stack.enter_context(patch.object(u, name))
                u.read_journal.return_value = None
                u.launchers.return_value = {}
                stack.enter_context(patch.object(u, 'governed_admin'))
                stack.enter_context(patch.object(u, 'lock', side_effect=lambda *a: contextlib.nullcontext()))
                stack.enter_context(patch.object(u, 'plan', return_value={'action': 'update', 'current': current,
                                                                          'latest': latest}))
                stack.enter_context(patch.object(u, 'select', return_value=latest))
                stack.enter_context(patch.object(u, 'prepare', return_value=staged))
                confirm = stack.enter_context(patch.object(u, 'confirm'))
                gate = unittest.mock.Mock(side_effect=om.Busy('a turn started'))
                with self.assertRaises(om.Busy):
                    u.apply_governed('latest', gate)
                confirm.assert_not_called()
                gate.assert_called_once()
                self.assertFalse(staged.exists(), 'a refused stop leaves no staged release behind')
                u.stop.assert_not_called()
                u.policy_snapshot.assert_called_with(True)

    def test_an_unknown_profile_choice_refuses_before_anything_is_staged(self):
        # A12-08: the rollback backup's profile is chosen before staging, never guessed after the stop.
        current = {'version': 'v1.4.219', 'runtime': {'invocation_id': 'old'}, 'service': 'active'}
        latest = {'version': 'v1.4.221'}
        with contextlib.ExitStack() as stack:
            for name in ('read_journal', 'health', 'policy_snapshot', 'save', 'stop', 'backup_profiles', 'promote',
                         'launchers', 'retire_rolled_back', 'prepare', 'governed_admin', 'confirm'):
                stack.enter_context(patch.object(u, name))
            u.read_journal.return_value = None
            stack.enter_context(patch.object(u, 'lock', side_effect=lambda *a: contextlib.nullcontext()))
            stack.enter_context(patch.object(u, 'plan', return_value={'action': 'update', 'current': current,
                                                                      'latest': latest}))
            stack.enter_context(patch.object(u, 'select', return_value=latest))
            stack.enter_context(patch.object(u, 'profile_paths', side_effect=ValueError(
                'Refusing: CE cannot read the Orca profile index; name one explicitly with --profile.')))
            gate = unittest.mock.Mock()
            with self.assertRaisesRegex(ValueError, 'profile index'):
                u.apply_governed('latest', gate)
            u.retire_rolled_back.assert_not_called()
            u.prepare.assert_not_called()
            u.stop.assert_not_called()
            gate.assert_not_called()

    def test_the_reviewed_target_must_carry_the_pinned_digest(self):
        pins = json.loads((pathlib.Path(u.__file__).parents[1] / 'templates/toolchain.json').read_text())
        selected = {'version': pins['orca'], 'size': pins['orca_size'],
                    'url': 'https://github.com/stablyai/orca/releases/download/' + pins['orca'] + '/orca-linux.AppImage'}
        with patch.object(u, 'release_by_tag', return_value=dict(selected, sha256='f' * 64)):
            with self.assertRaisesRegex(ValueError, 'not the reviewed'):
                u.select('reviewed')
        with patch.object(u, 'release_by_tag', return_value=dict(selected, sha256=pins['orca_sha256'])):
            self.assertEqual(u.select('reviewed')['version'], pins['orca'])
        with self.assertRaises(ValueError):
            u.select('nightly')



class StatusLineTests(unittest.TestCase):
    def test_codex_host_worktree_footer_accepts_only_structured_continuations(self):
        import om_roles_thin as roles

        pane = dict(handle='term_codex', agentIdentity='codex')
        prompt, hints = '› Ask Codex to do anything', '← for agents · ? for shortcuts'
        prefix = 'GPT-6.3-Astra high · ~/.local/share/ce-dev-analysts · '

        def gap(*rows):
            return roles.composer_gap(dict(handle=pane['handle'], source='screen', limited=False,
                                           truncated=False, tail=[prompt, *rows, hints]), pane)

        for suffix in ('Analyst notes · orca/om-analyst · Context 34% used · weekly 83% left · 1.5M window · Tasks 1/3',
                       'main · 12% used · 5h 90% left · weekly 70% left · 258K window',
                       'Context 45% left · 200000 window', 'Seat recovery · 9% used', 'main', 'orca/om-analyst'):
            status = prefix + suffix
            with self.subTest(suffix=suffix):
                self.assertIsNone(gap(status))
            with self.subTest(wrapped=suffix):
                self.assertIsNone(gap(status[:-1], status[-1:]))
        for extra in ('draft', 'Press enter to select', 'select an option', 'Tasks 1/3 draft', '42% used · draft',
                      'Press enter to select · 42% used', 'select an option · main · Tasks 1/3'):
            with self.subTest(extra=extra):
                self.assertEqual(gap(prefix + extra), 'unsent_composer_text')
                self.assertEqual(gap(prefix, extra), 'unsent_composer_text')

    def test_orca_status_names_ces_hold_or_says_it_needs_sudo(self):
        import om_orca
        import om_admin_store
        with patch('os.geteuid', return_value=1000):
            self.assertIn('needs sudo', om_orca.maintenance_hold()['line'])
        hold = [{'op': 'op-0123456789ab', 'paused': ['a', 'b'], 'until': None, 'state': 'succeeded'}]
        with patch('os.geteuid', return_value=0), patch.object(om_admin_store, 'Store'), \
                patch.object(om, 'holds', return_value=hold):
            line = om_orca.maintenance_hold()['line']
        self.assertIn("Orca's scheduled automations are paused: op-0123456789ab paused 2 automation(s)", line)
        with patch('os.geteuid', return_value=0), patch.object(om_admin_store, 'Store'), \
                patch.object(om, 'holds', return_value=[]):
            self.assertIn('OS maintenance: none', om_orca.maintenance_hold()['line'])


# ---------- #322/#323 completion-12: unknown, unreadable or malformed state is never absence ----------

class ForegroundCensusTests(unittest.TestCase):
    """P1 (A12-07, A12-09/B12-14): only a positively vanished process is gone; an unread census is unknown."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = pathlib.Path(tmp.name)
        self.cgroup, self.proc = base / 'cg', base / 'proc'
        (self.cgroup / 'sub').mkdir(parents=True)
        (self.cgroup / 'cgroup.procs').write_text('10\n')
        (self.cgroup / 'sub' / 'cgroup.procs').write_text('12\n')
        for pid, line in ((10, stat_line(10, 'zsh', 10, 34816, 10)),
                          (12, stat_line(12, 'make', 12, 34817, 12, session=11))):
            (self.proc / str(pid)).mkdir(parents=True)
            (self.proc / str(pid) / 'stat').write_text(line)

    def census(self):
        return FOREGROUND_JOBS(self.cgroup, self.proc)

    def breakages(self):
        """Every way the census can be unreadable or malformed, as (name, context manager factory)."""
        sub, stat12 = self.cgroup / 'sub', self.proc / '12' / 'stat'

        def write(path, text):
            @contextlib.contextmanager
            def change():
                saved = path.read_text()
                path.write_text(text)
                try:
                    yield
                finally:
                    path.write_text(saved)
            return change

        def remove(path):
            @contextlib.contextmanager
            def change():
                saved = path.read_text()
                path.unlink()
                try:
                    yield
                finally:
                    path.write_text(saved)
            return change
        return [('stat EACCES', lambda: fail_path(stat12, EACCES)), ('stat EIO', lambda: fail_path(stat12, EIO)),
                ('stat without a command', write(stat12, '12 make S\n')),
                ('stat truncated', write(stat12, '12 (make) S 1\n')),
                ('subtree EACCES', lambda: fail_path(sub, EACCES)), ('subtree EIO', lambda: fail_path(sub, EIO)),
                ('procs EIO', lambda: fail_path(sub / 'cgroup.procs', EIO)),
                ('procs malformed', write(sub / 'cgroup.procs', '12\nnot-a-pid\n')),
                ('subgroup without procs', remove(sub / 'cgroup.procs'))]

    def test_a_readable_census_counts_jobs_and_a_vanished_process_is_gone(self):
        self.assertEqual(self.census(), {'jobs': ['make'], 'agents': 0})
        (self.proc / '12' / 'stat').unlink()
        (self.proc / '12').rmdir()
        self.assertEqual(self.census(), {'jobs': [], 'agents': 0}, 'a process that ended is positively gone')

    def test_an_unreadable_or_malformed_census_is_unknown_never_idle(self):
        for name, breakage in self.breakages():
            with self.subTest(name), breakage():
                self.assertIsNone(self.census())

    def test_a_process_name_that_is_not_utf8_is_still_read(self):
        (self.proc / '12' / 'stat').write_bytes(stat_line(12, 'XX', 12, 34817, 12, session=11).encode()
                                                .replace(b'XX', b'\xff\xfe'))
        self.assertEqual(len(self.census()['jobs']), 1)


class BusyGateUnknownTests(Harness):
    """P1 end to end: an unreadable census is BUSY at the stop gate, so Orca is never stopped."""

    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.object(om_orca_window, 'step', return_value=None))
        self.stack.enter_context(patch.object(om, 'verify', return_value={'server': 'PASS', 'policy': 'CURRENT',
                                                                          'terminals_after': 1, 'invocation_changed': True}))
        self.census = ForegroundCensusTests('test_a_readable_census_counts_jobs_and_a_vanished_process_is_gone')
        self.census.setUp()
        self.addCleanup(self.census.doCleanups)
        self.stack.enter_context(patch.object(om, 'foreground_jobs', lambda *a, **k: self.census.census()))
        self.orca.terminal('t1', agent=None)
        self.orca.automation('a', True)

    def test_an_unreadable_census_refuses_the_stop(self):
        for name, breakage in self.census.breakages():
            with self.subTest(name):
                self.orca.automations['a']['enabled'] = True
                restart = unittest.mock.Mock(return_value={'action': 'restart', 'version': 'v1', 'before': 'a' * 32})
                with breakage(), patch.object(om, 'restart', restart), self.assertRaises(ex.StepError) as e:
                    self.run_step('restart', wait_minutes=1)
                self.assertEqual(e.exception.code, 'blocked')
                self.assertTrue(e.exception.definite)
                self.assertIn('running commands in Orca terminals', str(e.exception))
                restart.assert_not_called()
                self.assertTrue(self.orca.automations['a']['enabled'], 'nothing stopped; the pause was given back')

    def test_the_gate_reads_again_at_the_stop_and_refuses_an_unknown_census_there(self):
        broken = contextlib.ExitStack()
        self.addCleanup(broken.close)
        def restart(gate):
            broken.enter_context(fail_path(self.census.proc / '12' / 'stat', EACCES))
            gate()
            raise AssertionError('the gate let an unknown census through to the stop')
        with patch.object(om, 'restart', side_effect=restart), self.assertRaises(ex.StepError) as e:
            self.run_step('restart', wait_minutes=1)
        # The gate raised Busy before the stop (the fixture's AssertionError would settle as 'failed'); the census
        # stays unknown, so the operation waits out its deadline and ends blocked, with nothing stopped.
        self.assertEqual(e.exception.code, 'blocked')

    def test_a_vanished_process_lets_the_restart_run(self):
        (self.census.proc / '12' / 'stat').unlink()
        restart = unittest.mock.Mock(side_effect=lambda gate: (gate(), {'action': 'restart', 'version': 'v1',
                                                                        'before': 'a' * 32})[1])
        with patch.object(om, 'restart', restart):
            out = self.run_step('restart', wait_minutes=1)
        restart.assert_called_once()
        self.assertIn('Orca restarted on v1', out['verdict'])


class DownProofTests(Harness):
    """A12-19: 'not running' needs a proved-empty process group; MainPID 0 alone proves nothing."""

    def inv(self, facts, processes=None):
        with patch.object(om, '_service', return_value=facts), \
                patch.object(om_orca_window, '_processes', return_value=processes):
            return om.inventory(self.orca, store=self.store)

    def test_only_a_proved_empty_group_is_down(self):
        for group, processes in (('', None), ('/system.slice/orca-serve.service', {})):
            with self.subTest(group=group):
                inv = self.inv({'ActiveState': 'failed', 'MainPID': '0', 'ControlGroup': group}, processes)
                self.assertTrue(inv.get('down'))
                self.assertTrue(om.safe(inv))

    def test_a_survivor_or_an_unreadable_group_is_never_down_or_idle(self):
        group = '/system.slice/orca-serve.service'
        for name, facts, processes in (
                ('survivor', {'ActiveState': 'inactive', 'MainPID': '0', 'ControlGroup': group}, {'77': 5}),
                ('unreadable', {'ActiveState': 'inactive', 'MainPID': '0', 'ControlGroup': group}, None),
                ('no group fact', {'ActiveState': 'failed', 'MainPID': '0'}, None)):
            with self.subTest(name):
                inv = self.inv(facts, processes)
                self.assertFalse(inv.get('down'))
                self.assertFalse(om.safe(inv))
                self.assertNotIn('nothing in it is busy', om.describe(inv))
                self.assertIn('could not be fully read', om.describe(inv))


class NativeRowTests(Harness):
    """A12-11/B12-15: a malformed or partial native list is unknown; nothing is silently dropped."""

    def read_with(self, key, result):
        def read(*words):
            if ' '.join(words[:2]) == key:
                return {'ok': True, 'result': result}
            return self.orca(*words)
        return read

    def test_malformed_or_partial_automation_lists_are_unknown(self):
        good = {'id': 'a', 'name': 'auto a', 'enabled': True, 'updatedAt': 1}
        cases = {'missing id': [good, {'name': 'b', 'enabled': True}],
                 'empty id': [good, {'id': '', 'name': 'b', 'enabled': True}],
                 'boolean id': [good, {'id': True, 'name': 'b', 'enabled': True}],
                 'enabled missing': [good, {'id': 'b', 'name': 'b'}],
                 'enabled text': [good, {'id': 'b', 'name': 'b', 'enabled': 'true'}],
                 'enabled number': [good, {'id': 'b', 'name': 'b', 'enabled': 1}],
                 'not a row': [good, 'b'],
                 'duplicate id': [good, dict(good, enabled=False)],
                 'name not text': [good, {'id': 'b', 'name': 5, 'enabled': False}],
                 'version boolean': [good, {'id': 'b', 'name': 'b', 'enabled': False, 'updatedAt': True}]}
        for name, rows in cases.items():
            with self.subTest(name):
                inv = om.inventory(self.read_with('automations list', {'automations': rows}), store=self.store)
                self.assertFalse(om.safe(inv))
                self.assertEqual(inv['automations'], [], 'a partly read list is not partly accepted')
                self.assertIn('Orca automations', ' '.join(inv['unknown']))
        for name, result in (('truncated', {'automations': [good], 'truncated': True}),
                             ('count beyond rows', {'automations': [good], 'totalCount': 2}),
                             ('count not a number', {'automations': [good], 'totalCount': '1'})):
            with self.subTest(name):
                self.assertFalse(om.safe(om.inventory(self.read_with('automations list', result), store=self.store)))

    def test_healthy_automation_lists_are_accepted(self):
        for rows in ([], [{'id': 'a', 'name': 'auto a', 'enabled': True, 'updatedAt': 1},
                          {'id': 7, 'name': 'seven', 'enabled': False}]):
            with self.subTest(rows=rows):
                inv = om.inventory(self.read_with('automations list', {'automations': rows, 'items': rows}),
                                   store=self.store)
                self.assertTrue(om.safe(inv))
                self.assertEqual([a['id'] for a in inv['automations']], [a['id'] for a in rows])

    def test_a_terminal_count_beyond_the_returned_rows_is_unknown(self):
        self.orca.terminal('t1')
        listing = self.orca('terminal', 'list')['result']
        for count in (2, '1', None):
            with self.subTest(count=count):
                inv = om.inventory(self.read_with('terminal list', dict(listing, totalCount=count)), store=self.store)
                self.assertEqual(om.safe(inv), count is None, 'an absent count is the existing contract')

    def test_a_malformed_automation_row_holds_the_restart(self):
        self.orca.automation('a', True)
        read = self.read_with('automations list', {'automations': [{'id': 'a', 'name': 'auto a', 'enabled': True},
                                                                   {'name': 'nameless', 'enabled': True}]})
        restart = unittest.mock.Mock()
        with patch.object(om, 'restart', restart), self.assertRaises(ex.StepError) as e:
            om.maintain_step(step('restart', wait_minutes=1), read=read, store=self.store, sleep=self.clock.sleep,
                             clock=self.clock)
        self.assertEqual(e.exception.code, 'blocked')
        restart.assert_not_called()
        self.assertFalse(any(c[:2] == ('automations', 'edit') for c in self.orca.calls), 'nothing paused blind')


class HoldRecordTests(Harness):
    """A12-02/B12-1, A12-03: a hold record is accepted only in its exact written shapes."""
    ROW = {'id': 'a', 'name': 'auto a', 'updatedAt': 't0'}

    def held(self, **hold):
        self.store.ops['op-bbbbbbbbbbbb'] = {'id': 'op-bbbbbbbbbbbb', 'capability': 'dev.orca.maintain',
                                             'state': 'failed', 'hold': dict({'paused': [self.ROW], 'until': 1}, **hold)}

    def test_only_a_positive_release_receipt_releases(self):
        for released in ({'by': 'resume', 'at': 1}, {'by': 'reopen', 'at': 1.5}, {'by': 'abort', 'at': 2},
                         {'by': 'adopted', 'at': 3, 'into': 'op-aaaaaaaaaaaa'}):
            with self.subTest(released=released):
                self.held(released=released)
                self.assertEqual(om.holds(self.store), [])
        for released in ('yes', True, 1, 0, False, '', [], {}, {'by': 'resume'}, {'at': 1}, {'by': '', 'at': 1},
                         {'by': 5, 'at': 1}, {'by': 'resume', 'at': 'x'}, {'by': 'resume', 'at': float('nan')},
                         {'by': 'resume', 'at': True}, {'by': 'resume', 'at': 10 ** 400},
                         {'by': 'adopted', 'at': 1}, {'by': 'adopted', 'at': 1, 'into': 'somewhere'},
                         {'by': 'garbage', 'at': 1}, {'by': 'fresh-resume', 'at': 1}, {'by': 'Resume', 'at': 1}):
            with self.subTest(released=released):
                self.held(released=released)
                with self.assertRaises(om.HoldsUnknown):
                    om.holds(self.store)

    def test_adopted_and_attempt_history_must_keep_their_written_shapes(self):
        for field, value in (('adopted', 'a'), ('adopted', [True]), ('adopted', [{'id': 'a'}]),
                             ('attempts', {}), ('attempts', [1]), ('attempts', 'x')):
            with self.subTest(field=field, value=value):
                self.held(**{field: value})
                with self.assertRaises(om.HoldsUnknown):
                    om.holds(self.store)
        self.held(adopted=['a', 7], attempts=[{'by': 'reopen', 'at': 1, 'enabled': [], 'left': [], 'failed': ['auto a']}])
        self.assertEqual([h['op'] for h in om.holds(self.store)], ['op-bbbbbbbbbbbb'])

    def test_a_malformed_saved_version_is_unknown_never_an_owner_edit(self):
        # B13-8: a saved mutation version must be a positive scalar version; only None (an intent) is allowed.
        for version in ({'bad': 1}, True, float('nan'), float('inf'), '', [1]):
            with self.subTest(version=version):
                self.held(paused=[dict(self.ROW, updatedAt=version)])
                with self.assertRaises(om.HoldsUnknown):
                    om.holds(self.store)
        for version in (None, 't0', 7, 1.5):
            with self.subTest(version=version):
                self.held(paused=[dict(self.ROW, updatedAt=version)])
                self.assertEqual(len(om.holds(self.store)), 1)

    def test_a_hold_without_its_paused_list_is_unknown_never_absent(self):
        # R3 (D13-A07/B14-7): every CE writer records 'paused'; an existing hold without it is unknown.
        for hold in ({}, {'until': 1}, {'released': {'by': 'resume', 'at': 1}}, {'paused': None}):
            with self.subTest(hold=hold):
                self.store.ops['op-bbbbbbbbbbbb'] = {'id': 'op-bbbbbbbbbbbb', 'capability': 'dev.orca.maintain',
                                                     'state': 'failed', 'hold': hold}
                with self.assertRaises(om.HoldsUnknown):
                    om.holds(self.store)
                self.assertTrue(om.retains(self.store.ops['op-bbbbbbbbbbbb']), 'kept: it may still own a pause')
        self.store.ops['op-bbbbbbbbbbbb']['hold'] = None
        self.assertEqual(om.holds(self.store), [], 'no hold at all is still a positive absence')

    def test_huge_or_non_finite_numbers_are_unknown_never_a_crash(self):
        for until in (10 ** 400, -(10 ** 400), float('inf'), float('nan'), True, '1'):
            with self.subTest(until=until):
                self.held(until=until)
                with self.assertRaises(om.HoldsUnknown):
                    om.holds(self.store)

    def test_any_inventory_failure_is_unknown(self):
        self.held()
        for error in (RecursionError('deep'), OverflowError('huge'), TypeError('shape'), KeyError('id'),
                      om_admin.st.StoreError('unreadable')):
            with self.subTest(error=type(error).__name__), patch.object(self.store, 'list', side_effect=error):
                with self.assertRaises(om.HoldsUnknown) as e:
                    om.holds(self.store)
                self.assertGreaterEqual(e.exception.count, 1)
                self.assertIsInstance(e.exception, om_orca_window.Unknown)

    def test_retention_keeps_every_hold_that_may_still_own_a_pause(self):
        self.held()
        self.assertTrue(om.retains(self.store.ops['op-bbbbbbbbbbbb']))
        self.held(released='yes')
        self.assertTrue(om.retains(self.store.ops['op-bbbbbbbbbbbb']), 'an invalid hold is unknown: kept')
        self.held(released={'by': 'not-a-release', 'at': 1})
        self.assertTrue(om.retains(self.store.ops['op-bbbbbbbbbbbb']), 'an unknown release cause is kept')
        self.held(released={'by': 'resume', 'at': 1})
        self.assertFalse(om.retains(self.store.ops['op-bbbbbbbbbbbb']))
        self.assertFalse(om.retains({'id': 'op-cccccccccccc', 'capability': 'unrelated', 'hold': {'paused': [self.ROW]}}))
        self.assertFalse(om.retains(dict(self.store.ops['op-bbbbbbbbbbbb'], hold=None)))


class SweepTruthTests(Harness):
    """A12-03, B12-7: the report-only sweep never answers an unknown inventory with silence."""

    def test_any_failure_of_the_inventory_is_an_unknown_row(self):
        for error in (om.HoldsUnknown(2, exact=True), RuntimeError('unexpected'), RecursionError('deep')):
            with self.subTest(error=type(error).__name__), patch.object(om, 'holds', side_effect=error):
                rows = om.sweep(self.store, self.orca, now=1000)
                self.assertEqual([row.get('holds_state') for row in rows], ['unknown'])
                self.assertIn('Orca automations may still be paused', rows[0]['manual'])

    def test_a_failing_notice_never_drops_the_hold_reports(self):
        hold = {'paused': [HoldRecordTests.ROW], 'until': 1}
        for ident in ('op-bbbbbbbbbbbb', 'op-cccccccccccc'):
            self.store.ops[ident] = {'id': ident, 'capability': 'dev.orca.maintain', 'state': 'failed', 'hold': hold}
        for error in (TypeError('list indices'), RuntimeError('unexpected')):
            with self.subTest(error=type(error).__name__), patch.object(om, '_hold_notice', side_effect=error):
                rows = om.sweep(self.store, self.orca, now=1000)
                self.assertEqual([row['op'] for row in rows], ['op-bbbbbbbbbbbb', 'op-cccccccccccc'])
                self.assertEqual({row['notice']['state'] for row in rows}, {'unavailable'})


class MaintenanceNoticeProjectionTests(unittest.TestCase):
    def test_maintenance_writers_keep_unsent_and_attempted_notices_visible_until_closed(self):
        from om_owner_requests import Requests, needs_you

        for telegram_reply, state in (({'ok': True, 'message_id': 42}, 'open'), (None, 'unknown')):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as temp:
                root = pathlib.Path(temp)
                store = om_admin.st.Store(root / 'admin', root / 'anchor')
                store.init()
                requests = Requests(store)
                op = store.create({'capability': 'dev.orca.maintain', 'state': 'failed',
                                   'summary': 'Restart Orca', 'args': {'project': 'fixture'}})
                om._record_hold(store, op['id'], [HoldRecordTests.ROW])
                held, = om.holds(store)

                def relay(request):
                    self.assertEqual(request['op'], 'notice.send')
                    pending, = [row for row in requests.rows() if not row['delivery'].get('final')]
                    self.assertEqual(pending['state'], 'open')
                    self.assertIsNone(pending['delivery']['receipt'])
                    self.assertEqual([row['id'] for row in needs_you([pending])], [pending['id']])
                    return telegram_reply

                with (patch.object(om_admin.c, 'config', return_value={'repos': []}),
                      patch.object(om_admin, 'POLICY', root / 'policy.json'),
                      patch.object(om_admin, '_relay_control', side_effect=relay) as relay_mock):
                    hold = om._hold_notice(store, held)
                    inventory = om._unknown_hold_notice(store, om.HoldsUnknown(1, exact=True))
                    recovery = om._recovery_unknown_notice(store, op['id'], {'id': 'win-aaaaaaaaaaaa'})
                self.assertEqual(relay_mock.call_count, 3)
                ids = {result['request'] for result in (hold, inventory, recovery)}
                rows = requests.rows()
                receipt = {'telegram_message': 42} if telegram_reply else None
                for row in rows:
                    self.assertEqual(row['state'], state)
                    self.assertTrue(row['delivery']['final'])
                    self.assertEqual(row['delivery']['receipt'], receipt)
                self.assertEqual({row['id'] for row in needs_you(rows)}, ids)
                self.assertEqual({row['id'] for row in requests.retire_notices()[0]}, ids)

                hold_row = requests.get(hold['request'])
                inventory_row = requests.get(inventory['request'])
                recovery_row = requests.get(recovery['request'])
                self.assertEqual(needs_you([
                    dict(hold_row, source={'kind': 'ce', 'op': 'op-bbbbbbbbbbbb'}),
                    dict(hold_row, thread=dict(hold_row['thread'], route='standalone')),
                    dict(hold_row, reference=hold_row['reference'] + ':suffix'),
                    dict(inventory_row, thread=dict(inventory_row['thread'], project='fixture')),
                    dict(inventory_row, source={'kind': 'orca'}),
                    dict(recovery_row, reference='orca-recovery-unknown:ordinary'),
                    dict(recovery_row, thread=dict(recovery_row['thread'], task='Orca recovery')),
                ]), [])

                om._close_hold_notice(store, op['id'])
                om._close_unknown_hold_notice(store)
                requests.retire(recovery['request'], 'closed')
                self.assertEqual({row['state'] for row in requests.rows()}, {'closed'})
                self.assertEqual(needs_you(requests.rows()), [])


class CleanupTruthTests(Harness):
    """A12-13/B12-9, A12-14, A12-18/B12-13: no restored or released claim without positive proof."""

    def test_an_unreadable_hold_at_cleanup_is_never_reported_as_given_back(self):
        self.orca.automation('a', True)
        broken = {'on': False}
        real = self.store.read
        def read(op_id):
            if broken['on']:             # exactly the cleanup's read of its own hold fails
                broken['on'] = False
                raise om_admin.st.StoreError('unreadable')
            return real(op_id)
        def restart(gate):
            broken['on'] = True
            raise OSError('lock busy')
        with patch.object(self.store, 'read', side_effect=read), patch.object(om, 'restart', side_effect=restart), \
                self.assertRaises(ex.StepError) as e:
            self.run_step('restart')
        self.assertNotIn('Its automations are back', str(e.exception))
        self.assertIn('could not read its hold', str(e.exception))
        self.assertIn('sudo omctl host orca status --json', str(e.exception))
        self.assertFalse(self.orca.automations['a']['enabled'])

    def test_a_failed_settlement_keeps_the_reopen_result_and_never_says_nothing_was_held(self):
        self.orca.automation('a', False)
        self.store.ops['op-bbbbbbbbbbbb'] = {'id': 'op-bbbbbbbbbbbb', 'capability': 'dev.orca.maintain', 'state': 'failed',
                                             'hold': {'paused': [HoldRecordTests.ROW], 'until': 1}}
        real = self.store.update
        def update(op_id, mutate):
            if op_id == 'op-bbbbbbbbbbbb':
                raise om_admin.st.StoreError('disk full')
            return real(op_id, mutate)
        self.orca.fail['automations show'] = 'orca_unavailable'
        with patch.object(self.store, 'update', side_effect=update):
            out = self.run_step('resume')
        self.assertNotIn('Nothing was held', out['verdict'])
        self.assertIn('auto a', out['verdict'])
        self.assertEqual([(r['op'], r.get('settled')) for r in out['data']['released']], [('op-bbbbbbbbbbbb', False)])

    def test_an_unknown_inventory_refuses_a_resume_and_changes_nothing(self):
        with patch.object(om, 'holds', side_effect=om.HoldsUnknown(2, exact=True)), \
                self.assertRaises(ex.StepError) as e:
            self.run_step('resume')
        self.assertEqual(e.exception.code, 'holds_unknown')
        self.assertTrue(e.exception.definite)
        self.assertIn('OS cannot read 2 maintenance hold records', str(e.exception))
        self.assertFalse(any(c[:2] == ('automations', 'edit') for c in self.orca.calls))

    def test_a_malformed_readback_is_never_an_owner_edit_or_a_release(self):
        saved = {'id': 'a', 'name': 'auto a', 'updatedAt': 't0'}
        shows = {'nan version': {'automation': {'id': 'a', 'enabled': False, 'updatedAt': float('nan')}},
                 'infinite version': {'automation': {'id': 'a', 'enabled': False, 'updatedAt': float('inf')}},
                 'empty result': {}, 'empty automation': {'automation': {}},
                 'missing version': {'automation': {'id': 'a', 'enabled': False}},
                 'null version': {'automation': {'id': 'a', 'enabled': False, 'updatedAt': None}},
                 'other automation': {'automation': {'id': 'b', 'enabled': False, 'updatedAt': 't9'}},
                 'enabled text': {'automation': {'id': 'a', 'enabled': 'no', 'updatedAt': 't9'}},
                 'enabled missing': {'automation': {'id': 'a', 'updatedAt': 't9'}}}
        for name, result in shows.items():
            with self.subTest(name):
                calls = []
                def read(*words, result=result):
                    calls.append(words)
                    return {'ok': True, 'result': copy.deepcopy(result)}
                out = om.reopen(read, [saved])
                self.assertEqual((out['failed'], out['left'], out['still']), (['auto a'], [], [saved]))
                self.assertFalse(any(c[:2] == ('automations', 'edit') for c in calls))
        for name, current, expected in (('owner edit', {'id': 'a', 'enabled': False, 'updatedAt': 't9'}, 'left'),
                                        ('owner enabled', {'id': 'a', 'enabled': True, 'updatedAt': 't9'}, 'left'),
                                        ('unchanged', {'id': 'a', 'enabled': False, 'updatedAt': 't0'}, 'enabled')):
            with self.subTest(name):
                def read(*words, current=current):
                    if words[:2] == ('automations', 'edit'):
                        return {'ok': True, 'result': {'automation': dict(current, enabled=True)}}
                    return {'ok': True, 'result': {'automation': dict(current)}}
                self.assertEqual(om.reopen(read, [saved])[expected], ['auto a'])

    def test_a_malformed_pause_reply_version_is_never_saved_as_ownership(self):
        # B13-8: the version saved at the pause is validated before it can later look like an owner edit.
        for version in ({'bad': 1}, float('nan'), True, ''):
            with self.subTest(version=version):
                def read(*words, version=version):
                    if words[:2] == ('automations', 'edit'):
                        return {'ok': True, 'result': {'automation': {'id': 'a', 'enabled': False, 'updatedAt': version}}}
                    raise AssertionError(words)
                paused = om.pause(read, [{'id': 'a', 'name': 'auto a', 'enabled': True}])
                self.assertEqual(paused, [{'id': 'a', 'name': 'auto a', 'updatedAt': None}])

    def test_a_missing_hold_after_it_was_recorded_is_never_reported_as_given_back(self):
        # D12-A05: the hold was recorded before the pause; its later absence is unknown, never 'nothing paused'.
        self.orca.automation('a', True)
        broken = {'on': False}
        real = self.store.read
        def read(op_id):
            value = real(op_id)
            if broken['on']:
                broken['on'] = False
                value.pop('hold', None)
            return value
        def restart(gate):
            broken['on'] = True
            raise OSError('lock busy')
        with patch.object(self.store, 'read', side_effect=read), patch.object(om, 'restart', side_effect=restart), \
                self.assertRaises(ex.StepError) as e:
            self.run_step('restart')
        self.assertNotIn('Its automations are back', str(e.exception))
        self.assertIn('could not read its hold', str(e.exception))
        self.assertFalse(self.orca.automations['a']['enabled'])

    def test_an_emptied_hold_at_cleanup_is_never_reported_as_given_back(self):
        # R3: the recorded hold later reads as {}: unknown, never 'nothing paused'.
        self.orca.automation('a', True)
        broken = {'on': False}
        real = self.store.read
        def read(op_id):
            value = real(op_id)
            if broken['on']:
                broken['on'] = False
                value['hold'] = {}
            return value
        def restart(gate):
            broken['on'] = True
            raise OSError('lock busy')
        with patch.object(self.store, 'read', side_effect=read), patch.object(om, 'restart', side_effect=restart), \
                self.assertRaises(ex.StepError) as e:
            self.run_step('restart')
        self.assertNotIn('Its automations are back', str(e.exception))
        self.assertIn('could not read its hold', str(e.exception))

    def test_a_pause_reply_for_another_automation_never_donates_ownership(self):
        # R10 (D13-A06): the saved version is credited only from a reply naming the requested automation, now disabled.
        for name, reply in (('other automation', {'id': 'b', 'enabled': False, 'updatedAt': 'tB'}),
                            ('still enabled', {'id': 'a', 'enabled': True, 'updatedAt': 't1'}),
                            ('enabled missing', {'id': 'a', 'updatedAt': 't1'}),
                            ('no identity', {'enabled': False, 'updatedAt': 't1'})):
            with self.subTest(name):
                def read(*words, reply=reply):
                    return {'ok': True, 'result': {'automation': dict(reply)}}
                self.assertEqual(om.pause(read, [{'id': 'a', 'name': 'auto a', 'enabled': True}]),
                                 [{'id': 'a', 'name': 'auto a', 'updatedAt': None}])
        def read(*words):
            return {'ok': True, 'result': {'automation': {'id': 'a', 'enabled': False, 'updatedAt': 't1'}}}
        self.assertEqual(om.pause(read, [{'id': 'a', 'name': 'auto a', 'enabled': True}]),
                         [{'id': 'a', 'name': 'auto a', 'updatedAt': 't1'}])

    def test_a_restart_whose_holds_cannot_be_read_says_so_instead_of_open(self):
        self.stack.enter_context(patch.object(om_orca_window, 'step', return_value=None))
        self.stack.enter_context(patch.object(om, 'verify', return_value={'server': 'PASS', 'policy': 'CURRENT',
                                                                          'terminals_after': 0, 'invocation_changed': True}))
        with patch.object(om, 'restart', side_effect=lambda gate: (gate(), {'action': 'restart', 'version': 'v1',
                                                                              'before': 'a' * 32})[1]), \
                patch.object(om, 'release_holds', side_effect=om.HoldsUnknown(1, exact=False)):
            out = self.run_step('restart')
        self.assertIn('Orca restarted on v1', out['verdict'])
        self.assertNotIn('new work is open again', out['verdict'])
        self.assertIn('may still be paused', out['verdict'])


class FinalAcceptanceTests(Harness):
    """A12-15 (lead ASK 3): failed final checks are a definite failure and the hold is kept."""

    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.object(om_orca_window, 'step', return_value=None))
        self.orca.automation('a', True)

    def test_failed_final_checks_fail_definitely_and_keep_automations_paused(self):
        for verified in ({'server': 'FAIL: no readiness', 'policy': 'CURRENT'}, {'server': 'PASS', 'policy': 'DRIFT'},
                         {'server': 'PASS', 'policy': None}):
            with self.subTest(verified=verified):
                self.doCleanups()
                self.setUp()
                with patch.object(om, 'verify', return_value=dict(verified, terminals_after=0, invocation_changed=True)), \
                        patch.object(om, 'restart', side_effect=lambda gate: (gate(), {'action': 'restart', 'version': 'v1',
                                                                                        'before': 'a' * 32})[1]), \
                        self.assertRaises(ex.StepError) as e:
                    self.run_step('restart')
                self.assertEqual(e.exception.code, 'verify_failed')
                self.assertTrue(e.exception.definite)
                self.assertIn('freshly authorized resume', str(e.exception))
                self.assertFalse(self.orca.automations['a']['enabled'], 'no reopen after failed acceptance')
                self.assertEqual(self.store.ops['op-aaaaaaaaaaaa']['progress']['phase'], 'verify_failed')
                self.assertEqual([h['op'] for h in om.holds(self.store)], ['op-aaaaaaaaaaaa'])

    def test_final_checks_that_cannot_run_fail_definitely_and_keep_automations_paused(self):
        # D12-A06: a raising verification is not abort compensation after a restart.
        for error in (OSError(5, 'unit template unreadable'), ValueError('no readiness record'), KeyError('version')):
            with self.subTest(error=type(error).__name__):
                self.doCleanups()
                self.setUp()
                with patch.object(om, 'verify', side_effect=error), \
                        patch.object(om, 'restart', side_effect=lambda gate: (gate(), {'action': 'restart', 'version': 'v1',
                                                                                        'before': 'a' * 32})[1]), \
                        self.assertRaises(ex.StepError) as e:
                    self.run_step('restart')
                self.assertEqual(e.exception.code, 'verify_failed')
                self.assertTrue(e.exception.definite)
                self.assertFalse(self.orca.automations['a']['enabled'], 'no reopen when final checks cannot run')
                self.assertEqual(self.store.ops['op-aaaaaaaaaaaa']['progress']['phase'], 'verify_failed')


class RecoveryVerdictTests(Harness):
    """T20 (A12-06/B12-6, lead ASK 4): an expected window without its recovery record is said and noticed once."""

    def run_with(self, load):
        import om_orca_resume
        window = {'id': 'win-aaaaaaaaaaaa', 'path': '/nonexistent/win-aaaaaaaaaaaa.intent.json'}
        grant = unittest.mock.Mock(crossed=False)
        notice = unittest.mock.Mock(return_value={'state': 'sent'})
        with patch.object(om_orca_window, 'LifecycleGrant', return_value=grant), \
                patch.object(om_orca_window, 'step', return_value=window), patch.object(om, '_window_end'), \
                patch.object(om_orca_resume, 'load', side_effect=load), \
                patch.object(om, '_recovery_unknown_notice', notice), \
                patch.object(om, 'verify', return_value={'server': 'PASS', 'policy': 'CURRENT', 'terminals_after': 1,
                                                         'invocation_changed': True}), \
                patch.object(om, 'restart', side_effect=lambda gate: (gate(), {'action': 'restart', 'version': 'v1',
                                                                              'before': 'a' * 32})[1]):
            out = self.run_step('restart')
        return out, notice, window

    def test_a_missing_recovery_record_is_said_and_noticed(self):
        for error in (FileNotFoundError(2, 'missing'), OSError(5, 'Input/output error'), ValueError('record_invalid')):
            with self.subTest(error=type(error).__name__):
                out, notice, window = self.run_with(error)
                self.assertIn('session recovery is unverified', out['verdict'])
                self.assertIn('cannot read this restart\'s manual recovery holds', out['verdict'])
                self.assertNotIn('already have resumed', out['verdict'])
                self.assertNotIn('resumed nothing', out['verdict'])
                notice.assert_called_once_with(self.store, 'op-aaaaaaaaaaaa', window)

    def test_a_readable_recovery_record_adds_nothing(self):
        out, notice, _ = self.run_with(lambda ident, **kw: {'id': ident, 'entries': []})
        self.assertNotIn('session recovery is unverified', out['verdict'])
        notice.assert_not_called()



class StopGateCensusModelTests(Harness):
    """Model (completion-12, P1): every sequence of foreground-census observations through the REAL gate.

    Each trace scripts the census reads (initial, waiting ticks, the gate's read again and its final read) from
    {idle, busy, unknown}; the last value repeats. Invariant: Orca is stopped only when the two reads of that gate
    call were readable and idle; an unknown census is BUSY, never idle; nothing else stops it. Bounded:
    4 scripted reads, 3^4 = 81 traces, restart action, the operation's own deadline."""
    VALUES = {'idle': {'jobs': [], 'agents': 0}, 'busy': {'jobs': ['make'], 'agents': 0}, 'unknown': None}

    def test_every_census_sequence_stops_only_on_two_readable_idle_gate_reads(self):
        import itertools
        summary = {'traces': 0, 'stops': 0, 'refused': 0, 'checks': 0, 'violations': []}
        for script in itertools.product(('idle', 'busy', 'unknown'), repeat=4):
            self.doCleanups()
            self.setUp()
            self.stack.enter_context(patch.object(om_orca_window, 'step', return_value=None))
            self.stack.enter_context(patch.object(om, 'verify', return_value={
                'server': 'PASS', 'policy': 'CURRENT', 'terminals_after': 1, 'invocation_changed': True}))
            self.orca.terminal('t1', agent=None)
            reads = []
            def census(*args, **kwargs):
                value = script[min(len(reads), len(script) - 1)]
                reads.append(value)
                return copy.deepcopy(self.VALUES[value])
            stops = []
            def restart(gate):
                start = len(reads)
                gate()
                seen = reads[start:]
                summary['checks'] += 1
                if seen[-2:] != ['idle', 'idle']:
                    summary['violations'].append({'script': script, 'gate_reads': seen})
                stops.append(seen)
                return {'action': 'restart', 'version': 'v1', 'before': 'a' * 32}
            summary['traces'] += 1
            with patch.object(om, 'foreground_jobs', side_effect=census), patch.object(om, 'restart', side_effect=restart):
                try:
                    self.run_step('restart', wait_minutes=1)
                except ex.StepError as error:
                    summary['refused'] += 1
                    summary['checks'] += 1
                    if error.code not in ('blocked', 'busy') or not error.definite:
                        summary['violations'].append({'script': script, 'refusal': error.code})
            summary['stops'] += bool(stops)
            if stops and 'unknown' in stops[-1][-2:]:
                summary['violations'].append({'script': script, 'stopped_on_unknown': stops[-1]})
        evidence = pathlib.Path(os.environ.get('OM_A6_MODEL_EVIDENCE', tempfile.gettempdir())) / 'census'
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / 'model.json').write_text(json.dumps(summary, indent=1, default=list))
        self.assertEqual(summary['traces'], 81)
        self.assertEqual(summary['violations'], [])
        self.assertGreater(summary['stops'], 0, 'the model must also reach the stop')
        self.assertGreater(summary['refused'], 0, 'the model must also reach the refusal')


class ReadbackOwnershipTests(Harness):
    """A12-16, A12-17, B12-10: readback proves success only from this operation's own facts."""
    BEFORE = 'b' * 32

    def op(self, action, phase, *, before=BEFORE, lifecycle=None):
        return {'id': 'op-aaaaaaaaaaaa', 'plan': {'facts': {'action': action}},
                'progress': {'phase': phase, 'before': before, 'journal_before': 'old'},
                **({'orca_lifecycle': lifecycle} if lifecycle is not None else {})}

    @staticmethod
    def own(journal='mine', invocation=BEFORE, **changes):
        # Completed by readback() below with the records-only admission of the operation it is attached to.
        grant = {'crossed': True, 'closed': False, 'pending': None,
                 'root': {'id': 'win-aaaaaaaaaaaa', 'invocation': invocation},
                 'current': {'id': 'win-aaaaaaaaaaaa', 'invocation': invocation},
                 'executor': {'uid': 0, 'op': 'op-aaaaaaaaaaaa'}, 'admission': 'SELF',
                 'targets': {'id': journal} if journal else None}
        grant.update(changes)
        return grant

    def readback(self, op, journal=None, ready=True):
        import om_orca
        lifecycle = op.get('orca_lifecycle')
        if isinstance(lifecycle, dict) and lifecycle.get('admission') == 'SELF':
            lifecycle['admission'] = om_orca_window._lifecycle_admission(op)
        with patch.object(u, 'read_journal', return_value=journal), \
                patch.object(om_orca, 'latest_ready', return_value={'runtimeId': 'r'} if ready else None,
                             side_effect=None if ready else ValueError('not ready')):
            return om.readback(op)

    def test_own_crossing_and_own_journal_prove_success(self):
        accepted = {'id': 'mine', 'phase': 'accepted'}
        self.assertEqual(self.readback(self.op('update', 'accepted', lifecycle=self.own()), accepted), 'succeeded')
        self.assertEqual(self.readback(self.op('restart', 'accepted', lifecycle=self.own(None))), 'succeeded')
        self.assertEqual(self.readback(self.op('restart', 'done', lifecycle=self.own(None))), 'succeeded')

    def test_success_needs_the_recorded_final_acceptance(self):
        # R8 (D13-A02), lead negatives: restarting, verifying or no acceptance record is unknown, never succeeded.
        accepted = {'id': 'mine', 'phase': 'accepted'}
        for phase in ('restarting', 'verifying'):
            with self.subTest(phase=phase):
                self.assertIsNone(self.readback(self.op('restart', phase, lifecycle=self.own(None))))
                self.assertIsNone(self.readback(self.op('update', phase, lifecycle=self.own()), accepted))
        self.assertEqual(self.readback(self.op('update', 'restarting', lifecycle=self.own()),
                                       {'id': 'mine', 'phase': 'rolled-back'}), 'failed', 'its own rollback stays failed')

    def test_borrowed_or_missing_facts_never_prove_success(self):
        accepted = {'id': 'foreign', 'phase': 'accepted'}
        cases = {'foreign journal': (self.op('update', 'restarting', lifecycle=self.own()), accepted),
                 'no own grant, newer journal': (self.op('update', 'restarting'), accepted),
                 'missing before': (self.op('update', 'restarting', before=None, lifecycle=self.own()),
                                    {'id': 'mine', 'phase': 'accepted'}),
                 'empty before': (self.op('restart', 'restarting', before='', lifecycle=self.own(None)), None),
                 'restart without own crossing': (self.op('restart', 'restarting'), None),
                 'crossing of another invocation': (self.op('restart', 'restarting', lifecycle=self.own(None, 'c' * 32)),
                                                    None),
                 'grant not crossed': (self.op('restart', 'restarting', lifecycle=dict(self.own(None), crossed=False)),
                                       None),
                 'grant without executor': (self.op('restart', 'restarting', lifecycle=self.own(None, executor=None)), None),
                 'grant of another operation': (self.op('restart', 'restarting', lifecycle=self.own(
                     None, executor={'uid': 0, 'op': 'op-bbbbbbbbbbbb'})), None),
                 'grant without admission': (self.op('restart', 'restarting', lifecycle=self.own(None, admission=None)),
                                             None),
                 'grant with another admission': (self.op('restart', 'restarting', lifecycle=self.own(
                     None, admission={'id': 'op-bbbbbbbbbbbb'})), None),
                 'grant without current window': (self.op('restart', 'restarting', lifecycle=self.own(None, current=None)),
                                                  None),
                 'grant still pending a crossing': (self.op('restart', 'restarting', lifecycle=self.own(
                     None, pending={'id': 'win-bbbbbbbbbbbb'})), None),
                 'empty root window id': (self.op('restart', 'accepted', lifecycle=self.own(
                     None, root={'id': '', 'invocation': self.BEFORE})), None),
                 'malformed root window id': (self.op('restart', 'accepted', lifecycle=self.own(
                     None, root={'id': 'not-a-window', 'invocation': self.BEFORE})), None),
                 'malformed current window id': (self.op('restart', 'accepted', lifecycle=self.own(
                     None, current={'id': 'win-XYZ', 'invocation': self.BEFORE})), None)}
        for name, (op, journal) in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.readback(op, journal))

    def test_a_foreign_failed_journal_is_not_this_operations_failure(self):
        self.assertIsNone(self.readback(self.op('update', 'restarting', lifecycle=self.own()),
                                        {'id': 'foreign', 'phase': 'rolled-back'}))
        self.assertEqual(self.readback(self.op('update', 'restarting', lifecycle=self.own()),
                                       {'id': 'mine', 'phase': 'rolled-back'}), 'failed')

    def test_missing_progress_with_a_recorded_window_is_unknown_not_failed(self):
        for phase in ('holding', 'waiting', None):
            with self.subTest(phase=phase):
                self.assertIsNone(self.readback(self.op('restart', phase, lifecycle=dict(self.own(None), crossed=False))))
                self.assertEqual(self.readback(self.op('restart', phase)), 'failed')
        self.assertEqual(self.readback(self.op('restart', 'verify_failed', lifecycle=self.own(None))), 'failed')

    def test_a_crash_during_final_checks_is_unknown_never_success(self):
        # D12-A06: final acceptance was not recorded; readiness alone never settles the operation succeeded.
        self.assertIsNone(self.readback(self.op('restart', 'verifying', lifecycle=self.own(None))))
        self.assertIsNone(self.readback(self.op('update', 'verifying', lifecycle=self.own()),
                                        {'id': 'mine', 'phase': 'accepted'}))

    def test_an_unreadable_journal_is_unknown(self):
        with patch.object(u, 'read_journal', side_effect=ValueError('Update journal is not private')):
            self.assertIsNone(om.readback(self.op('update', 'restarting', lifecycle=self.own())))

    def test_an_unreadable_journal_is_unknown_before_an_update_window(self):
        with patch.object(u, 'read_journal', side_effect=OSError('Update journal is unreadable')):
            for phase in ('holding', 'waiting', None):
                with self.subTest(phase=phase):
                    self.assertIsNone(om.readback(self.op('update', phase)))

    def test_a_lost_acceptance_record_after_passing_checks_never_becomes_success(self):
        # R8, lead: the 'accepted' record is required before any reopen; losing it leaves the outcome unknown.
        self.stack.enter_context(patch.object(om_orca_window, 'step', return_value=None))
        self.stack.enter_context(patch.object(om, 'verify', return_value={'server': 'PASS', 'policy': 'CURRENT',
                                                                          'terminals_after': 1, 'invocation_changed': True}))
        self.orca.automation('a', True)
        real = self.store.update
        def update(op_id, mutate):
            trial = copy.deepcopy(self.store.ops[op_id])
            mutate(trial)
            if (trial.get('progress') or {}).get('phase') == 'accepted':
                raise om_admin.st.StoreError('disk full')
            return real(op_id, mutate)
        def restart(gate):
            gate()
            om._service.return_value = {'InvocationID': 'b' * 32, 'ActiveState': 'active'}   # a new invocation runs
            return {'action': 'restart', 'version': 'v1', 'before': 'a' * 32}
        with patch.object(self.store, 'update', side_effect=update), patch.object(om, 'restart', side_effect=restart), \
                self.assertRaises(ex.StepError) as e:
            self.run_step('restart')
        self.assertFalse(e.exception.definite, 'Orca restarted: the outcome is read back, never guessed')
        op = self.store.read('op-aaaaaaaaaaaa')
        self.assertNotIn(op['progress']['phase'], ('accepted', 'done'))
        self.assertNotEqual(om.readback(op), 'succeeded')
        # D14-A01: without a recorded acceptance nothing is given back: zero --enabled edits, the paused debt stays.
        self.assertEqual([c for c in self.orca.calls if c[:2] == ('automations', 'edit') and '--enabled' in c], [])
        self.assertFalse(self.orca.automations['a']['enabled'])
        self.assertEqual([h['op'] for h in om.holds(self.store)], ['op-aaaaaaaaaaaa'])
        hold = self.store.read('op-aaaaaaaaaaaa')['hold']
        self.assertIsNone(hold.get('released'), 'B15-1: no released receipt (neither abort nor reopen)')
        self.assertEqual([row['id'] for row in hold['paused']], ['a'], 'the paused metadata is kept')
        self.assertIn('freshly authorized resume', str(e.exception))

    def test_every_failure_between_the_restart_and_the_acceptance_record_keeps_the_hold(self):
        # D14-A01/B15-1 class (lead): Orca restarted; until its acceptance is recorded, no failure gives anything back.
        import errno
        progress_error = lambda error: ('verifying', error)
        cases = (
            # name, patches, store failure (phase, error), expected exception, expected code / definite
            ('window end raises', {'_window_end': RuntimeError('window bookkeeping')}, None, ex.StepError, ('progress', False)),
            ('recovery read raises', {'_recovery': RuntimeError('resume root')}, None, ex.StepError, ('progress', False)),
            ('recovery notice interrupted', {'_recovery': 'unverified', '_recovery_unknown_notice': KeyboardInterrupt()},
             None, KeyboardInterrupt, None),
            ('verifying record raises outside progress()', {}, progress_error(RuntimeError('damaged record')),
             ex.StepError, ('progress', False)),
            ('verify interrupted', {'verify': KeyboardInterrupt()}, None, KeyboardInterrupt, None),
            ('verify exits', {'verify': SystemExit(1)}, None, SystemExit, None),
            ('verify returns no result', {'verify': None}, None, ex.StepError, ('verify_failed', True)),
            ('verify returns a list', {'verify': ['PASS']}, None, ex.StepError, ('verify_failed', True)),
            ('accepted write: no space', {}, ('accepted', OSError(errno.ENOSPC, 'No space left on device')),
             ex.StepError, ('progress', False)),
            ('accepted write: overflow', {}, ('accepted', OverflowError('huge')), ex.StepError, ('progress', False)),
            ('accepted write: runtime error', {}, ('accepted', RuntimeError('lock lost')), ex.StepError, ('progress', False)),
            ('accepted write: memory', {}, ('accepted', MemoryError()), ex.StepError, ('progress', False)),
            ('accepted write: interrupted', {}, ('accepted', KeyboardInterrupt()), KeyboardInterrupt, None),
            ('accepted write: exit', {}, ('accepted', SystemExit(1)), SystemExit, None),
        )
        passing = {'server': 'PASS', 'policy': 'CURRENT', 'terminals_after': 1, 'invocation_changed': True}
        for name, patches, failure, raised, code in cases:
            with self.subTest(name):
                self.doCleanups()
                self.setUp()
                self.stack.enter_context(patch.object(om_orca_window, 'step', return_value=None))
                self.orca.automation('a', True)
                for attr, value in dict({'verify': passing}, **patches).items():
                    if isinstance(value, BaseException):
                        self.stack.enter_context(patch.object(om, attr, side_effect=value))
                    else:
                        self.stack.enter_context(patch.object(om, attr, return_value=value))
                real = self.store.update
                def update(op_id, mutate, failure=failure):
                    trial = copy.deepcopy(self.store.ops[op_id])
                    mutate(trial)
                    if failure and (trial.get('progress') or {}).get('phase') == failure[0]:
                        raise failure[1]
                    return real(op_id, mutate)
                def restart(gate):
                    gate()
                    om._service.return_value = {'InvocationID': 'b' * 32, 'ActiveState': 'active'}
                    return {'action': 'restart', 'version': 'v1', 'before': 'a' * 32}
                with patch.object(self.store, 'update', side_effect=update), \
                        patch.object(om, 'restart', side_effect=restart), self.assertRaises(raised) as e:
                    self.run_step('restart')
                if code:
                    self.assertEqual((e.exception.code, e.exception.definite), code)
                    self.assertIn('freshly authorized resume', str(e.exception))
                self.assertEqual([c for c in self.orca.calls if c[:2] == ('automations', 'edit') and '--enabled' in c], [],
                                 'nothing given back before a recorded acceptance')
                self.assertFalse(self.orca.automations['a']['enabled'])
                op = self.store.read('op-aaaaaaaaaaaa')
                self.assertIsNone(op['hold'].get('released'))
                self.assertEqual([row['id'] for row in op['hold']['paused']], ['a'])
                self.assertEqual([h['op'] for h in om.holds(self.store)], ['op-aaaaaaaaaaaa'])
                self.assertNotIn((op.get('progress') or {}).get('phase'), ('accepted', 'done'))
                self.assertNotEqual(om.readback(op), 'succeeded')

    def test_the_acceptance_is_recorded_before_any_reopen(self):
        self.stack.enter_context(patch.object(om_orca_window, 'step', return_value=None))
        self.stack.enter_context(patch.object(om, 'verify', return_value={'server': 'PASS', 'policy': 'CURRENT',
                                                                          'terminals_after': 1, 'invocation_changed': True}))
        self.orca.automation('a', True)
        seen = []
        real = om.release_holds
        def release(store, *args, **kwargs):
            seen.append(store.read('op-aaaaaaaaaaaa')['progress']['phase'])
            return real(store, *args, **kwargs)
        with patch.object(om, 'release_holds', side_effect=release), \
                patch.object(om, 'restart', side_effect=lambda gate: (gate(), {'action': 'restart', 'version': 'v1',
                                                                              'before': 'a' * 32})[1]):
            self.run_step('restart')
        self.assertEqual(seen, ['accepted'])
        self.assertTrue(self.orca.automations['a']['enabled'], 'control: a recorded acceptance still reopens')

    def test_the_pre_stop_record_is_required_before_the_stop(self):
        self.stack.enter_context(patch.object(om_orca_window, 'step', return_value=None))
        real = self.store.update
        def update(op_id, mutate):
            trial = copy.deepcopy(self.store.ops[op_id])
            mutate(trial)
            if (trial.get('progress') or {}).get('phase') == 'restarting':
                raise om_admin.st.StoreError('disk full')
            return real(op_id, mutate)
        stopped = []
        def restart(gate):
            gate()
            stopped.append('stop')
            return {'action': 'restart', 'version': 'v1', 'before': 'a' * 32}
        with patch.object(self.store, 'update', side_effect=update), patch.object(om, 'restart', side_effect=restart), \
                self.assertRaises(ex.StepError) as e:
            self.run_step('restart')
        self.assertEqual(stopped, [], 'no stop without the recorded crossing intent')
        self.assertTrue(e.exception.definite)


class SurfaceTruthTests(Harness):
    """X3-X5: every reader surface maps unknown to a refusal or an unknown report, never a crash or 'none'."""

    def test_an_odd_or_deep_om_record_is_unknown_startup_risk(self):
        for error in (RecursionError('deep'), TypeError('shape'), OverflowError('huge')):
            with self.subTest(error=type(error).__name__), patch.object(self.store, 'open_ops', side_effect=error):
                inv = om.inventory(self.orca, store=self.store)
                self.assertFalse(om.safe(inv))
                self.assertIn('records unreadable', ' '.join(inv['unknown']))

    def test_a_resume_plan_refuses_an_unknown_inventory(self):
        from om_admin_families import PlanError
        with patch.object(om, 'holds', side_effect=om.HoldsUnknown(3, exact=True)), self.assertRaises(PlanError) as e:
            om.plan({'action': 'resume'}, {'store': self.store})
        self.assertEqual(e.exception.code, 'holds_unknown')
        self.assertIn('OS cannot read 3 maintenance hold records', str(e.exception))

    def test_status_reports_an_unknown_hold_inventory(self):
        import om_orca
        with patch.object(om, 'holds', side_effect=om.HoldsUnknown(2, exact=True)), \
                patch.object(om, 'inventory', return_value={'complete': True, 'unknown': [], 'busy': [], 'waiting': [],
                                                            'idle': [], 'terminals': 0, 'automations': []}), \
                patch.object(om, '_store', return_value=self.store), patch.object(om, 'owner_reader'), \
                patch.object(om_orca, 'policy_state', return_value={'state': 'CURRENT'}), \
                patch.object(u, 'discover', return_value={'version': 'v1'}), patch.object(u, 'public_state', return_value={}), \
                patch.object(om, '_version', return_value='v1'):
            out = om.status_step({})
        self.assertEqual(out['data']['holds_state'], 'unknown')
        self.assertIsNone(out['data']['held'])
        self.assertIn('OS cannot read 2 maintenance hold records', out['verdict'])

    def test_status_keeps_its_version_read_metadata_only(self):
        import om_orca
        from urllib.error import HTTPError
        failure = HTTPError(u.API, 404, 'gone', None, io.BytesIO())
        with patch.object(om, 'holds', return_value=[]), \
                patch.object(om, 'inventory', return_value={'complete': True, 'unknown': [], 'busy': [], 'waiting': [],
                                                            'idle': [], 'terminals': 0, 'automations': []}), \
                patch.object(om, '_store', return_value=self.store), patch.object(om, 'owner_reader'), \
                patch.object(om_orca, 'policy_state', return_value={'state': 'CURRENT'}), \
                patch.object(om, '_version', return_value='v1'), patch.object(u, 'public_state', return_value={}), \
                patch.object(u, 'response', side_effect=failure) as request, patch.object(u, 'vendor_latest') as vendor:
            out = om.status_step({})
        request.assert_called_once_with(u.API)
        vendor.assert_not_called()
        self.assertIsNone(out['data']['latest_stable'])


class StageDOrcaMaintenanceFenceTests(unittest.TestCase):
    def test_plan_stays_readable_while_maintain_step_and_effects_refuse_when_held(self):
        from unittest.mock import Mock
        import om_hold as stage_d
        from om_admin_exec import StepError

        hold = stage_d.HOLD_ROOT / 'var/lib/om-hold/hold'
        hold.write_text('hold')

        # Plan stays readable while held.
        out = om.plan({'action': 'restart'}, {'replan': True})
        self.assertEqual(out['action'], 'restart')

        # maintain_step refuses immediately before root_binding or automation edits.
        step = {'op': 'op-123456789abc', 'args': {'action': 'restart'}, 'facts': {'action': 'restart'}, 'plan_digest': 'x'}
        with patch.object(om, 'root_binding') as bind, patch.object(om, 'pause') as pause_fn, \
                patch.object(om, 'restart') as restart_fn:
            with self.assertRaises(StepError) as ctx:
                om.maintain_step(step, store=Mock(), read=Mock())
        self.assertEqual(ctx.exception.code, 'stage_d_hold')
        bind.assert_not_called()
        pause_fn.assert_not_called()
        restart_fn.assert_not_called()

        # Direct restart/update/recover entry points also refuse.
        for fn, args in ((om.restart, (Mock(),)), (om.update, ('latest', Mock())), (om.recover, (Mock(),))):
            with self.subTest(fn=fn.__name__), self.assertRaises(StepError) as ctx:
                fn(*args)
            self.assertEqual(ctx.exception.code, 'stage_d_hold')


class PodDrainHoldAdmissionTests(unittest.TestCase):
    def setUp(self):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(om_admin, 'POLICY', root / 'admin.json'))

    def test_pod_models_as_root_runs_in_confined_transient_unit_not_as_owner(self):
        import types
        import om_core as c
        import om_hermes_broker as hb

        unit_text = (support.ROOT / 'kit/templates/om-gov-admission@.service').read_text()
        self.assertIn('ProtectHome=read-only\n', unit_text)
        self.assertIn('CapabilityBoundingSet=CAP_DAC_READ_SEARCH\n', unit_text)
        self.assertIn('RestrictNamespaces=yes\n', unit_text)
        self.assertIn('ReadWritePaths=/var/lib/om/admin /run/om-admin /etc/om/admin\n', unit_text)
        self.assertNotIn('.config/pod', unit_text)

        home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'owner-home'
        pod_dir = home / '.config/pod'
        pod_dir.mkdir(parents=True, mode=0o700)
        captured = []

        def fake_run(argv, **kwargs):
            captured.append(list(argv))
            unit = next(arg.split('=', 1)[1] for arg in argv if arg.startswith('--unit='))
            if 'status' in argv and '--json' in argv:
                payload = json.dumps({
                    'schema': 'pod-models/v1',
                    'status': {'preferences': {
                        'status': 'ok', 'paused_agents': [], 'paused_meta': {},
                        'soft_drained_agents': [], 'soft_drained_meta': {},
                    }},
                }).encode()
                stderr = (f'\nom-read-complete:{unit}:0\n'.encode()
                          if '--property=TimeoutStopFailureMode=kill' in argv else b'')
                return types.SimpleNamespace(returncode=0, stdout=payload, stderr=stderr)
            return types.SimpleNamespace(returncode=0, stdout=b'Saved\n', stderr=b'')

        secret_env = {
            'POD_CONFIG_HOME': '/tmp/wrong-pod-config',
            'OPENAI_API_KEY': 'sk-test-never-leak-1132',
        }
        with (patch.dict(os.environ, secret_env, clear=False),
              patch.object(c, 'HOME', home),
              patch.object(om.os, 'geteuid', return_value=0),
              patch.object(c, 'as_owner', side_effect=AssertionError('as_owner fails under om-gov-admission sandbox')),
              patch.object(hb.subprocess, 'run', side_effect=fake_run)):
            rc_status, raw_status = om.pod_models('status', '--json')
            rc_drain, _ = om.pod_models('--drain', 'codex', '--drain', 'claude', '--drain', 'antigravity',
                                        '--owner', om.POD_DRAIN_OWNER, '--reason', 'DRAINED card oq-1 out', '--ttl', '600')
            rc_unpause, _ = om.pod_models('--unpause', 'codex', '--owner', om.POD_DRAIN_OWNER)
            budget = om.WaitBudget(60, lambda: 100.0, lambda **_: None)
            with budget.scope():
                rc_budgeted, _ = om.pod_models('status', '--json')

        self.assertEqual((rc_status, rc_drain, rc_unpause, rc_budgeted), (0, 0, 0, 0))
        self.assertEqual(json.loads(raw_status)['schema'], 'pod-models/v1')
        self.assertEqual(len(captured), 4)

        # Call 0: read-only status has no ReadWritePaths and keeps full worker invariant.
        status_cmd = captured[0]
        self.assertEqual(status_cmd[0], 'systemd-run')
        self.assertIn('--uid=' + hb.OWNER, status_cmd)
        self.assertIn('--gid=' + hb.OWNER, status_cmd)
        self.assertIn('--property=ProtectSystem=strict', status_cmd)
        self.assertIn('--property=ProtectHome=read-only', status_cmd)
        self.assertIn('--property=NoNewPrivileges=yes', status_cmd)
        self.assertIn('--property=CapabilityBoundingSet=', status_cmd)
        self.assertIn('--property=PrivateNetwork=yes', status_cmd)
        self.assertIn('--property=PrivateTmp=yes', status_cmd)
        self.assertIn(f'--property=InaccessiblePaths=-{home}/.ssh -/run/user -/run/dbus -/root', status_cmd)
        self.assertEqual([a for a in status_cmd if a.startswith('--property=ReadWritePaths=')], [])
        self.assertIn('--setenv=HOME=' + str(home), status_cmd)
        self.assertIn('--setenv=XDG_CONFIG_HOME=' + str(home / '.config'), status_cmd)
        self.assertIn('--setenv=PATH=' + hb.ROOT_PATH, status_cmd)
        self.assertNotIn('POD_CONFIG_HOME', ' '.join(status_cmd))
        self.assertNotIn('sk-test-never-leak-1132', ' '.join(status_cmd))
        self.assertEqual(status_cmd[-3:], ['models', 'status', '--json'])

        # Calls 1..2: --drain and --unpause grant ONLY <HOME>/.config/pod and keep ProtectHome=read-only.
        for cmd in (captured[1], captured[2]):
            self.assertEqual(cmd[0], 'systemd-run')
            self.assertIn('--uid=' + hb.OWNER, cmd)
            self.assertIn('--gid=' + hb.OWNER, cmd)
            self.assertIn('--property=ProtectSystem=strict', cmd)
            self.assertIn('--property=ProtectHome=read-only', cmd)
            self.assertIn('--property=NoNewPrivileges=yes', cmd)
            self.assertIn('--property=CapabilityBoundingSet=', cmd)
            self.assertIn('--property=PrivateNetwork=yes', cmd)
            rw_props = [a for a in cmd if a.startswith('--property=ReadWritePaths=')]
            self.assertEqual(rw_props, ['--property=ReadWritePaths=' + str(pod_dir)])
            self.assertNotIn('.local/state/pod', ' '.join(rw_props))
            self.assertNotIn('/home/j3w1/.config/pod', ' '.join(rw_props))
            self.assertNotIn('POD_CONFIG_HOME', ' '.join(cmd))
            self.assertNotIn('sk-test-never-leak-1132', ' '.join(cmd))
            sep = cmd.index('--')
            inner = cmd[sep + 1:]
            self.assertEqual(inner[0:4], ['/bin/sh', '-c', inner[2], 'om-pod'])
            self.assertEqual(inner[4], str(home / '.local/bin/pod'))
            self.assertEqual(inner[5], 'models')

        # Call 3: budgeted pre-stop status read uses bounded_read with hard kill teardown.
        budgeted_cmd = captured[3]
        self.assertIn('--property=TimeoutStopFailureMode=kill', budgeted_cmd)
        self.assertEqual([a for a in budgeted_cmd if a.startswith('--property=ReadWritePaths=')], [])

    def test_pod_models_write_fails_closed_when_pod_config_dir_missing_or_symlink(self):
        import om_core as c
        import om_hermes_broker as hb

        home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'owner-home'
        (home / '.config').mkdir(parents=True, mode=0o700)
        with (patch.object(c, 'HOME', home),
              patch.object(om.os, 'geteuid', return_value=0),
              patch.object(hb, 'owner_unit') as run_unit):
            self.assertEqual(om.pod_models('--drain', 'codex', '--owner', om.POD_DRAIN_OWNER),
                             (127, 'pod_config_dir_missing'))
            run_unit.assert_not_called()

            elsewhere = home / 'other'
            elsewhere.mkdir(mode=0o700)
            (home / '.config/pod').symlink_to(elsewhere, target_is_directory=True)
            self.assertEqual(om.pod_models('--drain', 'codex', '--owner', om.POD_DRAIN_OWNER),
                             (127, 'pod_config_dir_missing'))
            run_unit.assert_not_called()

    def test_claim_and_reconcile_pod_drain_hold_journal_fixed_reason_codes(self):
        import om_admin_store as st
        import om_decisions as decisions
        import om_owner_requests as oq

        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = st.Store(tmp / 'admin', anchor=tmp / 'anchor')
        store.init()
        store.update_state(lambda s: s.update(
            mode='normal', epoch=1, setup={'at': '2026-12-15T00:00:00+00:00', 'by': 'owner', 'journal': 'j1', 'release': '5.0.459'}))
        now = 1_797_300_000.0
        admin = om_admin.Admin(store, registered=('os',), wall=lambda: now)
        requests = oq.Requests(store, clock=lambda: now)
        effect = decisions.confirm_row('dev.orca.maintain', {'action': 'restart', 'drain': True})[1]

        def make_drain_card(ref):
            return requests.create(
                kind='decision',
                reference=ref,
                question='Confirm DRAINED restart.',
                options=['Approve', 'Decline'],
                thread={'project': 'os', 'task': 'drained-test', 'route': 'admin',
                        'run': 'run_1', 'handle': 'term_1'},
                source={'kind': 'standing-role', 'role': 'director', 'run': 'run_1'},
                epoch=1,
                expires_in_s=3600,
                decision={
                    'type': 'confirm',
                    'capability': 'dev.orca.maintain',
                    'args': {'action': 'restart', 'drain': True},
                    'effect': effect,
                    'reason': 'Update Orca after reboot.',
                    'proposer': {'role': 'director', 'project': 'os', 'run': 'run_1',
                                 'terminal': 'term_1', 'worktree': '/home/j3w1/dev/os'},
                    'binding': {'down': False, 'runtime': 'rt-1', 'count': 1,
                                'names': ['Director'], 'digest': 'sha256:' + 'a' * 64},
                },
            )

        empty_status = json.dumps({
            'schema': 'pod-models/v1',
            'status': {'preferences': {
                'status': 'ok', 'paused_agents': [], 'paused_meta': {},
                'soft_drained_agents': [], 'soft_drained_meta': {},
            }},
        })

        # 1. --drain fails with rc=1 and sensitive stderr text -> logs fixed reason + rc, never leaks stderr.
        card1 = make_drain_card('ref-write-fail')
        def fail_write(*words):
            if words == ('status', '--json'):
                return 0, empty_status
            return 1, 'OSError: [Errno 30] Read-only file system SECRET-TOKEN-XYZ'

        with (patch.object(om, 'pod_models', side_effect=fail_write),
              self.assertLogs('om_orca_maintenance', level='WARNING') as logs):
            with self.assertRaises(oq.Refused) as err:
                om.claim_pod_drain_card(admin, requests, card1)
        self.assertEqual(err.exception.journal_field, 'drain_pod_hold.pod_hold_write')
        self.assertEqual(err.exception.journal_message, 'pod_hold_write_failed')
        self.assertEqual(logs.output, [
            'WARNING:om_orca_maintenance:om-standing-admission: role=relay checkpoint=drain_pod_hold '
            'proof=pod_hold_write reason=pod_hold_write_failed rc=1',
        ])
        self.assertNotIn('SECRET-TOKEN-XYZ', '\n'.join(logs.output))
        saved1 = requests.get(card1['id'])
        self.assertEqual((saved1['state'], saved1['card']['status']), ('closed', 'refused'))
        self.assertEqual(saved1['delivery']['detail'], 'No DRAINED card was sent: Pod did not verify the DRAINED '
                         'dispatch hold. Ask for a new card.')
        om._pod_hold_path(store).unlink(missing_ok=True)

        # 2. Missing pod config dir -> logs pod_config_dir_missing rc=127.
        card2 = make_drain_card('ref-dir-missing')
        def missing_dir(*words):
            if words == ('status', '--json'):
                return 0, empty_status
            return 127, 'pod_config_dir_missing'

        with (patch.object(om, 'pod_models', side_effect=missing_dir),
              self.assertLogs('om_orca_maintenance', level='WARNING') as logs):
            with self.assertRaises(oq.Refused) as err:
                om.claim_pod_drain_card(admin, requests, card2)
        self.assertEqual(err.exception.journal_message, 'pod_config_dir_missing')
        self.assertEqual(logs.output, [
            'WARNING:om_orca_maintenance:om-standing-admission: role=relay checkpoint=drain_pod_hold '
            'proof=pod_hold_write reason=pod_config_dir_missing rc=127',
        ])
        om._pod_hold_path(store).unlink(missing_ok=True)

        # 3. Initial status read fails with non-zero rc -> logs pod_hold_status_failed rc=1.
        card3 = make_drain_card('ref-status-fail')
        with (patch.object(om, 'pod_models', return_value=(1, 'unshare: Operation not permitted')),
              self.assertLogs('om_orca_maintenance', level='WARNING') as logs):
            with self.assertRaises(oq.Refused) as err:
                om.claim_pod_drain_card(admin, requests, card3)
        self.assertEqual(err.exception.journal_field, 'drain_pod_hold.pod_hold_readback_before')
        self.assertEqual(err.exception.journal_message, 'pod_hold_status_failed')
        self.assertEqual(logs.output, [
            'WARNING:om_orca_maintenance:om-standing-admission: role=relay checkpoint=drain_pod_hold '
            'proof=pod_hold_readback_before reason=pod_hold_status_failed rc=1',
        ])

        # 4. Status returns incomplete JSON -> logs pod_hold_readback_invalid.
        card4 = make_drain_card('ref-status-bad')
        with (patch.object(om, 'pod_models', return_value=(0, '{}')),
              self.assertLogs('om_orca_maintenance', level='WARNING') as logs):
            with self.assertRaises(oq.Refused) as err:
                om.claim_pod_drain_card(admin, requests, card4)
        self.assertEqual(err.exception.journal_message, 'pod_hold_readback_invalid')
        self.assertEqual(logs.output, [
            'WARNING:om_orca_maintenance:om-standing-admission: role=relay checkpoint=drain_pod_hold '
            'proof=pod_hold_readback_before reason=pod_hold_readback_invalid',
        ])

        # 5. Existing provider hold -> logs pod_hold_existing_provider_hold.
        card5 = make_drain_card('ref-existing-hold')
        existing_status = json.dumps({
            'schema': 'pod-models/v1',
            'status': {'preferences': {
                'status': 'ok', 'paused_agents': ['codex'],
                'paused_meta': {'codex': {'agent': 'codex', 'owner': 'ce-dev-drain', 'reason': 'busy', 'ttl': None, 'until': None}},
                'soft_drained_agents': [], 'soft_drained_meta': {},
            }},
        })
        with (patch.object(om, 'pod_models', return_value=(0, existing_status)),
              self.assertLogs('om_orca_maintenance', level='WARNING') as logs):
            with self.assertRaises(oq.Refused) as err:
                om.claim_pod_drain_card(admin, requests, card5)
        self.assertEqual(err.exception.journal_message, 'pod_hold_existing_provider_hold')
        self.assertEqual(logs.output, [
            'WARNING:om_orca_maintenance:om-standing-admission: role=relay checkpoint=drain_pod_hold '
            'proof=pod_hold_readback_before reason=pod_hold_existing_provider_hold',
        ])

        # 6. Post-write readback does not verify holds -> logs pod_hold_verify_failed.
        card6 = make_drain_card('ref-verify-fail')
        with (patch.object(om, 'pod_models', side_effect=lambda *w: (0, empty_status) if w == ('status', '--json') else (0, '')),
              self.assertLogs('om_orca_maintenance', level='WARNING') as logs):
            with self.assertRaises(oq.Refused) as err:
                om.claim_pod_drain_card(admin, requests, card6)
        self.assertEqual(err.exception.journal_field, 'drain_pod_hold.pod_hold_verify')
        self.assertEqual(err.exception.journal_message, 'pod_hold_verify_failed')
        self.assertEqual(logs.output, [
            'WARNING:om_orca_maintenance:om-standing-admission: role=relay checkpoint=drain_pod_hold '
            'proof=pod_hold_verify reason=pod_hold_verify_failed',
        ])
        om._pod_hold_path(store).unlink(missing_ok=True)

        # 7. Reconcile logs pod_hold_release_failed when --unpause fails, and logs nothing while active.
        held_card = make_drain_card('ref-reconcile')
        held_meta = {
            agent: {'agent': agent, 'owner': om.POD_DRAIN_OWNER,
                    'reason': om._pod_hold_reason(held_card['id']), 'ttl': 3600,
                    'until': '2099-01-01T00:00:00Z'}
            for agent in om.POD_DRAIN_AGENTS
        }
        held_status = json.dumps({
            'schema': 'pod-models/v1',
            'status': {'preferences': {
                'status': 'ok', 'paused_agents': [], 'paused_meta': {},
                'soft_drained_agents': list(om.POD_DRAIN_AGENTS), 'soft_drained_meta': held_meta,
            }},
        })
        st.write_atomic(om._pod_hold_path(store), st.canonical({
            'card': held_card['id'], 'epoch': 1, 'ttl': 3600, 'holds': held_meta,
        }))
        with (patch.object(admin, '_active_drain_hold', return_value=held_card),
              self.assertNoLogs('om_orca_maintenance', level='WARNING')):
            om.reconcile_pod_drain_hold(admin)

        def fail_unpause(*words):
            if words == ('status', '--json'):
                return 0, held_status
            return 2, 'pool_hold_owned'

        with (patch.object(admin, '_active_drain_hold', return_value=None),
              patch.object(om, 'pod_models', side_effect=fail_unpause),
              self.assertLogs('om_orca_maintenance', level='WARNING') as logs):
            om.reconcile_pod_drain_hold(admin)
        self.assertEqual(logs.output, [
            'WARNING:om_orca_maintenance:om-standing-admission: role=relay checkpoint=drain_pod_hold_release '
            'proof=pod_hold_unpause reason=pod_hold_release_failed rc=2',
        ])

    def test_pod_models_writes_pass_task_deadline_ns_bounding_runtime_max_sec(self):
        import types
        import om_core as c
        import om_hermes_broker as hb

        home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'owner-home'
        pod_dir = home / '.config/pod'
        pod_dir.mkdir(parents=True, mode=0o700)
        captured = []

        def fake_run(argv, **kwargs):
            captured.append((list(argv), kwargs.get('timeout')))
            return types.SimpleNamespace(returncode=0, stdout=b'ok\n', stderr=b'')

        with (patch.object(c, 'HOME', home),
              patch.object(om.os, 'geteuid', return_value=0),
              patch.object(hb.subprocess, 'run', side_effect=fake_run)):
            self.assertEqual(om.pod_models('status', '--json')[0], 0)
            self.assertEqual(
                om.pod_models('--drain', 'codex', '--owner', om.POD_DRAIN_OWNER,
                              '--reason', 'DRAINED card oq-1 out', '--ttl', '600')[0], 0)
            self.assertEqual(om.pod_models('--unpause', 'codex', '--owner', om.POD_DRAIN_OWNER)[0], 0)

        self.assertEqual(len(captured), 3)
        read_argv, _ = captured[0]
        self.assertFalse(any(a.startswith('--property=ExecCondition=') for a in read_argv))

        for write_argv, run_timeout in (captured[1], captured[2]):
            runtime_props = [a for a in write_argv if a.startswith('--property=RuntimeMaxSec=')]
            start_props = [a for a in write_argv if a.startswith('--property=TimeoutStartSec=')]
            cond_props = [a for a in write_argv if a.startswith('--property=ExecCondition=')]
            self.assertEqual(len(runtime_props), 1)
            self.assertEqual(len(start_props), 1)
            self.assertEqual(len(cond_props), 1)
            runtime_s = float(runtime_props[0].split('=', 2)[2])
            start_s = float(start_props[0].split('=', 2)[2])
            self.assertGreater(runtime_s, 0.0)
            self.assertLessEqual(runtime_s, 15.0)
            self.assertGreater(start_s, 0.0)
            self.assertLessEqual(start_s, 15.0)
            self.assertIsNotNone(run_timeout)
            self.assertGreater(run_timeout, 0.0)
            self.assertLessEqual(run_timeout, 15.0)

    def test_pod_models_read_cleanup_unknown_and_timeout_expired(self):
        import subprocess
        import om_admin_store as st
        import om_core as c
        import om_decisions as decisions
        import om_hermes_broker as hb
        import om_owner_requests as oq
        from om_admin_exec import StepError

        home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'owner-home'
        pod_dir = home / '.config/pod'
        pod_dir.mkdir(parents=True, mode=0o700)

        # 1. ReadCleanupUnknown surfaces 'read_cleanup_unknown' explicitly, even if pre_stop_budget expired.
        clock_now = [100.0]
        budget = om.WaitBudget(10, lambda: clock_now[0], lambda **_: None)

        def raise_cleanup_and_expire(*_a, **_kw):
            clock_now[0] = 200.0
            raise hb.ReadCleanupUnknown('om-hermes-observe-aabbccddeeff')

        with (patch.object(c, 'HOME', home),
              patch.object(om.os, 'geteuid', return_value=0),
              patch.object(hb, 'owner_unit', side_effect=raise_cleanup_and_expire)):
            self.assertEqual(om.pod_models('status', '--json'), (127, 'read_cleanup_unknown'))
            clock_now[0] = 100.0
            with budget.scope():
                self.assertEqual(om.pod_models('status', '--json'), (127, 'read_cleanup_unknown'))
            clock_now[0] = 100.0
            with budget.scope():
                with self.assertRaises(om._PodHoldError) as hold_err:
                    om._pod_holds()
                self.assertEqual(hold_err.exception.reason, 'read_cleanup_unknown')
                self.assertEqual(hold_err.exception.rc, 127)
                self.assertIn('read_cleanup_unknown', str(hold_err.exception))

        # 2. TimeoutExpired: unbudgeted and write return (127, 'TimeoutExpired'); budgeted respects remaining/expire.
        with (patch.object(c, 'HOME', home),
              patch.object(om.os, 'geteuid', return_value=0),
              patch.object(hb, 'owner_unit', side_effect=subprocess.TimeoutExpired('om-hermes-observe-111122223333', 15))):
            self.assertEqual(om.pod_models('status', '--json'), (127, 'TimeoutExpired'))
            self.assertEqual(om.pod_models('--drain', 'codex', '--owner', om.POD_DRAIN_OWNER), (127, 'TimeoutExpired'))
            live_budget = om.WaitBudget(60, lambda: 100.0, lambda **_: None)
            with live_budget.scope():
                self.assertEqual(om.pod_models('status', '--json'), (127, 'TimeoutExpired'))

        clock_to = [100.0]
        expiring_budget = om.WaitBudget(10, lambda: clock_to[0], lambda **_: None)

        def timeout_and_expire(*_a, **_kw):
            clock_to[0] = 200.0
            raise subprocess.TimeoutExpired('om-hermes-observe-111122223333', 10)

        with (patch.object(c, 'HOME', home),
              patch.object(om.os, 'geteuid', return_value=0),
              patch.object(hb, 'owner_unit', side_effect=timeout_and_expire),
              expiring_budget.scope()):
            with self.assertRaises(om.WaitExpired):
                om.pod_models('status', '--json')

        # 3. claim_pod_drain_card logs and refuses with reason=read_cleanup_unknown rc=127.
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = st.Store(tmp / 'admin', anchor=tmp / 'anchor')
        store.init()
        store.update_state(lambda s: s.update(
            mode='normal', epoch=1, setup={'at': '2026-12-15T00:00:00+00:00', 'by': 'owner', 'journal': 'j1', 'release': '5.0.475'}))
        now = 1_797_300_000.0
        admin = om_admin.Admin(store, registered=('os',), wall=lambda: now)
        requests = oq.Requests(store, clock=lambda: now)
        effect = decisions.confirm_row('dev.orca.maintain', {'action': 'restart', 'drain': True})[1]
        card = requests.create(
            kind='decision',
            reference='ref-cleanup-unknown',
            question='Confirm DRAINED restart.',
            options=['Approve', 'Decline'],
            thread={'project': 'os', 'task': 'drained-test', 'route': 'admin',
                    'run': 'run_1', 'handle': 'term_1'},
            source={'kind': 'standing-role', 'role': 'director', 'run': 'run_1'},
            epoch=1,
            expires_in_s=3600,
            decision={
                'type': 'confirm',
                'capability': 'dev.orca.maintain',
                'args': {'action': 'restart', 'drain': True},
                'effect': effect,
                'reason': 'Restart Orca.',
                'proposer': {'role': 'director', 'project': 'os', 'run': 'run_1',
                             'terminal': 'term_1', 'worktree': '/home/j3w1/dev/os'},
                'binding': {'down': False, 'runtime': 'rt-1', 'count': 1,
                            'names': ['Director'], 'digest': 'sha256:' + 'a' * 64},
            },
        )
        real_pod_models = om.pod_models

        def pod_models_as_root(*words):
            with patch.object(om.os, 'geteuid', return_value=0):
                return real_pod_models(*words)

        with (patch.object(c, 'HOME', home),
              patch.object(om, 'pod_models', side_effect=pod_models_as_root),
              patch.object(hb, 'owner_unit', side_effect=hb.ReadCleanupUnknown('om-hermes-observe-aabbccddeeff')),
              self.assertLogs('om_orca_maintenance', level='WARNING') as logs):
            with self.assertRaises(oq.Refused) as err:
                om.claim_pod_drain_card(admin, requests, card)
        self.assertEqual(err.exception.journal_field, 'drain_pod_hold.pod_hold_readback_before')
        self.assertEqual(err.exception.journal_message, 'read_cleanup_unknown')
        self.assertIn('read_cleanup_unknown', str(err.exception))
        self.assertEqual(logs.output, [
            'WARNING:om_orca_maintenance:om-standing-admission: role=relay checkpoint=drain_pod_hold '
            'proof=pod_hold_readback_before reason=read_cleanup_unknown rc=127',
        ])

        # 4. verify_drain_stop in maintain_step surfaces read_cleanup_unknown in StepError even if budget expired.
        instruction = step('update', wait_minutes=1)
        digest = 'sha256:' + 'a' * 64
        instruction['args']['drain'] = True
        instruction['facts'].update(drain=True, drain_digest=digest)
        op_id = instruction['op']
        plan = {'facts': instruction['facts']}
        instruction['plan_digest'] = st.digest(plan)
        store.create({
            'id': op_id, 'capability': 'dev.orca.maintain', 'epoch': 1, 'state': 'running',
            'args': instruction['args'], 'plan': plan, 'plan_digest': instruction['plan_digest'],
            'drain_card': {'id': card['id'], 'binding': {'down': False, 'runtime': 'rt-1', 'count': 1,
                                                         'names': ['Director'], 'digest': digest}},
        })
        st.write_atomic(om._pod_hold_path(store), st.canonical({
            'card': card['id'], 'epoch': 1, 'ttl': 3600,
            'holds': {
                agent: {'agent': agent, 'owner': om.POD_DRAIN_OWNER,
                        'reason': om._pod_hold_reason(card['id']), 'ttl': 3600,
                        'until': '2099-01-01T00:00:00Z'}
                for agent in om.POD_DRAIN_AGENTS
            },
        }))
        step_clock = [now]

        def cleanup_unknown_and_expire_step(*_a, **_kw):
            step_clock[0] = now + 7200.0
            raise hb.ReadCleanupUnknown('om-hermes-observe-aabbccddeeff')

        with (patch.object(c, 'HOME', home),
              patch.object(om, 'pod_models', side_effect=pod_models_as_root),
              patch.object(om, '_assert_no_stage_d_hold'),
              patch.object(om, 'root_binding', return_value=None),
              patch.object(om, 'live'),
              patch.object(om, 'interrupted', return_value=False),
              patch.object(om, 'already', return_value=None),
              patch.object(hb, 'owner_unit', side_effect=cleanup_unknown_and_expire_step)):
            with self.assertRaises(StepError) as step_err:
                om._maintain_step(instruction, read=lambda *_: {'ok': True, 'result': {}},
                                  store=store, sleep=lambda _: None,
                                  clock=lambda: step_clock[0], wait_clock=lambda: step_clock[0])
        self.assertEqual((step_err.exception.code, step_err.exception.definite), ('drain_card', True))
        self.assertIn('read_cleanup_unknown', str(step_err.exception))

    def test_pod_hold_release_failures_with_raise_on_failure_and_unpause_verify(self):
        import om_admin_store as st
        import om_decisions as decisions
        import om_owner_requests as oq

        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = st.Store(tmp / 'admin', anchor=tmp / 'anchor')
        store.init()
        store.update_state(lambda s: s.update(
            mode='normal', epoch=1, setup={'at': '2026-12-15T00:00:00+00:00', 'by': 'owner', 'journal': 'j1', 'release': '5.0.475'}))
        now = 1_797_300_000.0
        admin = om_admin.Admin(store, registered=('os',), wall=lambda: now)
        requests = oq.Requests(store, clock=lambda: now)
        effect = decisions.confirm_row('dev.orca.maintain', {'action': 'restart', 'drain': True})[1]

        def make_drain_card(ref):
            return requests.create(
                kind='decision',
                reference=ref,
                question='Confirm DRAINED restart.',
                options=['Approve', 'Decline'],
                thread={'project': 'os', 'task': 'drained-test', 'route': 'admin',
                        'run': 'run_1', 'handle': 'term_1'},
                source={'kind': 'standing-role', 'role': 'director', 'run': 'run_1'},
                epoch=1,
                expires_in_s=3600,
                decision={
                    'type': 'confirm',
                    'capability': 'dev.orca.maintain',
                    'args': {'action': 'restart', 'drain': True},
                    'effect': effect,
                    'reason': 'Restart Orca.',
                    'proposer': {'role': 'director', 'project': 'os', 'run': 'run_1',
                                 'terminal': 'term_1', 'worktree': '/home/j3w1/dev/os'},
                    'binding': {'down': False, 'runtime': 'rt-1', 'count': 1,
                                'names': ['Director'], 'digest': 'sha256:' + 'a' * 64},
                },
            )

        prior_card = make_drain_card('ref-prior')
        prior_meta = {
            agent: {'agent': agent, 'owner': om.POD_DRAIN_OWNER,
                    'reason': om._pod_hold_reason(prior_card['id']), 'ttl': 3600,
                    'until': '2099-01-01T00:00:00Z'}
            for agent in om.POD_DRAIN_AGENTS
        }
        prior_status = json.dumps({
            'schema': 'pod-models/v1',
            'status': {'preferences': {
                'status': 'ok', 'paused_agents': [], 'paused_meta': {},
                'soft_drained_agents': list(om.POD_DRAIN_AGENTS), 'soft_drained_meta': prior_meta,
            }},
        })
        st.write_atomic(om._pod_hold_path(store), st.canonical({
            'card': prior_card['id'], 'epoch': 1, 'ttl': 3600, 'holds': prior_meta,
        }))

        # 1. raise_on_failure=True at pod_hold_release_prior when --unpause exits non-zero.
        new_card1 = make_drain_card('ref-new-1')
        with (patch.object(admin, '_active_drain_hold', return_value=None),
              patch.object(om, 'pod_models', side_effect=lambda *w: (0, prior_status) if w == ('status', '--json') else (2, 'pool_hold_owned')),
              self.assertLogs('om_orca_maintenance', level='WARNING') as logs):
            with self.assertRaises(oq.Refused) as err:
                om.claim_pod_drain_card(admin, requests, new_card1)
        self.assertEqual(err.exception.journal_field, 'drain_pod_hold.pod_hold_release_prior')
        self.assertEqual(err.exception.journal_message, 'pod_hold_release_failed')
        self.assertEqual(logs.output, [
            'WARNING:om_orca_maintenance:om-standing-admission: role=relay checkpoint=drain_pod_hold '
            'proof=pod_hold_release_prior reason=pod_hold_release_failed rc=2',
        ])
        self.assertTrue(om._pod_hold_path(store).exists())

        # 2. raise_on_failure=True at pod_hold_release_prior when --unpause fails with pod_config_dir_missing.
        new_card2 = make_drain_card('ref-new-2')
        with (patch.object(admin, '_active_drain_hold', return_value=None),
              patch.object(om, 'pod_models', side_effect=lambda *w: (0, prior_status) if w == ('status', '--json') else (127, 'pod_config_dir_missing')),
              self.assertLogs('om_orca_maintenance', level='WARNING') as logs):
            with self.assertRaises(oq.Refused) as err:
                om.claim_pod_drain_card(admin, requests, new_card2)
        self.assertEqual(err.exception.journal_field, 'drain_pod_hold.pod_hold_release_prior')
        self.assertEqual(err.exception.journal_message, 'pod_config_dir_missing')
        self.assertEqual(logs.output, [
            'WARNING:om_orca_maintenance:om-standing-admission: role=relay checkpoint=drain_pod_hold '
            'proof=pod_hold_release_prior reason=pod_config_dir_missing rc=127',
        ])

        # 3. raise_on_failure=True at pod_hold_release_prior when --unpause exits 0 but verify readback still shows holds.
        new_card3 = make_drain_card('ref-new-3')
        with (patch.object(admin, '_active_drain_hold', return_value=None),
              patch.object(om, 'pod_models', side_effect=lambda *w: (0, prior_status) if w == ('status', '--json') else (0, '')),
              self.assertLogs('om_orca_maintenance', level='WARNING') as logs):
            with self.assertRaises(oq.Refused) as err:
                om.claim_pod_drain_card(admin, requests, new_card3)
        self.assertEqual(err.exception.journal_field, 'drain_pod_hold.pod_hold_release_prior')
        self.assertEqual(err.exception.journal_message, 'pod_hold_release_failed')
        self.assertEqual(logs.output, [
            'WARNING:om_orca_maintenance:om-standing-admission: role=relay checkpoint=drain_pod_hold '
            'proof=pod_hold_release_prior reason=pod_hold_release_failed',
        ])
        self.assertTrue(om._pod_hold_path(store).exists())

        # 4. reconcile_pod_drain_hold (raise_on_failure=False) logs pod_hold_unpause_verify when --unpause exits 0 but holds remain.
        with (patch.object(admin, '_active_drain_hold', return_value=None),
              patch.object(om, 'pod_models', side_effect=lambda *w: (0, prior_status) if w == ('status', '--json') else (0, '')),
              self.assertLogs('om_orca_maintenance', level='WARNING') as logs):
            om.reconcile_pod_drain_hold(admin)
        self.assertEqual(logs.output, [
            'WARNING:om_orca_maintenance:om-standing-admission: role=relay checkpoint=drain_pod_hold_release '
            'proof=pod_hold_unpause_verify reason=pod_hold_release_failed',
        ])
        self.assertTrue(om._pod_hold_path(store).exists())


class Issue1170PodDrainHoldTests(unittest.TestCase):
    """Regression tests for #1170 (Pod coordinator drain holds, handoff, restoration, and notices)."""

    def setUp(self):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(om_admin, 'POLICY', root / 'admin.json'))

    @staticmethod
    def _pod_status_json(paused=None, drained=None):
        paused = paused or {}
        drained = drained or {}
        return json.dumps({
            'schema': 'pod-models/v1',
            'status': {'preferences': {
                'status': 'ok',
                'paused_agents': list(paused),
                'paused_meta': paused,
                'soft_drained_agents': list(drained),
                'soft_drained_meta': drained,
            }},
        })

    @staticmethod
    def _pod_editor(clock, paused=None, drained=None):
        """Simulator enforcing Pod's real pool_hold_owned owner-overwrite check."""
        paused_map = dict(paused or {})
        drained_map = dict(drained or {})
        calls = []
        snapshots = []

        def is_active(entry):
            if not isinstance(entry, dict):
                return False
            until = entry.get('until')
            if until is None:
                return True
            inst = om_orca_window._instant(until)
            return inst is not None and inst > clock()

        def pod_models(*words):
            calls.append(words)
            if words == ('status', '--json'):
                return 0, Issue1170PodDrainHoldTests._pod_status_json(paused_map, drained_map)
            drain_agents, unpause_agents = [], []
            owner = reason = ttl = None
            i = 0
            while i < len(words):
                w = words[i]
                if w == '--drain':
                    drain_agents.append(words[i + 1]); i += 2
                elif w == '--unpause':
                    unpause_agents.append(words[i + 1]); i += 2
                elif w == '--owner':
                    owner = words[i + 1]; i += 2
                elif w == '--reason':
                    reason = words[i + 1]; i += 2
                elif w == '--ttl':
                    ttl = int(words[i + 1]); i += 2
                else:
                    i += 1
            for agent in drain_agents:
                for table in (paused_map, drained_map):
                    existing = table.get(agent)
                    if is_active(existing) and existing.get('owner') is not None and existing.get('owner') != owner:
                        return 1, f'pool_hold_owned: The {agent} hold is owned by {existing["owner"]}.'
                paused_map.pop(agent, None)
                drained_map[agent] = {
                    'agent': agent, 'owner': owner, 'reason': reason, 'ttl': ttl,
                    'until': om_orca_window.utc(int(clock()) + ttl) if ttl is not None else None,
                }
            for agent in unpause_agents:
                for table in (paused_map, drained_map):
                    existing = table.get(agent)
                    if is_active(existing) and existing.get('owner') is not None and existing.get('owner') != owner:
                        return 1, f'pool_hold_owned: The {agent} hold is owned by {existing["owner"]}.'
                paused_map.pop(agent, None)
                drained_map.pop(agent, None)
            snapshots.append({a: dict(v) for a, v in drained_map.items()})
            return 0, ''

        return pod_models, paused_map, drained_map, calls, snapshots

    @staticmethod
    def _make_drain_card(admin, requests, ref='drain-handoff-1'):
        import om_decisions as decisions
        effect = decisions.confirm_row('dev.orca.maintain', {'action': 'restart', 'drain': True})[1]
        return requests.create(
            kind='decision',
            reference=ref,
            question='Confirm DRAINED restart.',
            options=['Approve', 'Decline'],
            thread={'project': 'os', 'task': 'drained-test', 'route': 'admin',
                    'run': 'run_1', 'handle': 'term_1'},
            source={'kind': 'standing-role', 'role': 'director', 'run': 'run_1'},
            epoch=admin.state()['epoch'],
            expires_in_s=300,
            decision={
                'type': 'confirm',
                'capability': 'dev.orca.maintain',
                'args': {'action': 'restart', 'drain': True},
                'effect': effect,
                'reason': 'Update Orca after reboot.',
                'proposer': {'role': 'director', 'project': 'os', 'run': 'run_1',
                             'terminal': 'term_1', 'worktree': '/home/j3w1/dev/os'},
                'binding': {'down': False, 'runtime': 'rt-1', 'count': 1,
                            'names': ['Director'], 'digest': 'sha256:' + 'a' * 64},
            },
        )

    def test_slice_a_refuses_partial_adoption_and_card_handoff_stays_fail_closed(self):
        import om_owner_requests as oq
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(
                mode='normal', epoch=1,
                setup={'at': '2026-12-15T00:00:00+00:00', 'by': 'owner', 'journal': 'j1', 'release': '5.0.487'}))
            clock = Clock()
            admin = om_admin.Admin(store, registered=('os',), wall=clock)
            requests = oq.Requests(store, clock=clock)
            pod_models, _, drained_map, calls, _ = self._pod_editor(clock)

            with patch.object(om, 'pod_models', side_effect=pod_models):
                # 1. Active om-drain hold causes claim_pod_drain_card to refuse fail-closed (no handoff in Slice A).
                res = om._acquire_maint_pod_hold(store, 'op-drain-a', 1800, clock=clock)
                self.assertEqual(res['state'], 'held')
                card = self._make_drain_card(admin, requests, ref='drain-refuse-slice-a')
                with self.assertRaises(oq.Refused) as ref_err:
                    om.claim_pod_drain_card(admin, requests, card)
                self.assertEqual(ref_err.exception.journal_message, 'pod_hold_existing_provider_hold')

                # 2. A second drain whose window is covered by the existing full drain preserves it without mutating Pod.
                calls.clear()
                pres = om._acquire_maint_pod_hold(store, 'op-drain-b', 600, clock=clock, required_until=clock() + 600)
                self.assertEqual(pres['state'], 'preserved')
                self.assertTrue(pres['adopted'])
                self.assertFalse(any('--drain' in c for c in calls))

                # 3. A second drain requesting a longer window than an existing drain is refused (resume first).
                with self.assertRaises(ex.StepError) as short_err:
                    om._acquire_maint_pod_hold(store, 'op-drain-c', 3600, clock=clock, required_until=clock() + 3600)
                self.assertEqual(short_err.exception.code, 'hold')

                # 4. Partial prior om-drain hold (missing claude) is refused on a new drain.
                drained_map.pop('claude', None)
                with self.assertRaises(ex.StepError) as part_err:
                    om._acquire_maint_pod_hold(store, 'op-drain-d', 600, clock=clock, required_until=clock() + 600)
                self.assertEqual(part_err.exception.code, 'hold')
                self.assertIn('partial', str(part_err.exception))

    def test_criterion_1_continuous_covered_until_across_all_inspect_states_and_preserved_final_check(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            clock.now = 2000
            # All 3 providers held by foreign owners (no maint-pod-hold.json -> state='none').
            foreign_all = {
                'codex': {'agent': 'codex', 'owner': 'ce-quota', 'reason': 'q1', 'ttl': 5000,
                          'until': om_orca_window.utc(7000)},
                'claude': {'agent': 'claude', 'owner': 'ce-quota', 'reason': 'q2', 'ttl': 2500,
                           'until': om_orca_window.utc(4500)},
                'antigravity': {'agent': 'antigravity', 'owner': 'ce-quota', 'reason': 'q3', 'ttl': 4000,
                                'until': om_orca_window.utc(6000)},
            }
            pod_models, _, drained_map, _, _ = self._pod_editor(clock, drained=foreign_all)
            with patch.object(om, 'pod_models', side_effect=pod_models):
                insp_none = om._inspect_maint_pod_hold(store, now=clock())
                self.assertEqual(insp_none['state'], 'none')
                self.assertEqual(set(insp_none['covered_agents']), set(om.POD_DRAIN_AGENTS))
                self.assertEqual(insp_none['covered_until'], 4500.0)
                # Write an expired receipt while foreign holds still cover all 3 -> state='expired' still carries covered_until.
                om_admin.st.write_atomic(om._maint_pod_hold_path(store),
                                         om_admin.st.canonical({'op': 'op-old111111111', 'agents': ['codex'], 'state': 'held'}))
                insp_exp = om._inspect_maint_pod_hold(store, now=clock())
                self.assertEqual(insp_exp['state'], 'expired')
                self.assertEqual(insp_exp['covered_until'], 4500.0)
                om._maint_pod_hold_path(store).unlink()

            # During drain final check, if a preserved foreign hold shortens below `until`, drain refuses.
            op = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 30}, 'plan': {'facts': {'action': 'drain'}},
            })
            orca = FakeOrca()
            status_calls = [0]

            def pod_shortens_before_final(*words):
                if words == ('status', '--json'):
                    status_calls[0] += 1
                    if status_calls[0] >= 3:
                        # Before final_check, foreign hold on claude was replaced with a shorter expiry (< until=3800).
                        drained_map['claude']['until'] = om_orca_window.utc(3000)
                return pod_models(*words)

            with (patch.object(om, 'pod_models', side_effect=pod_shortens_before_final),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch'),
                  self.assertRaises(ex.StepError) as err):
                om.maintain_step(
                    {'op': op['id'], 'args': {'action': 'drain', 'hold_minutes': 30}, 'facts': {'action': 'drain'}},
                    read=orca, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertEqual(err.exception.code, 'hold')
            self.assertIn('expired before the requested window', str(err.exception))

    def test_criterion_2_authority_and_deadline_rechecked_after_intent_and_after_final_pod_read(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            pod_models, _, drained_map, calls, _ = self._pod_editor(clock)
            # 1. Authority rechecked AFTER durable intent write (immediately before native --drain).
            auth_calls = [0]

            def fail_on_second_auth():
                auth_calls[0] += 1
                if auth_calls[0] == 2:
                    # Durable intent must already be on disk when the second check runs!
                    self.assertTrue(om._maint_pod_hold_path(store).exists())
                    raise ex.StepError('epoch', 'revoked after intent write', definite=True)

            with patch.object(om, 'pod_models', side_effect=pod_models), self.assertRaises(ex.StepError) as err:
                om._acquire_maint_pod_hold(store, 'op-auth11111111', 1800,
                                           check_authority=fail_on_second_auth, clock=clock)
            self.assertEqual(err.exception.code, 'epoch')
            self.assertEqual(auth_calls[0], 2)
            self.assertFalse(any('--drain' in c for c in calls), 'native --drain must not run after post-intent refusal')
            self.assertEqual(drained_map, {})
            self.assertFalse(om._maint_pod_hold_path(store).exists(), 'provisional intent cleaned up when write never ran')

            # 2. Authority/deadline rechecked AFTER final blocking _inspect_maint_pod_hold read before phase `held`.
            op = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 30}, 'plan': {'facts': {'action': 'drain'}},
            })
            orca = FakeOrca()
            pod_models2, _, drained_map2, _, _ = self._pod_editor(clock)
            real_inspect = om._inspect_maint_pod_hold

            def inspect_then_cancel(st_store, **kw):
                res = real_inspect(st_store, **kw)
                store.update(op['id'], lambda o: o.update(state='cancel-requested'))
                return res

            with (patch.object(om, 'pod_models', side_effect=pod_models2),
                  patch.object(om, '_inspect_maint_pod_hold', side_effect=inspect_then_cancel),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch'),
                  self.assertRaises(ex.StepError) as err2):
                om.maintain_step(
                    {'op': op['id'], 'args': {'action': 'drain', 'hold_minutes': 30}, 'facts': {'action': 'drain'}},
                    read=orca, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertEqual(err2.exception.code, 'cancelled')
            self.assertNotEqual((store.read(op['id']).get('progress') or {}).get('phase'), 'held')
            self.assertEqual(drained_map2, {}, 'aborted drain must release its Pod hold')

    def test_criterion_3_abort_cleanup_recovers_from_durable_intent_and_keeps_definite_false_if_unverified(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            orca = FakeOrca()

            # Case A: _acquire_maint_pod_hold fails on readback AFTER native write -> abort compensation recovers
            # from maint-pod-hold.json and releases the hold cleanly.
            op1 = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 30}, 'plan': {'facts': {'action': 'drain'}},
            })
            pod_models1, _, drained_map1, _, _ = self._pod_editor(clock)
            status_n = [0]

            def fail_readback_once(*words):
                if words == ('status', '--json'):
                    status_n[0] += 1
                    if status_n[0] == 2:
                        return 1, 'transient readback failure'
                return pod_models1(*words)

            with (patch.object(om, 'pod_models', side_effect=fail_readback_once),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch'),
                  self.assertRaises(ex.StepError) as err1):
                om.maintain_step(
                    {'op': op1['id'], 'args': {'action': 'drain', 'hold_minutes': 30}, 'facts': {'action': 'drain'}},
                    read=orca, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertEqual(err1.exception.code, 'hold')
            self.assertEqual(drained_map1, {}, 'abort compensation must recover from durable intent and unpause')
            self.assertFalse(om._maint_pod_hold_path(store).exists())

            # Case B: abort compensation ALSO fails to verify cleanup -> definite=False is retained!
            op2 = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 30}, 'plan': {'facts': {'action': 'drain'}},
            })
            pod_models2, _, drained_map2, _, _ = self._pod_editor(clock)
            status_n2 = [0]

            def fail_after_write_and_cleanup(*words):
                if words == ('status', '--json'):
                    status_n2[0] += 1
                    if status_n2[0] >= 2:
                        return 1, 'pod unavailable after write'
                return pod_models2(*words)

            with (patch.object(om, 'pod_models', side_effect=fail_after_write_and_cleanup),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch'),
                  self.assertRaises(ex.StepError) as err2):
                om.maintain_step(
                    {'op': op2['id'], 'args': {'action': 'drain', 'hold_minutes': 30}, 'facts': {'action': 'drain'}},
                    read=orca, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertEqual(err2.exception.code, 'hold')
            self.assertFalse(err2.exception.definite, 'unverified Pod hold abort cleanup must keep definite=False')
            self.assertTrue(om._maint_pod_hold_path(store).exists())

    def test_native_only_resume_releases_holds_without_receipt(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            pod_models, _, drained_map, _, _ = self._pod_editor(clock)
            with patch.object(om, 'pod_models', side_effect=pod_models):
                om._acquire_maint_pod_hold(store, 'op-drain4444444', 1800, clock=clock)
            # Remove maint-pod-hold.json while native om-drain holds stay active -> resume still releases them.
            om._maint_pod_hold_path(store).unlink()
            op_res = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'resume'}, 'plan': {'facts': {'action': 'resume'}},
            })
            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(ex, 'dispatch')):
                res_out = om.maintain_step(
                    {'op': op_res['id'], 'args': {'action': 'resume'}, 'facts': {'action': 'resume'}},
                    read=FakeOrca(), store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertIn('Pod coordinator dispatch', res_out['verdict'])
            self.assertEqual(drained_map, {}, 'resume must unpause native om-drain holds even without receipt file')

    def test_criterion_6_hold_notice_refreshes_persisted_question_and_dedupes_per_content(self):
        from om_owner_requests import Requests
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            pod_models, _, _, _, _ = self._pod_editor(clock)
            relays = []

            def fake_relay(payload):
                relays.append(payload)
                return {'ok': True, 'message_id': 100 + len(relays)}

            op = store.create({
                'capability': 'dev.orca.maintain', 'state': 'succeeded',
                'epoch': store.state()['epoch'], 'summary': 'Drain Orca',
                'args': {'action': 'drain'},
                'hold': {'paused': [{'id': 'a1', 'name': 'auto 1', 'updatedAt': 'v1'}], 'until': 900, 'adopted': []},
            })
            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om_admin.c, 'config', return_value={'repos': []}),
                  patch.object(om_admin, 'POLICY', root / 'policy.json'),
                  patch.object(om_admin, '_relay_control', side_effect=fake_relay)):
                om._acquire_maint_pod_hold(store, op['id'], 120, clock=clock)
                # Sweep 1: combined automation + Pod hold -> sent once.
                rep1 = om.sweep(store, now=clock())
                self.assertEqual(len(rep1), 1)
                self.assertEqual(len(relays), 1)
                self.assertIn('Orca automations and Pod coordinator dispatch are still held', relays[0]['text_html'])
                req_id = rep1[0]['notice']['request']
                self.assertIn('Orca automations and Pod coordinator dispatch are still held',
                              Requests(store).get(req_id)['question'])

                # Sweep 2 (unchanged): deduped, no second send.
                om.sweep(store, now=clock())
                self.assertEqual(len(relays), 1)

                # Advance past Pod TTL: only automations remain -> persisted question refreshes and delivers once with new dedupe_key.
                clock.sleep(200)
                rep3 = om.sweep(store, now=clock())
                self.assertEqual(len(rep3), 1)
                self.assertEqual(len(relays), 2)
                self.assertNotEqual(relays[0]['dedupe_key'], relays[1]['dedupe_key'])
                self.assertIn('Orca automations are still paused', relays[1]['text_html'])
                self.assertNotIn('Pod coordinator dispatch', relays[1]['text_html'])
                self.assertIn('Orca automations are still paused', Requests(store).get(req_id)['question'])

                # Sweep 4 (unchanged automation-only): deduped, still 2 total sends.
                om.sweep(store, now=clock())
                self.assertEqual(len(relays), 2)

    def test_expired_foreign_entries_ignored_and_short_preserved_hold_refused(self):
        with tempfile.TemporaryDirectory() as d:
            store = om_admin.st.Store(pathlib.Path(d))
            clock = Clock()
            clock.now = 2000
            foreign = {
                'codex': {'agent': 'codex', 'owner': 'ce-quota', 'reason': 'old quota', 'ttl': 60,
                          'until': om_orca_window.utc(1500)},
                'claude': {'agent': 'claude', 'owner': 'ce-quota', 'reason': 'short quota', 'ttl': 100,
                           'until': om_orca_window.utc(2100)},
            }
            pod_models, _, drained_map, _, _ = self._pod_editor(clock, drained=foreign)
            with patch.object(om, 'pod_models', side_effect=pod_models):
                res = om._acquire_maint_pod_hold(store, 'op-drain1', 1800, now=clock())
                self.assertEqual(res['state'], 'held')
                self.assertEqual(set(res['agents']), {'codex', 'antigravity'})
                self.assertEqual(drained_map['codex']['owner'], om.POD_MAINT_OWNER)
                self.assertEqual(drained_map['claude']['owner'], 'ce-quota')
                with self.assertRaises(ex.StepError) as err:
                    om._acquire_maint_pod_hold(store, 'op-drain1', 3600, now=clock(), required_until=5600)
                self.assertEqual(err.exception.code, 'hold')
                self.assertIn('claude', str(err.exception))

    def test_authority_rechecked_under_lock_after_readback_immediately_before_unpause(self):
        with tempfile.TemporaryDirectory() as d:
            store = om_admin.st.Store(pathlib.Path(d))
            clock = Clock()
            pod_models, _, drained_map, _, _ = self._pod_editor(clock)
            order = []

            def tracked_pod_models(*words):
                order.append(('pod', words[0]))
                return pod_models(*words)

            def fail_auth():
                order.append(('auth', 'check'))
                raise ex.StepError('epoch', 'epoch changed', definite=True)

            with patch.object(om, 'pod_models', side_effect=tracked_pod_models):
                om._acquire_maint_pod_hold(store, 'op-drain1', 1800, now=clock())
                order.clear()
                with self.assertRaises(ex.StepError) as err:
                    om._release_maint_pod_hold(store, check_authority=fail_auth, propagate_authority=True)
                self.assertEqual(err.exception.code, 'epoch')
                self.assertEqual(order, [('pod', 'status'), ('auth', 'check')])
                self.assertEqual(set(drained_map), set(om.POD_DRAIN_AGENTS))
                order.clear()
                rel = om._release_maint_pod_hold(store, check_authority=fail_auth, propagate_authority=False)
                self.assertTrue(rel['failed'])
                self.assertEqual(order, [('pod', 'status'), ('auth', 'check')])
                self.assertEqual(set(drained_map), set(om.POD_DRAIN_AGENTS))

    def test_drain_reruns_idle_census_after_pod_hold_refresh_and_waits_if_work_arrives(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            op = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 30}, 'plan': {'facts': {'action': 'drain'}},
            })
            orca = FakeOrca()
            pod_models, _, _, _, _ = self._pod_editor(clock)
            drain_writes = [0]

            def pod_with_arrival(*words):
                if '--drain' in words:
                    drain_writes[0] += 1
                    if drain_writes[0] == 2:
                        orca.terminal('late_turn')
                        orca.busy.add('late_turn')
                return pod_models(*words)

            def on_sleep(sec):
                clock.sleep(sec)
                orca.busy.discard('late_turn')

            with (patch.object(om, 'pod_models', side_effect=pod_with_arrival),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch')):
                out = om.maintain_step(
                    {'op': op['id'], 'args': {'action': 'drain', 'hold_minutes': 30}, 'facts': {'action': 'drain'}},
                    read=orca, store=store, sleep=on_sleep, clock=clock,
                )
            self.assertIn('Nothing in Orca is busy now', out['verdict'])
            self.assertEqual(drain_writes[0], 3)

    def test_status_step_plan_resume_and_sweep_pod_hold_states(self):
        import om_orca
        from om_admin_families import PlanError
        from om_owner_requests import Requests, needs_you
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            pod_models, _, _, _, _ = self._pod_editor(clock)
            base_inv = {'complete': True, 'unknown': [], 'busy': [], 'waiting': [],
                        'idle': [], 'terminals': 0, 'automations': []}
            with (patch.object(om, 'holds', return_value=[]),
                  patch.object(om, 'inventory', return_value=base_inv),
                  patch.object(om, '_store', return_value=store),
                  patch.object(om, 'owner_reader'),
                  patch.object(om_orca, 'policy_state', return_value={'state': 'CURRENT'}),
                  patch.object(u, 'discover', return_value={'version': 'v1'}),
                  patch.object(u, 'public_state', return_value={}),
                  patch.object(om, '_version', return_value='v1')):
                with patch.object(om, 'pod_models', side_effect=pod_models):
                    om._acquire_maint_pod_hold(store, 'op-drain1111111', 300, now=clock())
                    with patch.object(om.time, 'time', side_effect=clock):
                        active_out = om.status_step({})
                        res_plan = om.plan({'action': 'resume'}, {'store': store})
                    self.assertEqual(active_out['data']['holds_state'], 'held')
                    self.assertEqual(active_out['data']['pod_hold']['state'], 'active')
                    self.assertIn('Pod coordinator dispatch is held by OS', active_out['verdict'])
                    self.assertIn('Pod coordinator drain hold', res_plan['notice'])
                    clock.sleep(400)
                    with patch.object(om.time, 'time', side_effect=clock):
                        expired_out = om.status_step({})
                    self.assertEqual(expired_out['data']['holds_state'], 'expired')
                    self.assertEqual(expired_out['data']['pod_hold']['state'], 'expired')
                with patch.object(om, 'pod_models', return_value=(1, 'pod unavailable')):
                    unknown_out = om.status_step({})
                    self.assertEqual(unknown_out['data']['holds_state'], 'unknown')
                    with self.assertRaises(PlanError) as pe:
                        om.plan({'action': 'resume'}, {'store': store})
                    self.assertEqual(pe.exception.code, 'holds_unknown')

            # Pod-only sweep notice emitted and closed on expiry.
            pod_models2, _, _, _, _ = self._pod_editor(clock)
            with (patch.object(om, 'pod_models', side_effect=pod_models2),
                  patch.object(om_admin.c, 'config', return_value={'repos': []}),
                  patch.object(om_admin, 'POLICY', root / 'policy.json'),
                  patch.object(om_admin, '_relay_control', return_value={'ok': True, 'message_id': 77})):
                om._acquire_maint_pod_hold(store, 'op-bbbbbbbb1111', 120, clock=clock)
                rep1 = om.sweep(store, now=clock())
                self.assertEqual(len(rep1), 1)
                self.assertEqual(len(needs_you(Requests(store).rows())), 1)
                clock.sleep(200)
                rep2 = om.sweep(store, now=clock())
                self.assertEqual(rep2, [])
                self.assertEqual(needs_you(Requests(store).rows()), [])

    def test_a1_1_standalone_drain_refuses_while_drained_card_hold_governs(self):
        import om_owner_requests as oq
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(
                mode='normal', epoch=1,
                setup={'at': '2026-12-15T00:00:00+00:00', 'by': 'owner', 'journal': 'j1', 'release': '5.0.487'}))
            clock = Clock()
            admin = om_admin.Admin(store, registered=('os',), wall=clock)
            requests = oq.Requests(store, clock=clock)
            pod_models, _, _, _, _ = self._pod_editor(clock)
            with patch.object(om, 'pod_models', side_effect=pod_models):
                card = self._make_drain_card(admin, requests, ref='drain-a1-1')
                om.claim_pod_drain_card(admin, requests, card)
                with self.assertRaises(ex.StepError) as err:
                    om._acquire_maint_pod_hold(store, 'op-standalone111', 300, clock=clock, required_until=clock() + 300)
            self.assertEqual(err.exception.code, 'hold')
            self.assertIn('DRAINED confirmation card', str(err.exception))

    def test_a1_3_expired_prior_receipt_not_adopted_so_cancelled_drain_releases_own_holds(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            pod_models, _, drained_map, _, _ = self._pod_editor(clock)
            with patch.object(om, 'pod_models', side_effect=pod_models):
                om._acquire_maint_pod_hold(store, 'op-old111111111', 120, clock=clock)
            # Expire the old drain's native holds, leaving only the stale maint-pod-hold.json receipt on disk.
            clock.sleep(300)
            op_new = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 30}, 'plan': {'facts': {'action': 'drain'}},
            })
            orca = FakeOrca()
            real_inspect = om._inspect_maint_pod_hold

            def cancel_during_final_read(st_store, **kw):
                res = real_inspect(st_store, **kw)
                store.update(op_new['id'], lambda o: o.update(state='cancel-requested'))
                return res

            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om, '_inspect_maint_pod_hold', side_effect=cancel_during_final_read),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch'),
                  self.assertRaises(ex.StepError) as err):
                om.maintain_step(
                    {'op': op_new['id'], 'args': {'action': 'drain', 'hold_minutes': 30}, 'facts': {'action': 'drain'}},
                    read=orca, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertEqual(err.exception.code, 'cancelled')
            self.assertEqual(drained_map, {}, 'new drain must not adopt expired prior receipt; abort must release all 3 holds')
            self.assertFalse(om._maint_pod_hold_path(store).exists())

    def test_a1_4_final_held_transition_verifies_cancel_under_store_lock_and_lost_write_is_unsettled(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            orca = FakeOrca()
            pod_models, _, drained_map, _, _ = self._pod_editor(clock)

            # 1. Cancel lands right before the atomic commit_held Store.update -> refused, phase is NOT 'held'.
            op1 = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 30}, 'plan': {'facts': {'action': 'drain'}},
            })
            real_update = store.update

            def cancel_at_commit(ident, fn):
                if getattr(fn, '__name__', '') == 'commit_held':
                    real_update(ident, lambda o: o.update(state='cancel-requested'))
                return real_update(ident, fn)

            with (patch.object(store, 'update', side_effect=cancel_at_commit),
                  patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch'),
                  self.assertRaises(ex.StepError) as err1):
                om.maintain_step(
                    {'op': op1['id'], 'args': {'action': 'drain', 'hold_minutes': 30}, 'facts': {'action': 'drain'}},
                    read=orca, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertEqual(err1.exception.code, 'cancelled')
            self.assertNotEqual((store.read(op1['id']).get('progress') or {}).get('phase'), 'held')
            self.assertEqual(drained_map, {})

            # 2. Lost Store.update on commit_held -> treated as unsettled (definite=False).
            op2 = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 30}, 'plan': {'facts': {'action': 'drain'}},
            })

            def fail_commit(ident, fn):
                if getattr(fn, '__name__', '') == 'commit_held':
                    raise OSError('disk write failed')
                return real_update(ident, fn)

            with (patch.object(store, 'update', side_effect=fail_commit),
                  patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch'),
                  self.assertRaises(ex.StepError) as err2):
                om.maintain_step(
                    {'op': op2['id'], 'args': {'action': 'drain', 'hold_minutes': 30}, 'facts': {'action': 'drain'}},
                    read=orca, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertEqual(err2.exception.code, 'progress')
            self.assertFalse(err2.exception.definite, 'lost held phase write must remain unsettled (definite=False)')

    def test_a1_7_status_plan_and_combined_resume_report_card_expired_receipt_and_pod_release_explicitly(self):
        import om_orca
        import om_owner_requests as oq
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(
                mode='normal', epoch=1,
                setup={'at': '2026-12-15T00:00:00+00:00', 'by': 'owner', 'journal': 'j1', 'release': '5.0.487'}))
            clock = Clock()
            admin = om_admin.Admin(store, registered=('os',), wall=clock)
            requests = oq.Requests(store, clock=clock)
            pod_models, _, drained_map, _, _ = self._pod_editor(clock)
            base_inv = {'complete': True, 'unknown': [], 'busy': [], 'waiting': [],
                        'idle': [], 'terminals': 0, 'automations': []}

            # 1. Active DRAINED card hold reads as state='card' in status_step and plan(resume) never claims work is open.
            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om, 'holds', return_value=[]),
                  patch.object(om, 'inventory', return_value=base_inv),
                  patch.object(om, '_store', return_value=store),
                  patch.object(om, 'owner_reader'),
                  patch.object(om_orca, 'policy_state', return_value={'state': 'CURRENT'}),
                  patch.object(u, 'discover', return_value={'version': 'v1'}),
                  patch.object(u, 'public_state', return_value={}),
                  patch.object(om, '_version', return_value='v1'),
                  patch.object(om.time, 'time', side_effect=clock)):
                card = self._make_drain_card(admin, requests, ref='drain-a1-7')
                om.claim_pod_drain_card(admin, requests, card)
                st_card = om.status_step({})
                self.assertEqual(st_card['data']['pod_hold']['state'], 'card')
                self.assertEqual(st_card['data']['holds_state'], 'held')
                self.assertIn('DRAINED confirmation card', st_card['verdict'])
                p_card = om.plan({'action': 'resume'}, {'store': store})
                self.assertIn('DRAINED confirmation card', p_card['notice'])
                self.assertNotIn('Nothing is held', p_card['notice'])

            # 2. Expired standalone receipt says cleanup, not active hold release.
            drained_map.clear()
            om._pod_hold_path(store).unlink(missing_ok=True)
            om_admin.st.write_atomic(om._maint_pod_hold_path(store),
                                     om_admin.st.canonical({'op': 'op-exp111111111', 'agents': ['codex'], 'state': 'held'}))
            with patch.object(om, 'pod_models', side_effect=pod_models):
                p_exp = om.plan({'action': 'resume'}, {'store': store})
            self.assertIn('expired Pod coordinator drain receipt', p_exp['notice'])
            self.assertNotIn('releases its Pod coordinator drain hold', p_exp['notice'])
            om._maint_pod_hold_path(store).unlink(missing_ok=True)

            # 3. Combined resume (automations + Pod hold) reports Pod release in both verdict and data/native.
            orca = FakeOrca()
            orca.automation('auto-1', False)
            auto_id, auto_row = next(iter(orca.automations.items()))
            op_hold = store.create({
                'capability': 'dev.orca.maintain', 'state': 'succeeded', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain'},
                'hold': {'paused': [{'id': auto_id, 'name': auto_row['name'], 'updatedAt': auto_row['updatedAt']}],
                         'until': clock() + 600, 'adopted': []},
            })
            op_res = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'resume'}, 'plan': {'facts': {'action': 'resume'}},
            })
            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(ex, 'dispatch')):
                om._acquire_maint_pod_hold(store, op_hold['id'], 600, clock=clock)
                res_out = om.maintain_step(
                    {'op': op_res['id'], 'args': {'action': 'resume'}, 'facts': {'action': 'resume'}},
                    read=orca, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertIn('released its Pod coordinator drain hold', res_out['verdict'])
            self.assertIn('pod_hold', res_out['data'])
            self.assertEqual(set(res_out['data']['pod_hold']['released']), set(om.POD_DRAIN_AGENTS))

    def test_a1_8_notice_persists_content_key_before_relay_io_so_lost_receipt_never_reuses_old_key(self):
        from om_owner_requests import Requests
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            pod_models, _, _, _, _ = self._pod_editor(clock)
            relays = []

            op = store.create({
                'capability': 'dev.orca.maintain', 'state': 'succeeded', 'epoch': store.state()['epoch'],
                'summary': 'Drain Orca', 'args': {'action': 'drain'},
                'hold': {'paused': [{'id': 'a1', 'name': 'auto 1', 'updatedAt': 'v1'}], 'until': 900, 'adopted': []},
            })
            real_update = Requests.update

            def crash_after_relay(payload):
                relays.append(payload)
                return {'ok': True, 'message_id': 200 + len(relays)}

            # Sweep 1: relay succeeds, then local post-relay receipt write crashes (simulated by raising on returned).
            fail_returned = [True]

            def flaky_update(self_req, ident, fn):
                if getattr(fn, '__name__', '') == 'returned' and fail_returned[0]:
                    fail_returned[0] = False
                    raise OSError('lost receipt write after relay send')
                return real_update(self_req, ident, fn)

            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(Requests, 'update', flaky_update),
                  patch.object(om_admin.c, 'config', return_value={'repos': []}),
                  patch.object(om_admin, 'POLICY', root / 'policy.json'),
                  patch.object(om_admin, '_relay_control', side_effect=crash_after_relay)):
                om._acquire_maint_pod_hold(store, op['id'], 120, clock=clock)
                om.sweep(store, now=clock())
            self.assertEqual(len(relays), 1)

            # Pod TTL expires before Sweep 2 -> automation-only text MUST use a distinct dedupe_key!
            clock.sleep(200)
            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om_admin.c, 'config', return_value={'repos': []}),
                  patch.object(om_admin, 'POLICY', root / 'policy.json'),
                  patch.object(om_admin, '_relay_control', side_effect=crash_after_relay)):
                om.sweep(store, now=clock())
            self.assertEqual(len(relays), 2)
            self.assertNotEqual(relays[0]['dedupe_key'], relays[1]['dedupe_key'],
                                'changed notice content after lost receipt write must not reuse old dedupe_key')

    def test_a1_9_readback_preserves_uncertainty_when_drain_leaves_acquiring_or_pod_status_unreadable(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            pod_models, _, _, _, _ = self._pod_editor(clock)
            op = store.create({
                'capability': 'dev.orca.maintain', 'state': 'unknown', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain'}, 'plan': {'facts': {'action': 'drain'}},
                'progress': {'phase': 'holding'},
            })
            # 1. Durable acquiring receipt + unreadable Pod status -> readback returns None (uncertain), NOT 'failed'.
            om_admin.st.write_atomic(
                om._maint_pod_hold_path(store),
                om_admin.st.canonical({'op': op['id'], 'writer_op': op['id'], 'agents': list(om.POD_DRAIN_AGENTS),
                                       'state': 'acquiring', 'reason': 'Orca drain ' + op['id']}),
            )
            with (patch.object(om, '_store', return_value=store),
                  patch.object(om, 'pod_models', return_value=(1, 'pod unavailable'))):
                self.assertIsNone(om.readback(op))
            # 2. Even when Pod status IS readable, an acquiring receipt for this op keeps readback None.
            with (patch.object(om, '_store', return_value=store),
                  patch.object(om, 'pod_models', side_effect=pod_models)):
                self.assertIsNone(om.readback(op))
            # 3. Once receipt is cleaned up and no native holds belong to op, readback returns 'failed'.
            om._maint_pod_hold_path(store).unlink()
            with (patch.object(om, '_store', return_value=store),
                  patch.object(om, 'pod_models', side_effect=pod_models)):
                self.assertEqual(om.readback(op), 'failed')

    def test_a2_1_final_custody_check_and_held_commit_serialized_with_card_handoff_lock(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            orca = FakeOrca()
            pod_models, _, _, _, _ = self._pod_editor(clock)
            op = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 30}, 'plan': {'facts': {'action': 'drain'}},
            })
            # Verify drain-pod-hold.lock is held continuously across BOTH _inspect_maint_pod_hold AND commit_held!
            lock_path = store.root / 'drain-pod-hold.lock'
            real_inspect = om._inspect_maint_pod_hold
            real_update = store.update
            held_locks = []

            def check_lock_nonblocking():
                import fcntl
                fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    return False
                except BlockingIOError:
                    return True
                finally:
                    os.close(fd)

            def spy_inspect(st_store, **kw):
                held_locks.append(('inspect', check_lock_nonblocking()))
                return real_inspect(st_store, **kw)

            def spy_update(ident, fn):
                if getattr(fn, '__name__', '') == 'commit_held':
                    held_locks.append(('commit_held', check_lock_nonblocking()))
                return real_update(ident, fn)

            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om, '_inspect_maint_pod_hold', side_effect=spy_inspect),
                  patch.object(store, 'update', side_effect=spy_update),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch')):
                om.maintain_step(
                    {'op': op['id'], 'args': {'action': 'drain', 'hold_minutes': 30}, 'facts': {'action': 'drain'}},
                    read=orca, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertEqual(held_locks, [('inspect', True), ('commit_held', True)],
                             'final custody check and commit_held must both execute under drain-pod-hold.lock')

    def test_a2_6_and_a3_6_post_replace_fsync_failure_reconciled_and_continuing_failure_skips_compensation(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            orca = FakeOrca()
            pod_models, _, drained_map, _, _ = self._pod_editor(clock)
            op = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 30}, 'plan': {'facts': {'action': 'drain'}},
            })
            real_update = store.update

            # 1. Post-replace dir fsync fails, then aborting marker succeeds -> compensation runs and settles aborting -> aborted.
            def write_then_fail_fsync(ident, fn):
                res = real_update(ident, fn)
                if getattr(fn, '__name__', '') == 'commit_held':
                    raise OSError('post-replace directory fsync failed')
                return res

            with (patch.object(store, 'update', side_effect=write_then_fail_fsync),
                  patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch'),
                  self.assertRaises(ex.StepError) as err):
                om.maintain_step(
                    {'op': op['id'], 'args': {'action': 'drain', 'hold_minutes': 30}, 'facts': {'action': 'drain'}},
                    read=orca, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertEqual(err.exception.code, 'progress')
            self.assertFalse(err.exception.definite)
            self.assertEqual(drained_map, {})
            saved_op = store.read(op['id'])
            self.assertEqual((saved_op.get('progress') or {}).get('phase'), 'aborted')
            with patch.object(om, '_store', return_value=store):
                self.assertEqual(om.readback(saved_op), 'failed')
                forced = dict(saved_op, progress={'phase': 'held'})
                self.assertEqual(om.readback(forced), 'failed')

            # 2. a3.6: Continuing operation-journal write failure after commit_held replaces row -> skips compensation
            # so native Pod holds stay consistent with residual phase='held'.
            op2 = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 30}, 'plan': {'facts': {'action': 'drain'}},
            })
            journal_broken = [False]

            def break_after_commit(ident, fn):
                if journal_broken[0]:
                    raise OSError('journal still unwritable')
                res = real_update(ident, fn)
                if getattr(fn, '__name__', '') == 'commit_held':
                    journal_broken[0] = True
                    raise OSError('post-replace directory fsync failed')
                return res

            with (patch.object(store, 'update', side_effect=break_after_commit),
                  patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch'),
                  self.assertRaises(ex.StepError) as err2):
                om.maintain_step(
                    {'op': op2['id'], 'args': {'action': 'drain', 'hold_minutes': 30}, 'facts': {'action': 'drain'}},
                    read=orca, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertEqual(err2.exception.code, 'progress')
            self.assertFalse(err2.exception.definite)
            self.assertEqual(set(drained_map), set(om.POD_DRAIN_AGENTS),
                             'when phase=held cannot be cleared, compensation must be skipped so holds stay active')

    def test_a2_9_a2_10_a3_9_and_a3_10_resume_post_release_card_custody_and_fresh_release_clock(self):
        import om_owner_requests as oq
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            store.update_state(lambda s: s.update(
                mode='normal', epoch=1,
                setup={'at': '2026-12-15T00:00:00+00:00', 'by': 'owner', 'journal': 'j1', 'release': '5.0.487'}))
            clock = Clock()
            admin = om_admin.Admin(store, registered=('os',), wall=clock)
            requests = oq.Requests(store, clock=clock)
            pod_models, _, drained_map, _, _ = self._pod_editor(clock)

            # a2.9 / a3.9: DRAINED card claimed DURING automation reopen is observed post-release and reported in resume!
            orca = FakeOrca()
            orca.automation('auto-a39', False)
            auto_id, auto_row = next(iter(orca.automations.items()))
            store.create({
                'capability': 'dev.orca.maintain', 'state': 'succeeded', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain'},
                'hold': {'paused': [{'id': auto_id, 'name': auto_row['name'], 'updatedAt': auto_row['updatedAt']}],
                         'until': clock() + 600, 'adopted': []},
            })
            card = self._make_drain_card(admin, requests, ref='drain-a3-9')
            claimed_during_edit = [False]

            def orca_with_concurrent_claim(*words):
                if words[:2] == ('automations', 'edit') and not claimed_during_edit[0]:
                    claimed_during_edit[0] = True
                    om.claim_pod_drain_card(admin, requests, card)
                return orca(*words)

            op_res1 = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'resume'}, 'plan': {'facts': {'action': 'resume'}},
            })
            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(ex, 'dispatch')):
                out1 = om.maintain_step(
                    {'op': op_res1['id'], 'args': {'action': 'resume'}, 'facts': {'action': 'resume'}},
                    read=orca_with_concurrent_claim, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertIn('DRAINED confirmation card', out1['verdict'])
            self.assertEqual(out1['data']['pod_hold']['state'], 'card')
            self.assertEqual(out1['native']['pod_hold']['state'], 'card')

            # a2.10 / a3.10: Holds with 1s left that expire during a 2s automation edit are classified as expired_cleaned!
            drained_map.clear()
            om._pod_hold_path(store).unlink(missing_ok=True)
            orca2 = FakeOrca()
            orca2.automation('auto-a310', False)
            auto_id2, auto_row2 = next(iter(orca2.automations.items()))
            store.create({
                'capability': 'dev.orca.maintain', 'state': 'succeeded', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain'},
                'hold': {'paused': [{'id': auto_id2, 'name': auto_row2['name'], 'updatedAt': auto_row2['updatedAt']}],
                         'until': clock() + 600, 'adopted': []},
            })
            with patch.object(om, 'pod_models', side_effect=pod_models):
                om._acquire_maint_pod_hold(store, 'op-drain-a310', 60, clock=clock)
            clock.sleep(59)  # 1s remaining before automation reopen starts

            def slow_auto_edit(*words):
                if words[:2] == ('automations', 'edit'):
                    clock.sleep(2)  # Pod holds expire during automation edit!
                return orca2(*words)

            op_res2 = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'resume'}, 'plan': {'facts': {'action': 'resume'}},
            })
            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(ex, 'dispatch')):
                out2 = om.maintain_step(
                    {'op': op_res2['id'], 'args': {'action': 'resume'}, 'facts': {'action': 'resume'}},
                    read=slow_auto_edit, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertIn('expired Pod coordinator drain receipt', out2['verdict'])
            self.assertEqual(out2['data']['pod_hold']['released'], [])
            self.assertEqual(set(out2['data']['pod_hold']['expired_cleaned']), set(om.POD_DRAIN_AGENTS))
            self.assertEqual(drained_map, {})

    def test_a2_11_in_flight_notice_delivery_preserves_closed_state(self):
        from om_owner_requests import Requests
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            pod_models, _, _, _, _ = self._pod_editor(clock)
            op = store.create({
                'capability': 'dev.orca.maintain', 'state': 'succeeded', 'epoch': store.state()['epoch'],
                'summary': 'Drain Orca', 'args': {'action': 'drain'},
                'hold': {'paused': [{'id': 'a1', 'name': 'auto 1', 'updatedAt': 'v1'}], 'until': 900, 'adopted': []},
            })
            def close_during_relay(payload):
                om._close_hold_notice(store, op['id'])
                return {'ok': True, 'message_id': 999}
            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om_admin.c, 'config', return_value={'repos': []}),
                  patch.object(om_admin, 'POLICY', root / 'policy.json'),
                  patch.object(om_admin, '_relay_control', side_effect=close_during_relay)):
                rep = om.sweep(store, now=clock())
            req_id = rep[0]['notice']['request']
            self.assertEqual(Requests(store).get(req_id)['state'], 'closed',
                             'in-flight notice delivery return must not reopen a closed notice')

    def test_a4_1_resume_reports_unknown_pod_custody_when_final_read_fails(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            pod_models, _, _, _, _ = self._pod_editor(clock)

            # 1. Combined automation reopen + final post-release Pod readback fails -> reports unknown in verdict, native, and data.
            orca = FakeOrca()
            orca.automation('auto-a41', False)
            auto_id, auto_row = next(iter(orca.automations.items()))
            store.create({
                'capability': 'dev.orca.maintain', 'state': 'succeeded', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain'},
                'hold': {'paused': [{'id': auto_id, 'name': auto_row['name'], 'updatedAt': auto_row['updatedAt']}],
                         'until': clock() + 600, 'adopted': []},
            })
            op_res1 = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'resume'}, 'plan': {'facts': {'action': 'resume'}},
            })
            status_n = [0]

            def fail_third_status(*words):
                if words == ('status', '--json'):
                    status_n[0] += 1
                    if status_n[0] == 3:
                        return 127, 'read_cleanup_unknown'
                return pod_models(*words)

            with (patch.object(om, 'pod_models', side_effect=fail_third_status),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(ex, 'dispatch')):
                out1 = om.maintain_step(
                    {'op': op_res1['id'], 'args': {'action': 'resume'}, 'facts': {'action': 'resume'}},
                    read=orca, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertIn('final Pod coordinator hold readback was unavailable', out1['verdict'])
            self.assertEqual(out1['data']['pod_hold']['state'], 'unknown')
            self.assertEqual(out1['native']['pod_hold']['state'], 'unknown')

            # 2. No-op branch (nothing released) + final read fails -> must NOT claim work is open!
            status_n[0] = 0
            op_res2 = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'resume'}, 'plan': {'facts': {'action': 'resume'}},
            })
            with (patch.object(om, 'pod_models', side_effect=fail_third_status),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(ex, 'dispatch')):
                out2 = om.maintain_step(
                    {'op': op_res2['id'], 'args': {'action': 'resume'}, 'facts': {'action': 'resume'}},
                    read=FakeOrca(), store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertNotIn('Nothing was held by OS; new Orca work is already open', out2['verdict'])
            self.assertIn('readback was unavailable', out2['verdict'])
            self.assertEqual(out2['data']['pod_hold']['state'], 'unknown')
            self.assertEqual(out2['native']['pod_hold']['state'], 'unknown')

    def test_a4_2_drain_maintains_native_coverage_through_wait_deadline_during_retry(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            clock.now = 1000
            # hold_minutes=5 (300s) < wait_minutes=30 (1800s): retry runs 7 minutes (420s) without any coverage lapse!
            op = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 5, 'wait_minutes': 30},
                'plan': {'facts': {'action': 'drain'}},
            })
            orca = FakeOrca()
            pod_models, _, drained_map, _, _ = self._pod_editor(clock)
            drain_writes = [0]
            min_active_during_wait = [3]

            def pod_with_late_turn(*words):
                if '--drain' in words:
                    drain_writes[0] += 1
                    if drain_writes[0] == 2:
                        orca.terminal('long_turn')
                        orca.busy.add('long_turn')
                return pod_models(*words)

            waited = [0]
            def on_sleep(sec):
                clock.sleep(sec)
                waited[0] += sec
                active_now = sum(1 for a in om.POD_DRAIN_AGENTS if om._hold_active_at(drained_map.get(a), clock())[0])
                min_active_during_wait[0] = min(min_active_during_wait[0], active_now)
                if waited[0] >= 420:  # 7 minutes > 5-minute hold_minutes!
                    orca.busy.discard('long_turn')

            with (patch.object(om, 'pod_models', side_effect=pod_with_late_turn),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch')):
                out = om.maintain_step(
                    {'op': op['id'], 'args': {'action': 'drain', 'hold_minutes': 5, 'wait_minutes': 30},
                     'facts': {'action': 'drain'}},
                    read=orca, store=store, sleep=on_sleep, clock=clock,
                )
            self.assertIn('Nothing in Orca is busy now', out['verdict'])
            self.assertEqual(min_active_during_wait[0], 3,
                             'all 3 native Pod holds must stay continuously active through a 7-minute retry wait')

    def test_a4_4_pod_only_notice_revalidates_active_hold_before_relay_delivery(self):
        from om_owner_requests import Requests
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            pod_models, _, drained_map, _, _ = self._pod_editor(clock)
            with patch.object(om, 'pod_models', side_effect=pod_models):
                om._acquire_maint_pod_hold(store, 'op-a44444444444', 600, clock=clock)
            # Clear the Pod hold before _pod_hold_notice runs (simulating resume racing sweep).
            drained_map.clear()
            om._maint_pod_hold_path(store).unlink(missing_ok=True)
            relays = []
            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om_admin.c, 'config', return_value={'repos': []}),
                  patch.object(om_admin, 'POLICY', root / 'policy.json'),
                  patch.object(om_admin, '_relay_control', side_effect=lambda p: (relays.append(p), {'ok': True, 'message_id': 1})[1])):
                res = om._pod_hold_notice(store, 'op-a44444444444', 'Pod hold notice', now=clock())
            self.assertEqual(res['state'], 'released')
            self.assertEqual(relays, [], 'must not send stale Pod-only notice after hold was cleared')
            self.assertTrue(all(r['state'] == 'closed' for r in Requests(store).rows()))

    def test_a5_1_pod_only_resume_does_not_overstate_final_custody_when_final_read_fails(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            pod_models, _, _, _, _ = self._pod_editor(clock)

            # 1. Expired Pod-only receipt + final read fails -> must NOT claim "no active Pod hold remained".
            om_admin.st.write_atomic(om._maint_pod_hold_path(store),
                                     om_admin.st.canonical({'op': 'op-exp51', 'agents': ['codex'], 'state': 'held'}))
            op_res1 = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'resume'}, 'plan': {'facts': {'action': 'resume'}},
            })
            status_n = [0]

            def fail_third_status(*words):
                if words == ('status', '--json'):
                    status_n[0] += 1
                    if status_n[0] == 3:
                        return 127, 'read_cleanup_unknown'
                return pod_models(*words)

            with (patch.object(om, 'pod_models', side_effect=fail_third_status),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(ex, 'dispatch')):
                out1 = om.maintain_step(
                    {'op': op_res1['id'], 'args': {'action': 'resume'}, 'facts': {'action': 'resume'}},
                    read=FakeOrca(), store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertNotIn('no active Pod hold remained', out1['verdict'])
            self.assertIn('final Pod coordinator hold readback was unavailable', out1['verdict'])
            self.assertEqual(out1['data']['pod_hold']['post_readback']['state'], 'unknown')

            # 2. Active Pod-only hold + final read fails -> must NOT claim "Orca resumed Pod coordinator dispatch".
            with patch.object(om, 'pod_models', side_effect=pod_models):
                om._acquire_maint_pod_hold(store, 'op-act51', 600, clock=clock)
            status_n[0] = 0

            def fail_fourth_status(*words):
                if words == ('status', '--json'):
                    status_n[0] += 1
                    if status_n[0] == 4:
                        return 127, 'read_cleanup_unknown'
                return pod_models(*words)

            op_res2 = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'resume'}, 'plan': {'facts': {'action': 'resume'}},
            })
            with (patch.object(om, 'pod_models', side_effect=fail_fourth_status),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(ex, 'dispatch')):
                out2 = om.maintain_step(
                    {'op': op_res2['id'], 'args': {'action': 'resume'}, 'facts': {'action': 'resume'}},
                    read=FakeOrca(), store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertNotIn('Orca resumed Pod coordinator dispatch', out2['verdict'])
            self.assertIn('released its standalone Pod coordinator drain hold', out2['verdict'])
            self.assertIn('final Pod coordinator hold readback was unavailable', out2['verdict'])

    def test_a5_2_and_a5_3_retry_checks_covered_until_and_short_idle_drain_reconciles_ttl_to_requested_window(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            clock.now = 1000

            # a5.3: Idle drain with hold_minutes=5 (300s) and wait_minutes=240 (14400s) reconciles native TTL to ~300s!
            op1 = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 5, 'wait_minutes': 240},
                'plan': {'facts': {'action': 'drain'}},
            })
            pod_models1, _, drained_map1, _, _ = self._pod_editor(clock)
            with (patch.object(om, 'pod_models', side_effect=pod_models1),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch')):
                out1 = om.maintain_step(
                    {'op': op1['id'], 'args': {'action': 'drain', 'hold_minutes': 5, 'wait_minutes': 240},
                     'facts': {'action': 'drain'}},
                    read=FakeOrca(), store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertIn('Nothing in Orca is busy now', out1['verdict'])
            for agent in om.POD_DRAIN_AGENTS:
                self.assertEqual(drained_map1[agent]['ttl'], 300,
                                 f'{agent} native TTL must be reconciled to 300s, not 14400s wait budget')

            # a5.2: Retry guard refuses if a preserved foreign hold was shortened below remaining wait deadline!
            om._maint_pod_hold_path(store).unlink(missing_ok=True)
            foreign = {'claude': {'agent': 'claude', 'owner': 'ce-quota', 'reason': 'q', 'ttl': 5000,
                                  'until': om_orca_window.utc(6000)}}
            pod_models2, _, drained_map2, _, _ = self._pod_editor(clock, drained=foreign)
            op2 = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 5, 'wait_minutes': 30},
                'plan': {'facts': {'action': 'drain'}},
            })
            orca2 = FakeOrca()
            drain_writes = [0]
            shorten_on_census = [False]

            def add_work_on_refresh(*words):
                if '--drain' in words:
                    drain_writes[0] += 1
                    if drain_writes[0] == 2:
                        orca2.terminal('late_turn')
                        orca2.busy.add('late_turn')
                        shorten_on_census[0] = True
                return pod_models2(*words)

            def orca2_with_shorten(*words):
                if shorten_on_census[0] and words[:2] == ('terminal', 'list'):
                    shorten_on_census[0] = False
                    # Owner of preserved foreign claude hold shortens it to 60s (< deadline=2800) during final census!
                    drained_map2['claude']['until'] = om_orca_window.utc(1060)
                return orca2(*words)

            with (patch.object(om, 'pod_models', side_effect=add_work_on_refresh),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch'),
                  self.assertRaises(ex.StepError) as err2):
                om.maintain_step(
                    {'op': op2['id'], 'args': {'action': 'drain', 'hold_minutes': 5, 'wait_minutes': 30},
                     'facts': {'action': 'drain'}},
                    read=orca2_with_shorten, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertEqual(err2.exception.code, 'hold')
            self.assertIn('remaining wait deadline', str(err2.exception))

    def test_a5_4_sweep_pod_only_notice_uses_live_time_after_second_pod_read(self):
        from om_owner_requests import Requests
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            clock.now = 1000
            pod_models, _, _, _, _ = self._pod_editor(clock)
            with patch.object(om, 'pod_models', side_effect=pod_models):
                om._acquire_maint_pod_hold(store, 'op-a54444444444', 60, clock=clock)
            clock.sleep(59)  # 1s left when sweep begins
            status_n = [0]

            def advance_on_second_read(*words):
                res = pod_models(*words)
                if words == ('status', '--json'):
                    status_n[0] += 1
                    if status_n[0] == 2:
                        clock.sleep(2)  # hold expires during the second Pod status read!
                return res

            relays = []
            with (patch.object(om, 'pod_models', side_effect=advance_on_second_read),
                  patch.object(om.time, 'time', side_effect=clock),
                  patch.object(om_admin.c, 'config', return_value={'repos': []}),
                  patch.object(om_admin, 'POLICY', root / 'policy.json'),
                  patch.object(om_admin, '_relay_control', side_effect=lambda p: (relays.append(p), {'ok': True, 'message_id': 1})[1])):
                rep = om.sweep(store)
            self.assertEqual(len(rep), 1)
            self.assertEqual(rep[0]['notice']['state'], 'released')
            self.assertEqual(relays, [], 'expired Pod-only hold must be closed and not relayed after second Pod read')
            self.assertTrue(all(r['state'] == 'closed' for r in Requests(store).rows()))

    def test_a6_1_short_ttl_expiry_during_final_pod_read_or_post_reconcile_census_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            clock.now = 1000

            # 1. Idle branch: 5-minute hold + 30-minute wait -> slow second census (296s) + 6s final Pod read
            # expires all 3 native holds before commit -> MUST refuse (NOT commit phase='held')!
            op1 = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 5, 'wait_minutes': 30},
                'plan': {'facts': {'action': 'drain'}},
            })
            pod_models1, _, _, _, _ = self._pod_editor(clock)
            drain_n = [0]
            slow_final_read = [False]
            orca1 = FakeOrca()

            def pod_with_slow_final(*words):
                if '--drain' in words:
                    drain_n[0] += 1
                    if drain_n[0] == 3:  # short-TTL reconciliation write
                        slow_final_read[0] = True
                res = pod_models1(*words)
                if words == ('status', '--json') and slow_final_read[0] and drain_n[0] == 3:
                    # 296s elapsed in second census + 6s in final Pod status read -> past 300s!
                    if clock() >= 1290:
                        clock.sleep(6)
                return res

            def orca1_slow_reconcile(*words):
                if slow_final_read[0] and words[:2] == ('terminal', 'list'):
                    clock.sleep(296)
                return orca1(*words)

            with (patch.object(om, 'pod_models', side_effect=pod_with_slow_final),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch'),
                  self.assertRaises(ex.StepError) as err1):
                om.maintain_step(
                    {'op': op1['id'], 'args': {'action': 'drain', 'hold_minutes': 5, 'wait_minutes': 30},
                     'facts': {'action': 'drain'}},
                    read=orca1_slow_reconcile, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertEqual(err1.exception.code, 'hold')
            self.assertNotEqual((store.read(op1['id']).get('progress') or {}).get('phase'), 'held')

            # 2. Late-work branch: 5-minute hold expires during post-reconcile census (305s) while late work arrives
            # -> MUST fail closed instead of silently re-extending after a coverage gap!
            clock.now = 2000
            om._maint_pod_hold_path(store).unlink(missing_ok=True)
            op2 = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 5, 'wait_minutes': 30},
                'plan': {'facts': {'action': 'drain'}},
            })
            pod_models2, _, _, _, _ = self._pod_editor(clock)
            drain_n2 = [0]
            orca2 = FakeOrca()

            def pod_track2(*words):
                if '--drain' in words:
                    drain_n2[0] += 1
                return pod_models2(*words)

            def orca2_late_and_expired(*words):
                if drain_n2[0] == 3 and words[:2] == ('terminal', 'list'):
                    clock.sleep(305)  # past 300s shortened TTL!
                    orca2.terminal('late_turn')
                    orca2.busy.add('late_turn')
                return orca2(*words)

            with (patch.object(om, 'pod_models', side_effect=pod_track2),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch'),
                  self.assertRaises(ex.StepError) as err2):
                om.maintain_step(
                    {'op': op2['id'], 'args': {'action': 'drain', 'hold_minutes': 5, 'wait_minutes': 30},
                     'facts': {'action': 'drain'}},
                    read=orca2_late_and_expired, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertEqual(err2.exception.code, 'hold')
            self.assertIn('lapsed during post-reconciliation census', str(err2.exception))

    def test_a6_2_pod_only_expired_cleanup_reports_independent_active_hold(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            clock.now = 1000
            # Independent foreign hold on claude stays active while OS's holds on codex & antigravity expire.
            foreign = {'claude': {'agent': 'claude', 'owner': 'ce-quota', 'reason': 'quota',
                                  'ttl': 5000, 'until': om_orca_window.utc(6000)}}
            pod_models, _, _, _, _ = self._pod_editor(clock, drained=foreign)
            with patch.object(om, 'pod_models', side_effect=pod_models):
                om._acquire_maint_pod_hold(store, 'op-a62', 60, clock=clock)
            clock.sleep(120)  # OS holds expired; independent claude hold still active (until=6000)
            op_res = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'resume'}, 'plan': {'facts': {'action': 'resume'}},
            })
            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(ex, 'dispatch')):
                out = om.maintain_step(
                    {'op': op_res['id'], 'args': {'action': 'resume'}, 'facts': {'action': 'resume'}},
                    read=FakeOrca(), store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertNotIn('no active Pod hold remained', out['verdict'])
            self.assertIn('independent Pod holds remain active (claude)', out['verdict'])
            self.assertEqual(out['data']['pod_hold']['independent_holds'], ['claude'])

    def test_a7_1_and_a7_2_renewal_aborts_if_expired_during_pod_read_and_resume_uses_live_clock_on_final_read(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            clock.now = 1000

            # a7.1: Late-work census ends 4s before shortened hold expires (t=1296 < 1300); renewal's Pod status read
            # takes 6s (clock reaches 1302 > 1300) -> rext_guard MUST abort BEFORE --drain!
            op = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'drain', 'hold_minutes': 5, 'wait_minutes': 30},
                'plan': {'facts': {'action': 'drain'}},
            })
            pod_models, _, _, calls, _ = self._pod_editor(clock)
            drain_n = [0]
            orca = FakeOrca()
            late_triggered = [False]

            def pod_slow_renewal_read(*words):
                if '--drain' in words:
                    drain_n[0] += 1
                res = pod_models(*words)
                if words == ('status', '--json') and late_triggered[0]:
                    clock.sleep(6)  # expires 2s past 1300 during renewal's Pod status read!
                return res

            def orca_late_at_296(*words):
                if drain_n[0] == 3 and not late_triggered[0] and words[:2] == ('terminal', 'list'):
                    clock.sleep(296)  # 4s before shortened hold expires
                    orca.terminal('late_turn')
                    orca.busy.add('late_turn')
                    late_triggered[0] = True
                return orca(*words)

            with (patch.object(om, 'pod_models', side_effect=pod_slow_renewal_read),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(om, 'foreground_jobs', return_value={'jobs': [], 'agents': 0}),
                  patch.object(om, 'not_running', return_value=False),
                  patch.object(ex, 'dispatch'),
                  self.assertRaises(ex.StepError) as err):
                om.maintain_step(
                    {'op': op['id'], 'args': {'action': 'drain', 'hold_minutes': 5, 'wait_minutes': 30},
                     'facts': {'action': 'drain'}},
                    read=orca_late_at_296, store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertEqual(err.exception.code, 'hold')
            self.assertIn('lapsed before late-work renewal', str(err.exception))
            self.assertEqual(drain_n[0], 3, 'renewal --drain must NOT execute after hold expired during its status read')

            # a7.2: Independent Claude hold expires 3s into a 6s final status read on Pod-only expired cleanup
            # -> live clock after readback sees Claude expired and does NOT claim Claude is still held!
            clock.now = 2000
            om._maint_pod_hold_path(store).unlink(missing_ok=True)
            foreign = {'claude': {'agent': 'claude', 'owner': 'ce-quota', 'reason': 'quota',
                                  'ttl': 123, 'until': om_orca_window.utc(2123)}}
            pod_models2, _, _, _, _ = self._pod_editor(clock, drained=foreign)
            with patch.object(om, 'pod_models', side_effect=pod_models2):
                om._acquire_maint_pod_hold(store, 'op-a72', 60, clock=clock)
            clock.sleep(120)  # t=2120: OS holds expired; Claude has 3s left (until=2123)
            status_n2 = [0]

            def slow_final_resume_read(*words):
                res = pod_models2(*words)
                if words == ('status', '--json'):
                    status_n2[0] += 1
                    if status_n2[0] == 4:  # final post-release _inspect_maint_pod_hold read
                        clock.sleep(6)     # t=2126 > 2123: Claude expired during read!
                return res

            op_res = store.create({
                'capability': 'dev.orca.maintain', 'state': 'running', 'epoch': store.state()['epoch'],
                'args': {'action': 'resume'}, 'plan': {'facts': {'action': 'resume'}},
            })
            with (patch.object(om, 'pod_models', side_effect=slow_final_resume_read),
                  patch.object(om, 'root_binding', return_value=None),
                  patch.object(ex, 'dispatch')):
                out = om.maintain_step(
                    {'op': op_res['id'], 'args': {'action': 'resume'}, 'facts': {'action': 'resume'}},
                    read=FakeOrca(), store=store, sleep=clock.sleep, clock=clock,
                )
            self.assertNotIn('independent Pod holds remain active', out['verdict'])
            self.assertNotIn('independent_holds', out['data']['pod_hold'])
            self.assertIn('no active Pod hold remained', out['verdict'])

    def test_sweep_without_maint_pod_hold_makes_no_pod_or_relay_calls(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()

            pod_calls = []
            relay_calls = []

            def fail_pod(*args, **kwargs):
                pod_calls.append(args)
                raise AssertionError(f'pod_models must not be called without durable maint-pod-hold: {args}')

            def fail_relay(payload):
                relay_calls.append(payload)
                raise AssertionError(f'relay must not be called without durable maint-pod-hold: {payload}')

            with (patch.object(om, 'pod_models', side_effect=fail_pod),
                  patch.object(om_admin, '_relay_control', side_effect=fail_relay)):
                self.assertEqual(om.sweep(store, now=1500), [])
            self.assertEqual(pod_calls, [])
            self.assertEqual(relay_calls, [])

            # A corrupt/unrecognized maint-pod-hold.json state (or JSON null) fails closed as unknown without calling pod_models,
            # delivers the unknown notice once (reused across malformed payloads), and keeps an existing Pod notice open.
            from om_owner_requests import Requests
            seeded = Requests(store).create(
                thread={'project': 'CE', 'task': 'Orca maintenance holds', 'route': 'admin'},
                source={'kind': 'ce'},
                reference='notice:orca-pod-hold:maint-pod-hold',
                kind='notice',
                question='Pod coordinator dispatch is still held.',
                revision='1',
            )
            relays = []
            for bad_payload in (om_admin.st.canonical({'op': 'op-corrupt', 'state': 'bogus'}), b'null\n'):
                om_admin.st.write_atomic(om._maint_pod_hold_path(store), bad_payload)
                with (patch.object(om, 'pod_models', side_effect=fail_pod),
                      patch.object(om_admin.c, 'config', return_value={'repos': []}),
                      patch.object(om_admin, 'POLICY', root / 'policy.json'),
                      patch.object(om_admin, '_relay_control', side_effect=lambda p: (relays.append(p), {'ok': True, 'message_id': 701})[1])):
                    rep = om.sweep(store, now=1500)
                self.assertEqual(pod_calls, [])
                self.assertEqual(len(rep), 1)
                self.assertEqual(rep[0]['holds_state'], 'unknown')
                self.assertEqual(len(relays), 1, 'unknown notice delivered once and reused across malformed payloads')
                self.assertEqual(Requests(store).get(seeded['id'])['state'], 'open')

    def test_a11_2_deleted_receipt_with_open_pod_notice_preserves_notice_until_native_release(self):
        from om_owner_requests import Requests
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            pod_models, _, drained_map, _, _ = self._pod_editor(clock)
            relays = []

            def fake_relay(payload):
                relays.append(payload)
                return {'ok': True, 'message_id': 800 + len(relays)}

            op = store.create({
                'capability': 'dev.orca.maintain', 'state': 'failed',
                'epoch': store.state()['epoch'], 'summary': 'Drain Orca',
                'args': {'action': 'drain'},
            })
            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om_admin.c, 'config', return_value={'repos': []}),
                  patch.object(om_admin, 'POLICY', root / 'policy.json'),
                  patch.object(om_admin, '_relay_control', side_effect=fake_relay)):
                om._acquire_maint_pod_hold(store, op['id'], 1800, clock=clock)
                rep1 = om.sweep(store, now=clock())
                self.assertEqual(len(rep1), 1)
                orig_req = rep1[0]['notice']['request']
                self.assertEqual(Requests(store).get(orig_req)['state'], 'open')
                self.assertEqual(len(relays), 1)

                # Delete maint-pod-hold.json while native om-drain holds remain active:
                # reuses the single open Pod notice without creating a duplicate row or resending.
                om._maint_pod_hold_path(store).unlink()
                rep2 = om.sweep(store, now=clock())
                self.assertEqual(len(rep2), 1, 'sweep must still report active native Pod holds while notice is open')
                self.assertEqual(rep2[0]['pod_hold']['state'], 'active')
                self.assertEqual(rep2[0]['notice']['request'], orig_req)
                self.assertEqual(len(relays), 1)
                self.assertEqual(Requests(store).get(orig_req)['state'], 'open',
                                 'existing Pod notice must stay open without release/expiry evidence')

                # Once native holds actually clear, sweep closes all open Pod notices with verified evidence.
                drained_map.clear()
                rep3 = om.sweep(store, now=clock())
                self.assertEqual(rep3, [])
                self.assertEqual(Requests(store).get(orig_req)['state'], 'closed')

    def test_a12_1_and_a12_2_memory_store_sweep_and_combined_running_op_preserves_pod_notice(self):
        from om_owner_requests import Requests
        # a12.1: in-memory store with no disk root works in sweep without AttributeError or pod_models calls.
        mem_store = FakeStore()
        with (patch.object(om, '_listed_ops', return_value=set(mem_store.ops)),
              patch.object(om, 'pod_models', side_effect=AssertionError('must not call pod_models'))):
            self.assertEqual(om.sweep(mem_store, now=1500), [])

        # a12.2: running automation op + deleted receipt + open Pod notice keeps Pod notice open until op ends.
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            pod_models, _, drained_map, _, _ = self._pod_editor(clock)
            relays = []

            def fake_relay(payload):
                relays.append(payload)
                return {'ok': True, 'message_id': 900 + len(relays)}

            op_pod = store.create({
                'capability': 'dev.orca.maintain', 'state': 'failed',
                'epoch': store.state()['epoch'], 'summary': 'Drain Orca',
                'args': {'action': 'drain'},
            })
            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om_admin.c, 'config', return_value={'repos': []}),
                  patch.object(om_admin, 'POLICY', root / 'policy.json'),
                  patch.object(om_admin, '_relay_control', side_effect=fake_relay)):
                om._acquire_maint_pod_hold(store, op_pod['id'], 1800, clock=clock)
                rep1 = om.sweep(store, now=clock())
                self.assertEqual(len(rep1), 1)
                pod_notice_id = rep1[0]['notice']['request']
                self.assertEqual(Requests(store).get(pod_notice_id)['state'], 'open')

                # Delete receipt while a running maintenance op holds automations.
                om._maint_pod_hold_path(store).unlink()
                op_auto = store.create({
                    'capability': 'dev.orca.maintain', 'state': 'running',
                    'epoch': store.state()['epoch'], 'summary': 'Drain Orca',
                    'args': {'action': 'drain'},
                    'hold': {'paused': [{'id': 'a1', 'name': 'auto 1', 'updatedAt': 'v1'}], 'until': clock() + 1800, 'adopted': []},
                })
                rep_running = om.sweep(store, now=clock())
                self.assertEqual(rep_running, [])
                self.assertEqual(Requests(store).get(pod_notice_id)['state'], 'open',
                                 'skipping running automation op must not close open Pod notice')

                # Once the automation op finishes, sweep still sees active Pod holds, posts combined notice, and closes Pod-only notice.
                store.update(op_auto['id'], lambda o: o.update(state='succeeded'))
                rep_done = om.sweep(store, now=clock())
                self.assertEqual(len(rep_done), 1)
                self.assertEqual(rep_done[0]['pod_hold']['state'], 'active')
                self.assertIn('Orca automations and Pod coordinator dispatch are still held', relays[-1]['text_html'])
                self.assertEqual(Requests(store).get(pod_notice_id)['state'], 'closed')
                combined_req = rep_done[0]['notice']['request']
                relay_count_after_handoff = len(relays)

                # a13.1: The next sweep after handoff (with receipt still missing) must continue Pod readback,
                # keep combined automation+Pod reporting, and send no duplicate relay while native holds stay active.
                rep_next = om.sweep(store, now=clock())
                self.assertEqual(len(rep_next), 1)
                self.assertEqual(rep_next[0]['pod_hold']['state'], 'active')
                self.assertIn('Pod coordinator dispatch', Requests(store).get(combined_req)['question'])
                self.assertEqual(len(relays), relay_count_after_handoff)

                # Once native Pod holds actually clear, sweep refreshes to automation-only and stops calling pod_models thereafter.
                drained_map.clear()
                rep_cleared = om.sweep(store, now=clock())
                self.assertEqual(len(rep_cleared), 1)
                self.assertNotIn('pod_hold', rep_cleared[0])
                self.assertNotIn('Pod coordinator dispatch', Requests(store).get(combined_req)['question'])
                with patch.object(om, 'pod_models', side_effect=AssertionError('must not call pod_models after verified release')):
                    rep_auto_only = om.sweep(store, now=clock())
                self.assertEqual(len(rep_auto_only), 1)
                self.assertNotIn('pod_hold', rep_auto_only[0])

    def test_a14_1_partial_resume_failed_pod_unpause_preserves_sweep_pod_readback(self):
        from om_owner_requests import Requests
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            pod_models, _, drained_map, _, _ = self._pod_editor(clock)
            relays = []

            def fake_relay(payload):
                relays.append(payload)
                return {'ok': True, 'message_id': 950 + len(relays)}

            orca = FakeOrca()
            orca.automation('a1', False)
            a1_updated = orca.automations['a1']['updatedAt']
            op = store.create({
                'capability': 'dev.orca.maintain', 'state': 'succeeded',
                'epoch': store.state()['epoch'], 'summary': 'Drain Orca',
                'args': {'action': 'drain'},
                'hold': {'paused': [{'id': 'a1', 'name': 'auto 1', 'updatedAt': a1_updated}], 'until': clock() + 1800, 'adopted': []},
            })
            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om_admin.c, 'config', return_value={'repos': []}),
                  patch.object(om_admin, 'POLICY', root / 'policy.json'),
                  patch.object(om_admin, '_relay_control', side_effect=fake_relay)):
                om._acquire_maint_pod_hold(store, op['id'], 1800, clock=clock)
                rep1 = om.sweep(store, now=clock())
                self.assertEqual(len(rep1), 1)
                self.assertEqual(rep1[0]['pod_hold']['state'], 'active')
                combined_req = rep1[0]['notice']['request']
                # Delete maint-pod-hold.json while native om-drain holds remain active.
                om._maint_pod_hold_path(store).unlink()

                # Partial resume: automations reopen cleanly, but Pod --unpause fails.
                def fail_unpause(*words):
                    if '--unpause' in words:
                        return 1, 'pod unpause failed'
                    return pod_models(*words)

                with patch.object(om, 'pod_models', side_effect=fail_unpause):
                    rel = om.release_holds(store, orca, by='resume', now=clock(), clock=clock)
                self.assertTrue(any(r.get('op') == 'maint-pod-hold' and r.get('failed') for r in rel))
                self.assertTrue(orca.automations['a1']['enabled'], 'automations reopened')
                self.assertEqual(len(drained_map), 3, 'all 3 Pod holds still active')

                # Next sweep MUST still inspect Pod and report the active Pod holds.
                rep2 = om.sweep(store, now=clock())
                self.assertEqual(len(rep2), 1, 'sweep must not lose active Pod holds after partial resume')
                self.assertEqual(rep2[0]['pod_hold']['state'], 'active')
                self.assertEqual(Requests(store).get(combined_req)['state'], 'closed')

                # Subsequent full resume clears Pod holds and receipt; sweep after that makes zero Pod calls.
                rel2 = om.release_holds(store, orca, by='resume', now=clock(), clock=clock)
                self.assertTrue(any(r.get('op') == 'maint-pod-hold' and not r.get('failed') for r in rel2))
                self.assertEqual(drained_map, {})
                self.assertEqual(om.sweep(store, now=clock()), [])
                with patch.object(om, 'pod_models', side_effect=AssertionError('must not call pod_models after verified release')):
                    self.assertEqual(om.sweep(store, now=clock()), [])

    def test_a15_1_2_3_combined_notice_trigger_preserved_across_revalidation_failed_receipt_and_adoption(self):
        from om_owner_requests import Requests
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            pod_models, _, drained_map, _, _ = self._pod_editor(clock)
            relays = []

            def fake_relay(payload):
                relays.append(payload)
                return {'ok': True, 'message_id': 970 + len(relays)}

            orca = FakeOrca()
            orca.automation('a1', False)
            a1_updated = orca.automations['a1']['updatedAt']
            op = store.create({
                'capability': 'dev.orca.maintain', 'state': 'succeeded',
                'epoch': store.state()['epoch'], 'summary': 'Drain Orca',
                'args': {'action': 'drain'},
                'hold': {'paused': [{'id': 'a1', 'name': 'auto 1', 'updatedAt': a1_updated}], 'until': clock() + 1800, 'adopted': []},
            })
            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om_admin.c, 'config', return_value={'repos': []}),
                  patch.object(om_admin, 'POLICY', root / 'policy.json'),
                  patch.object(om_admin, '_relay_control', side_effect=fake_relay)):
                om._acquire_maint_pod_hold(store, op['id'], 1800, clock=clock)
                rep1 = om.sweep(store, now=clock())
                combined_req = rep1[0]['notice']['request']
                om._maint_pod_hold_path(store).unlink()

                # a15.1: _close_hold_notice (used by _hold_notice revalidation and _settle_hold) must NOT close
                # a combined automation+Pod notice when maint-pod-hold.json is missing and Pod clearance is unverified.
                om._close_hold_notice(store, op['id'])
                self.assertEqual(Requests(store).get(combined_req)['state'], 'open')

                # a15.3: adoption/reopen settles automations without explicit resume -> combined notice stays open,
                # next sweep still inspects Pod and reports active native holds.
                om._settle_hold(store, op['id'], {'enabled': ['a1'], 'left': [], 'failed': [], 'still': []}, 'reopen', clock())
                self.assertEqual(Requests(store).get(combined_req)['state'], 'open')
                rep_after_reopen = om.sweep(store, now=clock())
                self.assertEqual(len(rep_after_reopen), 1)
                self.assertEqual(rep_after_reopen[0]['pod_hold']['state'], 'active')

                # a15.2: if a combined notice was retained after failed --unpause + failed receipt write,
                # a later verified full resume closes the retained combined notice so idle sweeps make zero Pod calls.
                op2 = store.create({
                    'capability': 'dev.orca.maintain', 'state': 'succeeded',
                    'epoch': store.state()['epoch'], 'summary': 'Drain Orca 2',
                    'args': {'action': 'drain'},
                    'hold': {'paused': [{'id': 'a1', 'name': 'auto 1', 'updatedAt': a1_updated}], 'until': clock() + 1800, 'adopted': []},
                })
                orca.automation('a1', False)
                om._settle_hold(store, op2['id'], {'enabled': ['a1'], 'left': [], 'failed': [], 'still': []}, 'resume', clock())
                retained = Requests(store).create(
                    thread={'project': 'CE', 'task': 'Orca maintenance holds', 'route': 'admin', 'op': op2['id']},
                    source={'kind': 'ce', 'op': op2['id']},
                    reference='notice:orca-automation-hold:' + op2['id'],
                    kind='notice',
                    question=om.hold_guidance(op2['id'], has_automations=True, has_pod=True),
                    revision='1',
                )
                rel = om.release_holds(store, orca, by='resume', now=clock(), clock=clock)
                self.assertTrue(any(r.get('op') == 'maint-pod-hold' and not r.get('failed') for r in rel))
                self.assertEqual(drained_map, {})
                self.assertEqual(Requests(store).get(retained['id'])['state'], 'closed')
                with patch.object(om, 'pod_models', side_effect=AssertionError('must not call pod_models after verified release')):
                    self.assertEqual(om.sweep(store, now=clock()), [])

    def test_a16_1_2_3_combined_handoff_pruned_op_and_failed_resume_pod_notice_cleanup(self):
        from om_owner_requests import Requests
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            store = om_admin.st.Store(root / 'admin', root / 'anchor')
            store.init()
            clock = Clock()
            pod_models, _, drained_map, _, _ = self._pod_editor(clock)
            relays = []

            def fake_relay(payload):
                relays.append(payload)
                return {'ok': True, 'message_id': 990 + len(relays)}

            orca = FakeOrca()
            orca.automation('a1', False)
            a1_updated = orca.automations['a1']['updatedAt']
            op1 = store.create({
                'capability': 'dev.orca.maintain', 'state': 'succeeded',
                'epoch': store.state()['epoch'], 'summary': 'Drain 1',
                'args': {'action': 'drain'},
                'hold': {'paused': [{'id': 'a1', 'name': 'auto 1', 'updatedAt': a1_updated}], 'until': clock() + 1800, 'adopted': []},
            })
            with (patch.object(om, 'pod_models', side_effect=pod_models),
                  patch.object(om_admin.c, 'config', return_value={'repos': []}),
                  patch.object(om_admin, 'POLICY', root / 'policy.json'),
                  patch.object(om_admin, '_relay_control', side_effect=fake_relay)):
                om._acquire_maint_pod_hold(store, op1['id'], 1800, clock=clock)
                rep1 = om.sweep(store, now=clock())
                old_combined = rep1[0]['notice']['request']
                om._maint_pod_hold_path(store).unlink()

                # a16.1: combined-to-combined handoff via adoption closes superseded combined row once replacement is recorded.
                op2 = store.create({
                    'capability': 'dev.orca.maintain', 'state': 'succeeded',
                    'epoch': store.state()['epoch'], 'summary': 'Drain 2',
                    'args': {'action': 'drain'},
                    'hold': {'paused': [{'id': 'a1', 'name': 'auto 1', 'updatedAt': a1_updated}], 'until': clock() + 1800, 'adopted': [op1['id']]},
                })
                om.mark_adopted(store, [op1['id']], op2['id'], clock())
                self.assertEqual(Requests(store).get(old_combined)['state'], 'open')
                rep2 = om.sweep(store, now=clock())
                self.assertEqual(len(rep2), 1)
                new_combined = rep2[0]['notice']['request']
                self.assertEqual(Requests(store).get(new_combined)['state'], 'open')
                self.assertEqual(Requests(store).get(old_combined)['state'], 'closed',
                                 'superseded combined row must close after replacement combined row is recorded')

                # a16.2: pruned operation's retained combined row closes once strict inventory + verified Pod clearance confirm both are gone.
                om._settle_hold(store, op2['id'], {'enabled': ['a1'], 'left': [], 'failed': [], 'still': []}, 'resume', clock())
                store.path_of(op2['id']).unlink()
                drained_map.clear()
                self.assertEqual(om.sweep(store, now=clock()), [])
                self.assertEqual(Requests(store).get(new_combined)['state'], 'closed',
                                 'pruned operation combined row must close after verified Pod clearance')
                with patch.object(om, 'pod_models', side_effect=AssertionError('must not call pod_models after pruned op clearance')):
                    self.assertEqual(om.sweep(store, now=clock()), [])

                # a16.3: failed resume after receipt loss reuses existing op-specific Pod notice and retry closes all open Pod notices.
                op3 = store.create({
                    'capability': 'dev.orca.maintain', 'state': 'failed',
                    'epoch': store.state()['epoch'], 'summary': 'Drain 3',
                    'args': {'action': 'drain'},
                })
                om._acquire_maint_pod_hold(store, op3['id'], 1800, clock=clock)
                rep3 = om.sweep(store, now=clock())
                orig_pod_notice = rep3[0]['notice']['request']
                om._maint_pod_hold_path(store).unlink()

                def fail_unpause(*words):
                    if '--unpause' in words:
                        return 1, 'pod unpause failed'
                    return pod_models(*words)

                with patch.object(om, 'pod_models', side_effect=fail_unpause):
                    om.release_holds(store, orca, by='resume', now=clock(), clock=clock)
                rep3_after_fail = om.sweep(store, now=clock())
                self.assertEqual(len(rep3_after_fail), 1)
                open_pod_rows = [
                    r for r in Requests(store).rows()
                    if str(r.get('reference') or '').startswith('notice:orca-pod-hold:') and r.get('state') != 'closed'
                ]
                self.assertEqual(len(open_pod_rows), 1, 'must not leave duplicate open Pod-only rows')
                self.assertEqual(open_pod_rows[0]['id'], orig_pod_notice)

                om.release_holds(store, orca, by='resume', now=clock(), clock=clock)
                self.assertEqual(Requests(store).get(orig_pod_notice)['state'], 'closed',
                                 'unscoped verified resume must close all open Pod-only rows immediately')


class Issue1161ForegroundCensusTests(unittest.TestCase):
    """Regression tests for #1161: CAP_DAC_READ_SEARCH-safe foreground-job and recent-output census."""

    def test_foreground_jobs_pipeline_exited_leader_set_plus_m_and_mixed_leaderless_synthetic(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            cgroup, proc = root / 'cg', root / 'proc'
            cgroup.mkdir()
            (cgroup / 'cgroup.procs').write_text(
                '10\n21\n30\n31\n40\n41\n50\n51\n60\n61\n71\n72\n80\n81\n82\n90\n91\n92\n93\n94\n95\n'
            )
            entries = [
                # Exited-leader pipeline (leader 20 gone, sleep 21 alive in pgrp=tpgid=20).
                (10, 'bash', 'S', 10, 34816, 20, 10, b'bash\0-i\0', 1),
                (21, 'sleep', 'S', 20, 34816, 20, 10, b'sleep\030\0', 10),
                # set +m child sharing foreground pgrp fails closed as busy (stat+cmdline boundary).
                (30, 'bash', 'S', 30, 34817, 30, 30, b'bash\0-i\0', 1),
                (31, 'tail', 'S', 30, 34817, 30, 30, b'tail\0-f\0', 30),
                # set +m foreground children (`make`, `python3`, `curl`).
                (40, 'bash', 'S', 40, 34818, 40, 40, b'bash\0-i\0', 1),
                (41, 'make', 'S', 40, 34818, 40, 40, b'make\0', 40),
                (50, 'bash', 'S', 50, 34819, 50, 50, b'bash\0-i\0', 1),
                (51, 'python3', 'S', 50, 34819, 50, 50, b'python3\0', 50),
                (60, 'bash', 'S', 60, 34820, 60, 60, b'bash\0-i\0', 1),
                (61, 'curl', 'S', 60, 34820, 60, 60, b'curl\0', 60),
                # Mixed leaderless group: agent `codex` + non-agent `cargo`.
                (71, 'codex', 'S', 70, 34821, 70, 69, b'codex\0', 69),
                (72, 'cargo', 'S', 70, 34821, 70, 69, b'cargo\0', 69),
                # a6.3 & a7.4: live agent leader `node` (80, parent=10) with unrelated sibling `awk` (81, parent=10 -> kept)
                # AND actual non-agent descendant `rg` (82, parent=80 -> suppressed under agent leader).
                (80, 'node', 'S', 80, 34822, 80, 10, b'node\0', 10),
                (81, 'awk', 'S', 80, 34822, 80, 10, b'awk\0', 10),
                (82, 'rg', 'S', 80, 34822, 80, 10, b'rg\0', 80),
                # a6.2: lone shell with empty/unreadable cmdline fails closed (busy).
                (90, 'bash', 'S', 90, 34823, 90, 90, b'', 1),
                # Running ('R') interactive shell fails closed (busy).
                (91, 'zsh', 'R', 91, 34824, 91, 91, b'zsh\0-i\0', 1),
                # Standard zero-operand interactive startup flags (`-il`, `-fi`, `--login`) are idle.
                (92, 'bash', 'S', 92, 34825, 92, 92, b'bash\0-il\0', 1),
                (93, 'zsh', 'S', 93, 34826, 93, 93, b'zsh\0-fi\0', 1),
                (94, 'bash', 'S', 94, 34827, 94, 94, b'bash\0--login\0', 1),
                # Non-allowlisted shell options (`-s`) fail closed (busy).
                (95, 'sh', 'S', 95, 34828, 95, 95, b'sh\0-s\0', 1),
            ]
            for pid, comm, state, pgrp, tty, tpgid, session, cmdline, ppid in entries:
                pdir = proc / str(pid)
                pdir.mkdir(parents=True)
                (pdir / 'stat').write_text(
                    f'{pid} ({comm}) {state} {ppid} {pgrp} {session} {tty} {tpgid} 0 0 0 0 0 0 0 0 0 0 0 0 0 100 0 0\n'
                )
                (pdir / 'cmdline').write_bytes(cmdline)
                # Under CAP_DAC_READ_SEARCH (no CAP_SYS_PTRACE), wchan reads as '0' and fd is unreadable.
                (pdir / 'wchan').write_text('0\n')
            fg = FOREGROUND_JOBS(cgroup, proc)
            self.assertEqual(
                sorted(fg['jobs']),
                [
                    'awk', 'bash (a script)', 'cargo', 'curl', 'make',
                    'python3', 'sh (a script)', 'sleep', 'tail', 'zsh (a script)',
                ],
            )
            self.assertNotIn('rg', fg['jobs'])
            self.assertEqual(fg['agents'], 2)

            # a6.4: leaderless member classified once even if _agent_leader flips between calls.
            cg2 = root / 'cg2'
            cg2.mkdir()
            (cg2 / 'cgroup.procs').write_text('72\n')
            flips = iter([False, True])
            with patch.object(om, '_agent_leader', side_effect=lambda *a: next(flips, True)):
                fg2 = FOREGROUND_JOBS(cg2, proc)
            self.assertEqual(fg2, {'jobs': ['cargo'], 'agents': 0})

    def test_real_pty_idle_shells_scripts_loops_pipelines_and_set_plus_m_regression(self):
        import fcntl
        import pty
        import select
        import shlex
        import shutil
        import signal
        import subprocess
        import sys
        import termios
        import time

        def run_pty_case(
            cmds, expect_job, *, shell_argv=('bash', '--norc', '--noprofile', '-i'),
            expect_agents=None, confine_proc=False, cwd=None, ready=None, sleep_child=False,
        ):
            master, slave = pty.openpty()

            def acquire_ctty():
                os.setsid()
                fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

            proc_sh = subprocess.Popen(
                list(shell_argv),
                stdin=slave, stdout=slave, stderr=slave,
                cwd=cwd,
                preexec_fn=acquire_ctty,
            )
            os.close(slave)
            pids = []
            try:
                time.sleep(0.25)
                for cmd in cmds:
                    os.write(master, (cmd + '\n').encode())
                deadline = time.monotonic() + 3
                if sleep_child:
                    # Observe exec independently of the foreground classifier, including background jobs.
                    shell = pathlib.Path('/proc', str(proc_sh.pid))
                    children = shell / 'task' / str(proc_sh.pid) / 'children'
                    def sleep_started():
                        for child in children.read_text().split():
                            try:
                                name = (shell.parent / child / 'comm').read_text().strip()
                            except FileNotFoundError:
                                continue  # The short-lived pipeline leader exited.
                            if name == 'sleep':
                                return (shell / 'stat').read_text().rpartition(') ')[2].startswith('S ')
                        return False

                    while not sleep_started():
                        self.assertLess(time.monotonic(), deadline, 'The PTY fixture did not start sleep.')
                        time.sleep(0.01)
                if ready is not None:
                    output = b''
                    while ready not in output:
                        readable, _, _ = select.select([master], [], [], max(0, deadline - time.monotonic()))
                        self.assertTrue(readable, 'The PTY fixture did not start its named child.')
                        output += os.read(master, 4096)
                shell_tty = 0
                for entry in pathlib.Path('/proc').iterdir():
                    if not entry.name.isdigit():
                        continue
                    try:
                        parsed = om._parse((entry / 'stat').read_text())
                    except (OSError, ValueError, IndexError):
                        continue
                    if parsed.session == proc_sh.pid:
                        pids.append(int(entry.name))
                        if int(entry.name) == proc_sh.pid:
                            shell_tty = parsed.tty
                # a6.6: positively assert the shell acquired its controlling TTY and entered the census.
                self.assertGreater(shell_tty, 0, f'shell {shell_argv} must own a controlling TTY')
                with tempfile.TemporaryDirectory() as d:
                    root = pathlib.Path(d)
                    cg = root / 'cg'
                    cg.mkdir()
                    (cg / 'cgroup.procs').write_text('\n'.join(str(p) for p in sorted(pids)) + '\n')
                    if confine_proc:
                        # Mirror CAP_DAC_READ_SEARCH-only confinement: readable stat/cmdline, wchan=0, fd->EACCES.
                        cproc = root / 'proc'
                        for p in sorted(pids):
                            pdir = cproc / str(p)
                            (pdir / 'fd').mkdir(parents=True)
                            (pdir / 'stat').write_bytes((pathlib.Path('/proc') / str(p) / 'stat').read_bytes())
                            (pdir / 'cmdline').write_bytes((pathlib.Path('/proc') / str(p) / 'cmdline').read_bytes())
                            (pdir / 'wchan').write_text('0\n')
                            os.chmod(pdir / 'fd', 0o000)
                        try:
                            fg = FOREGROUND_JOBS(cg, cproc)
                        finally:
                            for p in sorted(pids):
                                os.chmod(cproc / str(p) / 'fd', 0o700)
                    else:
                        fg = FOREGROUND_JOBS(cg, pathlib.Path('/proc'))
                self.assertIsNotNone(fg)
                if expect_job:
                    self.assertIn(expect_job, fg['jobs'])
                else:
                    self.assertEqual(fg['jobs'], [])
                if expect_agents is not None:
                    self.assertEqual(fg['agents'], expect_agents)
            finally:
                # a11.8: quiesce the fixture shell before scanning /proc, and bind each child kill to a
                # pidfd verified against this exact session so no newly forked child or reused PID escapes.
                try:
                    os.kill(proc_sh.pid, signal.SIGSTOP)
                except OSError:
                    pass
                for entry in pathlib.Path('/proc').iterdir():
                    if not entry.name.isdigit():
                        continue
                    p = int(entry.name)
                    if p == proc_sh.pid:
                        continue
                    try:
                        parsed = om._parse((entry / 'stat').read_text())
                    except (OSError, ValueError, IndexError):
                        continue
                    if parsed.session != proc_sh.pid:
                        continue
                    pidfd = None
                    try:
                        pidfd = os.pidfd_open(p)
                        recheck = om._parse((entry / 'stat').read_text())
                        if recheck.session == proc_sh.pid:
                            signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                    except (OSError, ValueError, IndexError):
                        pass
                    finally:
                        if pidfd is not None:
                            os.close(pidfd)
                try:
                    os.killpg(proc_sh.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    proc_sh.kill()
                    proc_sh.wait(timeout=2)
                except Exception:
                    pass
                os.close(master)

        # Standard zero-operand interactive startup flags are idle on bash and zsh.
        run_pty_case([], None, shell_argv=('bash', '--norc', '--noprofile', '-i'))
        run_pty_case([], None, shell_argv=('bash', '--norc', '--noprofile', '--noediting', '-i'))
        run_pty_case([], None, shell_argv=('bash', '--norc', '--noprofile', '-il'))
        if shutil.which('zsh'):
            run_pty_case([], None, shell_argv=('zsh', '-f', '-i'))
            run_pty_case([], None, shell_argv=('zsh', '-fi'))
            # a10.1, a10.2, a11.1-a11.3: non-allowlisted zsh invocations (`-O FILE`, `+s FILE`, `+c`, `-b -s`,
            # `--no-interactive --stdin`, `-is +i`) all fail closed as busy.
            with tempfile.TemporaryDirectory() as script_dir:
                zscript = pathlib.Path(script_dir) / 'wait.zsh'
                zscript.write_text('read -t 20\n')
                dash_s = pathlib.Path(script_dir) / '-s'
                dash_s.write_text('read -t 20\n')
                run_pty_case([], 'zsh (a script)', shell_argv=('zsh', '-f', '-O', str(zscript)))
                run_pty_case([], 'zsh (a script)', shell_argv=('zsh', '-fis', '+s', str(zscript)))
                run_pty_case([], 'zsh (a script)', shell_argv=('zsh', '-fi', '-b', '-s'), cwd=script_dir)
            run_pty_case([], 'zsh (a script)', shell_argv=('zsh', '-f', '-is', '+c', 'read -t 20'))
            run_pty_case(['echo script-ready; read -t 20'], 'zsh (a script)',
                         shell_argv=('zsh', '-f', '--no-interactive', '--stdin'), ready=b'script-ready\r\n')
            run_pty_case(['echo script-ready; read -t 20'], 'zsh (a script)',
                         shell_argv=('zsh', '-f', '-is', '+i'), ready=b'script-ready\r\n')
        # a9.1, a11.2 & a11.4: non-allowlisted bash/sh invocations (`-s`, `+c`, `sh -is -oc`) fail closed as busy.
        run_pty_case(['exec bash --norc --noprofile -s', 'echo script-ready; read -t 20'], 'bash (a script)',
                     ready=b'script-ready\r\n')
        run_pty_case([], 'bash (a script)', shell_argv=('bash', '--norc', '--noprofile', '-is', '+c', 'read -t 20'))
        run_pty_case([], 'sh (a script)', shell_argv=('sh', '-is', '-oc', 'monitor', 'read -t 20'))
        self.assertIsNotNone(shutil.which('sleep'))
        # Job-controlled background job (`cmd &`) gets its own pgrp != tpgid and is outside the census.
        run_pty_case(['sleep 30 &'], None, sleep_child=True)
        # Pipeline with exited leader is busy.
        run_pty_case(['true | sleep 30'], 'sleep', sleep_child=True)
        # set +m children share the foreground pgrp and fail closed as busy (foreground, background, process substitution).
        run_pty_case(['set +m', 'sleep 30 &'], 'sleep', sleep_child=True)
        run_pty_case(['set +m', 'sleep 30'], 'sleep', sleep_child=True)
        run_pty_case(['set +m', 'read -t 30 < <(sleep 30)'], 'sleep', sleep_child=True)
        # Non-interactive scripts/loops replacing the session leader are busy.
        run_pty_case(["exec bash -c 'echo script-ready; while true; do :; done'"], 'bash (a script)',
                     ready=b'script-ready\r\n')
        run_pty_case(["exec bash --norc --noprofile -ic 'set +m; sleep 30 & read -t 30'"], 'sleep',
                     sleep_child=True)
        # a10.3: a same-group `set +m` child with an agent-like name (`codex`) stays a foreground job (`agents=0`)
        # so an unrelated agent terminal can never cancel it out; a script session leader is also preserved.
        # Set the kernel name directly so the fixture works with a standalone or multicall sleep.
        child = (
            "import ctypes, time; "
            "assert ctypes.CDLL(None).prctl(15, b'codex', 0, 0, 0) == 0; "
            "print('named child ready', flush=True); time.sleep(30)"
        )
        named_job = shlex.join([sys.executable, '-I', '-c', child])
        ready = b'named child ready\r\n'
        run_pty_case(['set +m', f'{named_job} &'], 'codex', expect_agents=0, ready=ready)
        script = shlex.quote(f'set +m; {named_job} & read -t 30')
        run_pty_case(
            [f'exec bash --norc --noprofile -ic {script}'], 'bash (a script)', expect_agents=0, ready=ready,
        )
        # a8.2: under CAP_DAC_READ_SEARCH-only confinement (wchan=0, fd->EACCES), an idle owner shell reads idle,
        # a script reads busy, and a `while :; do sleep 1; done` loop reads busy (the sleep child).
        run_pty_case([], None, shell_argv=('bash', '--norc', '--noprofile', '-i'), expect_agents=0, confine_proc=True)
        run_pty_case(["exec bash -c 'sleep 30; true'"], 'bash (a script)', confine_proc=True, sleep_child=True)
        run_pty_case(['while :; do sleep 1; done'], 'sleep', confine_proc=True, sleep_child=True)


class TaskCleanupUnknownCompensationTests(Harness):
    def test_outer_drain_compensation_preserves_receipt_until_timed_out_task_stops(self):
        import subprocess
        import om_admin_store as st
        import om_core as c
        import om_hermes_broker as hb

        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = tmp / 'owner-home'
        (home / '.config/pod').mkdir(parents=True, mode=0o700)
        self.store = st.Store(tmp / 'admin', tmp / 'anchor')
        self.store.init()
        self.store.create({
            'id': 'op-aaaaaaaaaaaa', 'capability': 'dev.orca.maintain', 'epoch': 1, 'state': 'running',
            'args': {'action': 'drain'},
        })
        self.orca.automation('a', True)
        stop_rc = [1]
        drained = {}

        def fake_run(argv, **_kw):
            if argv[0] == '/usr/bin/systemctl' and argv[1] == 'stop':
                return subprocess.CompletedProcess(argv, stop_rc[0], b'', b'')
            unit = next(a.removeprefix('--unit=') for a in argv if a.startswith('--unit='))
            if '--drain' in argv:
                raise subprocess.TimeoutExpired(argv, 15)
            if '--unpause' in argv:
                drained.clear()
                return subprocess.CompletedProcess(argv, 0, b'ok\n', b'')
            payload = json.dumps({
                'schema': 'pod-models/v1',
                'status': {
                    'preferences': {
                        'status': 'ok',
                        'paused_agents': [],
                        'paused_meta': {},
                        'soft_drained_agents': list(drained),
                        'soft_drained_meta': drained,
                    },
                },
            }).encode()
            return subprocess.CompletedProcess(
                argv, 0, payload, ('\nom-read-complete:' + unit + ':0\n').encode())

        with (patch.object(c, 'HOME', home),
              patch.object(hb, 'HOME', home),
              patch.object(om.os, 'geteuid', return_value=0),
              patch.object(hb.subprocess, 'run', side_effect=fake_run)):
            with self.assertRaises(ex.StepError) as raised:
                self.run_step('drain')

        receipt = om._maint_pod_hold_path(self.store)
        self.assertTrue(receipt.exists(), 'outer compensation must preserve receipt on task_cleanup_unknown')
        saved = json.loads(receipt.read_text())
        self.assertEqual(saved['state'], 'task_cleanup_unknown')
        self.assertTrue(saved['unit'].startswith('om-hermes-task-'))
        self.assertFalse(raised.exception.definite)
        self.assertIn('Pod coordinator drain hold', str(raised.exception))

        # a4.3: _inspect_maint_pod_hold reports unknown (never expired) and resume planning surfaces it.
        inspected = om._inspect_maint_pod_hold(self.store)
        self.assertEqual(inspected['state'], 'unknown')
        self.assertTrue(inspected.get('task_cleanup_unknown'))
        plan = om.plan({'action': 'resume'}, {'store': self.store})
        self.assertIn('timed-out Pod drain task', plan['notice'])
        self.assertNotIn('no active Pod hold remains', plan['notice'])

        # a4.1: a later drain (new op or same-op refresh) refuses without overwriting the saved unit.
        with (patch.object(c, 'HOME', home),
              patch.object(hb, 'HOME', home),
              patch.object(om.os, 'geteuid', return_value=0),
              patch.object(hb.subprocess, 'run', side_effect=AssertionError('must not spawn new drain'))):
            for retry_op in ('op-aaaaaaaaaaaa', 'op-bbbbbbbbbbbb'):
                with self.subTest(retry_op=retry_op), self.assertRaises(ex.StepError) as retry_err:
                    om._acquire_maint_pod_hold(self.store, retry_op, 600, now=1_700_000_000.0)
                self.assertFalse(retry_err.exception.definite)
                self.assertTrue(retry_err.exception.data.get('task_cleanup_unknown'))
                self.assertEqual(json.loads(receipt.read_text())['unit'], saved['unit'])

        # a4.3: outer resume refuses while stop still fails, then unpauses late-landed hold and clears receipt.
        for agent in om.POD_DRAIN_AGENTS:
            drained[agent] = {
                'agent': agent, 'owner': om.POD_MAINT_OWNER,
                'reason': 'Orca drain op-aaaaaaaaaaaa', 'until': '2099-01-01T00:00:00Z',
            }
        with (patch.object(c, 'HOME', home),
              patch.object(hb, 'HOME', home),
              patch.object(om.os, 'geteuid', return_value=0),
              patch.object(hb.subprocess, 'run', side_effect=fake_run)):
            with self.assertRaises(ex.StepError):
                self.run_step('resume')
            self.assertTrue(receipt.exists())

            stop_rc[0] = 0
            resumed = self.run_step('resume')
            self.assertIsInstance(resumed, dict)
            self.assertFalse(receipt.exists())
            self.assertEqual(drained, {})

    def test_failed_task_cleanup_unknown_receipt_write_still_preserves_acquiring_receipt(self):
        import subprocess
        import om_admin_store as st
        import om_core as c
        import om_hermes_broker as hb

        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = tmp / 'owner-home'
        (home / '.config/pod').mkdir(parents=True, mode=0o700)
        self.store = st.Store(tmp / 'admin', tmp / 'anchor')
        self.store.init()
        self.store.create({
            'id': 'op-aaaaaaaaaaaa', 'capability': 'dev.orca.maintain', 'epoch': 1, 'state': 'running',
            'args': {'action': 'drain'},
        })
        self.orca.automation('a', True)
        real_write_atomic = st.write_atomic
        write_calls = [0]

        def fail_second_receipt_write(path, data, *args, **kwargs):
            if pathlib.Path(path).name == 'maint-pod-hold.json':
                write_calls[0] += 1
                if write_calls[0] == 2:
                    raise OSError('disk full')
            return real_write_atomic(path, data, *args, **kwargs)

        def fake_run(argv, **_kw):
            if argv[0] == '/usr/bin/systemctl' and argv[1] == 'stop':
                return subprocess.CompletedProcess(argv, 1, b'', b'stop failed')
            unit = next(a.removeprefix('--unit=') for a in argv if a.startswith('--unit='))
            if '--drain' in argv:
                raise subprocess.TimeoutExpired(argv, 15)
            payload = json.dumps({
                'schema': 'pod-models/v1',
                'status': {'preferences': {
                    'status': 'ok', 'paused_agents': [], 'paused_meta': {},
                    'soft_drained_agents': [], 'soft_drained_meta': {},
                }},
            }).encode()
            return subprocess.CompletedProcess(
                argv, 0, payload, ('\nom-read-complete:' + unit + ':0\n').encode())

        with (patch.object(c, 'HOME', home),
              patch.object(hb, 'HOME', home),
              patch.object(om.os, 'geteuid', return_value=0),
              patch.object(st, 'write_atomic', side_effect=fail_second_receipt_write),
              patch.object(hb.subprocess, 'run', side_effect=fake_run)):
            with self.assertRaises(ex.StepError) as raised:
                self.run_step('drain')

        receipt = om._maint_pod_hold_path(self.store)
        self.assertTrue(receipt.exists(), 'outer compensation must preserve acquiring receipt on write failure')
        saved = json.loads(receipt.read_text())
        self.assertEqual(saved['state'], 'acquiring')
        self.assertTrue(saved['unit'].startswith('om-hermes-task-'))
        self.assertFalse(raised.exception.definite)
        self.assertIn('Pod coordinator drain hold', str(raised.exception))

        # a6.1: even with acquiring state after write failure, inspect/drain/resume all fail closed on saved unit.
        inspected = om._inspect_maint_pod_hold(self.store)
        self.assertEqual(inspected['state'], 'unknown')
        self.assertTrue(inspected.get('task_cleanup_unknown'))
        with (patch.object(c, 'HOME', home),
              patch.object(hb, 'HOME', home),
              patch.object(om.os, 'geteuid', return_value=0),
              patch.object(hb.subprocess, 'run', side_effect=AssertionError('must not overwrite acquiring unit'))):
            with self.assertRaises(ex.StepError):
                om._acquire_maint_pod_hold(self.store, 'op-bbbbbbbbbbbb', 600, now=1_700_000_000.0)
        stop_rc = [1]

        def resume_run(argv, **_kw):
            if argv[0] == '/usr/bin/systemctl' and argv[1] == 'stop':
                return subprocess.CompletedProcess(argv, stop_rc[0], b'', b'')
            unit = next(a.removeprefix('--unit=') for a in argv if a.startswith('--unit='))
            payload = json.dumps({
                'schema': 'pod-models/v1',
                'status': {'preferences': {
                    'status': 'ok', 'paused_agents': [], 'paused_meta': {},
                    'soft_drained_agents': [], 'soft_drained_meta': {},
                }},
            }).encode()
            return subprocess.CompletedProcess(argv, 0, payload, ('\nom-read-complete:' + unit + ':0\n').encode())

        with (patch.object(c, 'HOME', home),
              patch.object(hb, 'HOME', home),
              patch.object(om.os, 'geteuid', return_value=0),
              patch.object(hb.subprocess, 'run', side_effect=resume_run)):
            with self.assertRaises(ex.StepError):
                self.run_step('resume')
            self.assertTrue(receipt.exists())
            stop_rc[0] = 0
            self.run_step('resume')
            self.assertFalse(receipt.exists())

    def test_unpause_task_cleanup_unknown_persists_unit_and_blocks_later_drain_until_stopped(self):
        import subprocess
        import om_admin_store as st
        import om_core as c
        import om_hermes_broker as hb

        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = tmp / 'owner-home'
        (home / '.config/pod').mkdir(parents=True, mode=0o700)
        self.store = st.Store(tmp / 'admin', tmp / 'anchor')
        self.store.init()
        self.store.create({
            'id': 'op-aaaaaaaaaaaa', 'capability': 'dev.orca.maintain', 'epoch': 1, 'state': 'running',
            'args': {'action': 'resume'},
        })
        drained = {
            agent: {
                'agent': agent, 'owner': om.POD_MAINT_OWNER,
                'reason': 'Orca drain op-aaaaaaaaaaaa', 'until': '2099-01-01T00:00:00Z',
            }
            for agent in om.POD_DRAIN_AGENTS
        }
        receipt = om._maint_pod_hold_path(self.store)
        st.write_atomic(receipt, st.canonical({
            'op': 'op-aaaaaaaaaaaa', 'agents': list(om.POD_DRAIN_AGENTS), 'state': 'held', 'holds': drained,
        }))
        stop_rc = [1]
        unpause_fail = [True]
        stopped_units = []

        def fake_run(argv, **_kw):
            if argv[0] == '/usr/bin/systemctl' and argv[1] == 'stop':
                stopped_units.append(argv[3])
                return subprocess.CompletedProcess(argv, stop_rc[0], b'', b'')
            unit = next(a.removeprefix('--unit=') for a in argv if a.startswith('--unit='))
            if '--unpause' in argv:
                if unpause_fail[0]:
                    raise subprocess.TimeoutExpired(argv, 15)
                drained.clear()
                return subprocess.CompletedProcess(argv, 0, b'ok\n', b'')
            payload = json.dumps({
                'schema': 'pod-models/v1',
                'status': {'preferences': {
                    'status': 'ok', 'paused_agents': [], 'paused_meta': {},
                    'soft_drained_agents': list(drained), 'soft_drained_meta': drained,
                }},
            }).encode()
            return subprocess.CompletedProcess(argv, 0, payload, ('\nom-read-complete:' + unit + ':0\n').encode())

        with (patch.object(c, 'HOME', home),
              patch.object(hb, 'HOME', home),
              patch.object(om.os, 'geteuid', return_value=0),
              patch.object(hb.subprocess, 'run', side_effect=fake_run)):
            with self.assertRaises(ex.StepError):
                self.run_step('resume')
            self.assertTrue(receipt.exists())
            saved = json.loads(receipt.read_text())
            self.assertEqual(saved['state'], 'task_cleanup_unknown')
            self.assertTrue(saved['unit'].startswith('om-hermes-task-'))
            self.assertEqual(om._inspect_maint_pod_hold(self.store)['state'], 'unknown')

            with self.assertRaises(ex.StepError):
                om._acquire_maint_pod_hold(self.store, 'op-bbbbbbbbbbbb', 600, now=1_700_000_000.0)

            stop_rc[0] = 0
            unpause_fail[0] = False
            self.run_step('resume')
            self.assertIn(saved['unit'] + '.service', stopped_units)
            self.assertFalse(receipt.exists())
            self.assertEqual(drained, {})

    def test_crash_window_receipt_recovers_once_missing_unit_past_deadline_or_after_reboot(self):
        import subprocess
        import om_admin_store as st
        import om_core as c
        import om_hermes_broker as hb

        for state in ('acquiring', 'releasing'):
            for mode in ('past_deadline', 'new_boot'):
                with self.subTest(state=state, mode=mode):
                    tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
                    home = tmp / 'owner-home'
                    (home / '.config/pod').mkdir(parents=True, mode=0o700)
                    self.store = st.Store(tmp / 'admin', tmp / 'anchor')
                    self.store.init()
                    self.store.create({
                        'id': 'op-aaaaaaaaaaaa', 'capability': 'dev.orca.maintain', 'epoch': 1, 'state': 'running',
                        'args': {'action': 'resume'},
                    })
                    deadline = 200_000_000_000
                    receipt = om._maint_pod_hold_path(self.store)
                    st.write_atomic(receipt, st.canonical({
                        'op': 'op-aaaaaaaaaaaa', 'agents': list(om.POD_DRAIN_AGENTS), 'state': state,
                        'unit': 'om-hermes-task-aabbccddeeff', 'deadline_ns': deadline, 'boot_id': 'boot-old',
                    }))
                    mono = [deadline - 1_000_000]
                    cur_boot = ['boot-old']

                    def fake_run(argv, **_kw):
                        if argv[0] == '/usr/bin/systemctl' and argv[1] == 'stop':
                            return subprocess.CompletedProcess(argv, 5, b'', b'Unit not loaded')
                        if argv[0] == '/usr/bin/systemctl' and argv[1] == 'show':
                            return subprocess.CompletedProcess(argv, 0, 'not-found\n', '')
                        unit = next(a.removeprefix('--unit=') for a in argv if a.startswith('--unit='))
                        payload = json.dumps({
                            'schema': 'pod-models/v1',
                            'status': {'preferences': {
                                'status': 'ok', 'paused_agents': [], 'paused_meta': {},
                                'soft_drained_agents': [], 'soft_drained_meta': {},
                            }},
                        }).encode()
                        return subprocess.CompletedProcess(
                            argv, 0, payload, ('\nom-read-complete:' + unit + ':0\n').encode())

                    with (patch.object(c, 'HOME', home),
                          patch.object(hb, 'HOME', home),
                          patch.object(c, 'boot_id', side_effect=lambda: cur_boot[0]),
                          patch.object(hb.time, 'monotonic_ns', side_effect=lambda: mono[0]),
                          patch.object(om.os, 'geteuid', return_value=0),
                          patch.object(hb.subprocess, 'run', side_effect=fake_run)):
                        # Before deadline on same boot: refuses and keeps receipt.
                        with self.assertRaises(ex.StepError):
                            self.run_step('resume')
                        self.assertTrue(receipt.exists())

                        if mode == 'past_deadline':
                            mono[0] = deadline
                        else:
                            cur_boot[0] = 'boot-new'
                        self.run_step('resume')
                        self.assertFalse(receipt.exists())


class PodDrainOwnerMigrationTests(unittest.TestCase):
    """#362 part 2: new holds use om-drain/om-drained; legacy ce-dev-drain/ce-dev-drained holds stay recognized and releasable."""

    def _make_store(self):
        import om_admin_store as st
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = st.Store(tmp / 'admin', tmp / 'anchor')
        store.init()
        return store

    @staticmethod
    def _status_payload(paused, drained):
        return json.dumps({
            'schema': 'pod-models/v1',
            'status': {'preferences': {
                'status': 'ok',
                'paused_agents': list(paused),
                'paused_meta': copy.deepcopy(paused),
                'soft_drained_agents': list(drained),
                'soft_drained_meta': copy.deepcopy(drained),
            }},
        })

    def _fake_pod_models(self, paused, drained, calls, *, now=1_700_000_000.0, fail_on_owner=None):
        def _active_owner(entry):
            if not isinstance(entry, dict) or entry.get('owner') is None:
                return None
            return entry['owner'] if om._hold_active_at(entry, now)[0] else None

        def fake(*words):
            calls.append(list(words))
            if words == ('status', '--json'):
                return 0, self._status_payload(paused, drained)
            if '--unpause' in words:
                owner = words[words.index('--owner') + 1]
                targets = [words[i + 1] for i, w in enumerate(words) if w == '--unpause']
                for agent in targets:
                    for holds_map in (paused, drained):
                        existing_owner = _active_owner(holds_map.get(agent))
                        if existing_owner is not None and existing_owner != owner:
                            return 1, f'pool_hold_owned: The {agent} hold is owned by {existing_owner}.'
                for agent in targets:
                    paused.pop(agent, None)
                    drained.pop(agent, None)
                return 0, 'ok'
            if '--drain' in words:
                owner = words[words.index('--owner') + 1]
                reason = words[words.index('--reason') + 1]
                ttl = int(words[words.index('--ttl') + 1])
                targets = [words[i + 1] for i, w in enumerate(words) if w == '--drain']
                if fail_on_owner is not None and owner == fail_on_owner:
                    return 1, f'injected failure for {owner}'
                # Enforce Pod's pool_hold_owned check (kit/lib/pod/models/edit.py:846-851) atomically.
                for agent in targets:
                    for holds_map in (paused, drained):
                        existing_owner = _active_owner(holds_map.get(agent))
                        if existing_owner is not None and existing_owner != owner:
                            return 1, f'pool_hold_owned: The {agent} hold is owned by {existing_owner}.'
                for agent in targets:
                    drained[agent] = {
                        'agent': agent, 'owner': owner, 'reason': reason, 'ttl': ttl,
                        'until': om_orca_window.utc(int(now) + ttl),
                    }
                return 0, 'ok'
            return 1, 'unexpected command'
        return fake

    def test_new_maint_hold_uses_om_drain_owner(self):
        self.assertEqual(om.POD_MAINT_OWNER, 'om-drain')
        self.assertEqual(om.POD_DRAIN_OWNER, 'om-drained')
        store = self._make_store()
        paused, drained, calls = {}, {}, []
        with patch.object(om, 'pod_models', side_effect=self._fake_pod_models(paused, drained, calls)):
            res = om._acquire_maint_pod_hold(store, 'op-111111111111', 600, now=1_700_000_000.0)
        self.assertEqual(res['state'], 'held')
        self.assertEqual(set(res['agents']), set(om.POD_DRAIN_AGENTS))
        for agent in om.POD_DRAIN_AGENTS:
            self.assertEqual(drained[agent]['owner'], 'om-drain')
        drain_calls = [c for c in calls if '--drain' in c]
        self.assertEqual(len(drain_calls), 1)
        self.assertEqual(drain_calls[0][drain_calls[0].index('--owner') + 1], 'om-drain')

    def test_legacy_maint_hold_recognized_adopted_and_released_after_update(self):
        import om_admin_store as st
        for with_receipt in (True, False):
            with self.subTest(with_receipt=with_receipt):
                store = self._make_store()
                until = om_orca_window.utc(1_700_001_200)
                drained = {
                    agent: {
                        'agent': agent, 'owner': om.LEGACY_POD_MAINT_OWNER,
                        'reason': 'Orca drain op-old000000001', 'ttl': 1200, 'until': until,
                    }
                    for agent in om.POD_DRAIN_AGENTS
                }
                receipt = om._maint_pod_hold_path(store)
                if with_receipt:
                    st.write_atomic(receipt, st.canonical({
                        'op': 'op-old000000001', 'agents': list(om.POD_DRAIN_AGENTS),
                        'state': 'held', 'holds': copy.deepcopy(drained),
                    }))
                paused, calls = {}, []
                with patch.object(om, 'pod_models', side_effect=self._fake_pod_models(paused, drained, calls)):
                    inspected = om._inspect_maint_pod_hold(store, now=1_700_000_000.0)
                    self.assertEqual(inspected['state'], 'active')
                    self.assertEqual(set(inspected['active_agents']), set(om.POD_DRAIN_AGENTS))
                    self.assertFalse(om._independent_hold(paused, drained, 'codex', 1_700_000_000.0))

                    adopted = om._acquire_maint_pod_hold(
                        store, 'op-new000000002', 600, now=1_700_000_000.0, required_until=1_700_000_600.0,
                    )
                    self.assertEqual(adopted['state'], 'preserved')
                    self.assertTrue(adopted['adopted'])

                    released = om._release_maint_pod_hold(store, now=1_700_000_000.0)
                self.assertFalse(released['failed'])
                self.assertEqual(set(released['released']), set(om.POD_DRAIN_AGENTS))
                self.assertEqual(drained, {})
                self.assertFalse(receipt.exists())
                unpause_calls = [c for c in calls if '--unpause' in c]
                self.assertEqual(unpause_calls, [[
                    '--unpause', 'codex', '--unpause', 'claude', '--unpause', 'antigravity',
                    '--owner', 'ce-dev-drain',
                ]])

    def test_mixed_legacy_and_new_maint_holds_release_each_with_its_own_owner(self):
        store = self._make_store()
        until = om_orca_window.utc(1_700_001_200)
        drained = {
            'codex': {
                'agent': 'codex', 'owner': om.LEGACY_POD_MAINT_OWNER,
                'reason': 'Orca drain op-old', 'ttl': 1200, 'until': until,
            },
            'claude': {
                'agent': 'claude', 'owner': om.POD_MAINT_OWNER,
                'reason': 'Orca drain op-new', 'ttl': 1200, 'until': until,
            },
            'antigravity': {
                'agent': 'antigravity', 'owner': om.POD_MAINT_OWNER,
                'reason': 'Orca drain op-new', 'ttl': 1200, 'until': until,
            },
        }
        paused, calls = {}, []
        with patch.object(om, 'pod_models', side_effect=self._fake_pod_models(paused, drained, calls)):
            inspected = om._inspect_maint_pod_hold(store, now=1_700_000_000.0)
            self.assertEqual(inspected['state'], 'active')
            self.assertEqual(set(inspected['active_agents']), set(om.POD_DRAIN_AGENTS))

            released = om._release_maint_pod_hold(store, now=1_700_000_000.0)
        self.assertFalse(released['failed'])
        self.assertEqual(set(released['released']), set(om.POD_DRAIN_AGENTS))
        self.assertEqual(drained, {})
        unpause_calls = [c for c in calls if '--unpause' in c]
        self.assertEqual(unpause_calls, [
            ['--unpause', 'claude', '--unpause', 'antigravity', '--owner', 'om-drain'],
            ['--unpause', 'codex', '--owner', 'ce-dev-drain'],
        ])

    def test_legacy_drained_card_hold_never_released_by_ordinary_restart_path_and_releases_via_card_path(self):
        import om_admin_store as st
        store = self._make_store()
        until = om_orca_window.utc(1_700_003_600)
        card_id = 'oq-legacy-362'
        # Even without the 'DRAINED card ' reason prefix, owner ce-dev-drained must still be treated as a DRAINED hold.
        drained = {
            agent: {
                'agent': agent, 'owner': om.LEGACY_POD_DRAIN_OWNER,
                'reason': 'legacy drained hold', 'ttl': 3600, 'until': until,
            }
            for agent in om.POD_DRAIN_AGENTS
        }
        paused, calls = {}, []
        with patch.object(om, 'pod_models', side_effect=self._fake_pod_models(paused, drained, calls)):
            inspected = om._inspect_maint_pod_hold(store, now=1_700_000_000.0)
            self.assertEqual(inspected['state'], 'card')
            self.assertEqual(set(inspected['card_agents']), set(om.POD_DRAIN_AGENTS))

            with self.assertRaises(ex.StepError):
                om._acquire_maint_pod_hold(store, 'op-standalone', 600, now=1_700_000_000.0)

            released = om._release_maint_pod_hold(store, now=1_700_000_000.0)
            self.assertFalse(released['failed'])
            self.assertEqual(released['released'], [])
            self.assertEqual(set(drained), set(om.POD_DRAIN_AGENTS))
            self.assertEqual([c for c in calls if '--unpause' in c], [])

            record = {
                'card': card_id, 'epoch': 1, 'ttl': 3600,
                'holds': copy.deepcopy(drained),
            }
            st.write_atomic(om._pod_hold_path(store), st.canonical(record))
            om.check_pod_drain_hold(store, card_id, now=1_700_000_000.0)

            admin = Mock()
            admin.store = store
            admin.state.return_value = {'mode': 'normal', 'epoch': 1}
            admin._active_drain_hold.return_value = None
            self.assertTrue(om._release_pod_hold(admin, record))
        self.assertEqual(drained, {})
        self.assertFalse(om._pod_hold_path(store).exists())
        self.assertEqual([c for c in calls if '--unpause' in c], [[
            '--unpause', 'codex', '--unpause', 'claude', '--unpause', 'antigravity',
            '--owner', 'ce-dev-drained',
        ]])

    def test_same_op_renews_legacy_holds_in_place_across_update_and_releases(self):
        import om_admin_store as st
        store = self._make_store()
        op_id = 'op-same00000001'
        old_until = om_orca_window.utc(1_700_000_300)
        drained = {
            agent: {
                'agent': agent, 'owner': om.LEGACY_POD_MAINT_OWNER,
                'reason': 'Orca drain ' + op_id, 'ttl': 300, 'until': old_until,
            }
            for agent in om.POD_DRAIN_AGENTS
        }
        receipt = om._maint_pod_hold_path(store)
        st.write_atomic(receipt, st.canonical({
            'op': op_id, 'agents': list(om.POD_DRAIN_AGENTS), 'state': 'held', 'holds': copy.deepcopy(drained),
        }))
        paused, calls = {}, []
        with patch.object(om, 'pod_models', side_effect=self._fake_pod_models(paused, drained, calls)):
            renewed = om._acquire_maint_pod_hold(store, op_id, 1200, now=1_700_000_000.0)
            self.assertEqual(renewed['state'], 'held')
            self.assertEqual(set(renewed['agents']), set(om.POD_DRAIN_AGENTS))
            # Renewed in place under ce-dev-drain with no unpause gap before drain.
            self.assertEqual([c for c in calls if '--unpause' in c], [])
            drain_calls = [c for c in calls if '--drain' in c]
            self.assertEqual(drain_calls, [[
                '--drain', 'codex', '--drain', 'claude', '--drain', 'antigravity',
                '--owner', 'ce-dev-drain', '--reason', 'Orca drain ' + op_id, '--ttl', '1200',
            ]])
            for agent in om.POD_DRAIN_AGENTS:
                self.assertEqual(drained[agent]['owner'], 'ce-dev-drain')
                self.assertEqual(drained[agent]['until'], om_orca_window.utc(1_700_001_200))

            released = om._release_maint_pod_hold(store, now=1_700_000_000.0)
        self.assertFalse(released['failed'])
        self.assertEqual(set(released['released']), set(om.POD_DRAIN_AGENTS))
        self.assertEqual(drained, {})
        self.assertFalse(receipt.exists())

    def test_same_op_renews_mixed_legacy_and_new_holds_without_gap_and_releases(self):
        import om_admin_store as st
        store = self._make_store()
        op_id = 'op-same00000002'
        old_until = om_orca_window.utc(1_700_000_300)
        drained = {
            'codex': {
                'agent': 'codex', 'owner': om.LEGACY_POD_MAINT_OWNER,
                'reason': 'Orca drain ' + op_id, 'ttl': 300, 'until': old_until,
            },
            'claude': {
                'agent': 'claude', 'owner': om.POD_MAINT_OWNER,
                'reason': 'Orca drain ' + op_id, 'ttl': 300, 'until': old_until,
            },
            # antigravity has no active hold -> must acquire under new om-drain owner.
        }
        receipt = om._maint_pod_hold_path(store)
        st.write_atomic(receipt, st.canonical({
            'op': op_id, 'agents': ['codex', 'claude'], 'state': 'held', 'holds': copy.deepcopy(drained),
        }))
        paused, calls = {}, []
        with patch.object(om, 'pod_models', side_effect=self._fake_pod_models(paused, drained, calls)):
            renewed = om._acquire_maint_pod_hold(store, op_id, 1200, now=1_700_000_000.0)
            self.assertEqual(renewed['state'], 'held')
            self.assertEqual(set(renewed['agents']), set(om.POD_DRAIN_AGENTS))
            self.assertEqual([c for c in calls if '--unpause' in c], [])
            drain_calls = [c for c in calls if '--drain' in c]
            self.assertEqual(drain_calls, [
                ['--drain', 'claude', '--drain', 'antigravity', '--owner', 'om-drain',
                 '--reason', 'Orca drain ' + op_id, '--ttl', '1200'],
                ['--drain', 'codex', '--owner', 'ce-dev-drain',
                 '--reason', 'Orca drain ' + op_id, '--ttl', '1200'],
            ])
            self.assertEqual(drained['codex']['owner'], 'ce-dev-drain')
            self.assertEqual(drained['claude']['owner'], 'om-drain')
            self.assertEqual(drained['antigravity']['owner'], 'om-drain')

            released = om._release_maint_pod_hold(store, now=1_700_000_000.0)
        self.assertFalse(released['failed'])
        self.assertEqual(set(released['released']), set(om.POD_DRAIN_AGENTS))
        self.assertEqual(drained, {})
        self.assertFalse(receipt.exists())

    def test_mixed_renewal_second_group_failure_stays_uncertain_and_resumable(self):
        import om_admin_store as st
        store = self._make_store()
        op_id = 'op-same00000003'
        old_until = om_orca_window.utc(1_700_000_300)
        drained = {
            'codex': {
                'agent': 'codex', 'owner': om.LEGACY_POD_MAINT_OWNER,
                'reason': 'Orca drain ' + op_id, 'ttl': 300, 'until': old_until,
            },
            'claude': {
                'agent': 'claude', 'owner': om.POD_MAINT_OWNER,
                'reason': 'Orca drain ' + op_id, 'ttl': 300, 'until': old_until,
            },
        }
        receipt = om._maint_pod_hold_path(store)
        st.write_atomic(receipt, st.canonical({
            'op': op_id, 'agents': ['codex', 'claude'], 'state': 'held', 'holds': copy.deepcopy(drained),
        }))
        paused, calls = {}, []
        with patch.object(om, 'pod_models', side_effect=self._fake_pod_models(
            paused, drained, calls, fail_on_owner=om.LEGACY_POD_MAINT_OWNER,
        )):
            with self.assertRaises(ex.StepError) as ctx:
                om._acquire_maint_pod_hold(store, op_id, 1200, now=1_700_000_000.0)
            self.assertFalse(ctx.exception.definite)
            self.assertEqual(ctx.exception.data, {'pod_hold_uncertain': True})
            self.assertTrue(receipt.exists())
            # Group 1 (om-drain) succeeded and group 2 (ce-dev-drain) remained held; resume releases all cleanly.
            released = om._release_maint_pod_hold(store, now=1_700_000_000.0)
        self.assertFalse(released['failed'])
        self.assertEqual(set(released['released']), set(om.POD_DRAIN_AGENTS))
        self.assertEqual(drained, {})
        self.assertFalse(receipt.exists())


if __name__ == '__main__':
    unittest.main()
