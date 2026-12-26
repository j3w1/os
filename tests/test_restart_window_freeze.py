"""Watch window controls exercised through the lead CLI and the shared admission lock."""
import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
import ce_pod_reads as pod
import ce_start_ready as ready
from ce_dev import cli
from test_start_ready import _make_runner, _pod_row, _worker_list_envelope


class WindowFreeze(unittest.TestCase):
    def setUp(self):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = root / 'state'
        self.rows = [_pod_row('issue-' + n, run='run_' + n,
                              worktree=str(root / ('issue-' + n))) for n in ('101', '102')]
        self.mail = []
        self.fail_target = None
        self.env = ready.StartReadyEnv(
            state_dir=self.state, worktrees_root=root, owner_uid=os.getuid(), euid=os.getuid(),
            verify_lead=lambda project: 'run_lead', run_cmd=self.command,
            # The test's own memory reading, so that the repository's delivery policy applies, not the installed one.
            memory_reader=lambda: (20 * 1024**3, None),
            boot_id_reader=lambda: 'aaaaaaaa-0000-4000-8000-000000000001')

    def command(self, args, *, timeout):
        if args[:3] == ['orca', 'orchestration', 'worker-list']:
            state = args[args.index('--terminal-state') + 1]
            worker = {'terminalState': state, 'runId': 'run_101', 'dispatchId': 'ctx_active',
                      'projection': {'liveness': {'verdict': 'live'}}}
            return 0, _worker_list_envelope([worker] if state == 'active' else []), ''
        if args[:3] == ['orca', 'orchestration', 'send']:
            target = args[args.index('--to') + 1]
            self.mail.append(target)
            if target == self.fail_target:
                return 1, '', 'delivery unavailable'
            return 0, json.dumps({'id': 'req_1', 'ok': True, '_meta': {'runtimeId': 'runtime-a'},
                                  'result': {'messageId': 'msg_' + str(len(self.mail))}}), ''
        payload = json.dumps({'schema': pod.SCHEMA, 'objectives': self.rows})
        runner, _ = _make_runner((0, '[]', ''), (0, payload, ''), terminals=[
            {'handle': 'term_101', 'connected': True, 'orphaned': False, 'executionHostId': 'local',
             'worktreePath': self.rows[0]['worktree'], 'preview': 'private-pane-preview'}])
        return runner(args, timeout=timeout)

    def invoke(self, *args):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            code = ready.main(list(args), env=self.env)
        return code, stream.getvalue()

    def assert_watch_held(self):
        for source in ('watch_start', 'watch_restart'):
            with self.subTest(source=source), self.assertRaises(ready.StartReadyRefused) as caught:
                with ready._admission_attempt(self.env, source):
                    self.fail('Watch crossed the freeze')
            self.assertEqual(caught.exception.code, 'window_frozen')

    def test_before_snapshot_run_mail_and_matching_release(self):
        code, output = self.invoke('--freeze-window', 'window-a')
        self.assertEqual(code, 0, output)
        self.assertCountEqual(self.mail, ['run:run_101', 'run:run_102'])
        snapshots = [p.read_text() for p in self.state.with_name('.start-ready-windows').glob('*.json') if 'term_101' in p.read_text()]
        self.assertEqual(len(snapshots), 1)
        self.assertIn('run_102', snapshots[0])
        self.assertNotIn('private-pane-preview', snapshots[0])
        self.assert_watch_held()
        for source in ('manual_start', 'manual_restart'):
            with ready._admission_attempt(self.env, source):
                pass
        self.assertNotEqual(self.invoke('--release-window', 'window-b')[0], 0)
        self.assert_watch_held()
        self.assertEqual(self.invoke('--release-window', 'window-a')[0], 0)
        for source in ('watch_start', 'watch_restart'):
            with ready._admission_attempt(self.env, source):
                pass

    def test_partial_notification_keeps_watch_held(self):
        self.fail_target = 'run:run_102'
        code, output = self.invoke('--freeze-window', 'window-a')
        self.assertNotEqual(code, 0)
        self.assertIn('run_102', output)
        self.assert_watch_held()

    def test_freeze_and_release_require_lead_and_exclusive_lock(self):
        with ready._start_ready_lock(self.env):
            self.assertNotEqual(self.invoke('--freeze-window', 'window-a')[0], 0)
        self.assertFalse(self.mail)
        self.assertEqual(self.invoke('--freeze-window', 'window-a')[0], 0)
        self.env.verify_lead = lambda project: None
        self.assertNotEqual(self.invoke('--release-window', 'window-a')[0], 0)
        self.assert_watch_held()

    def test_public_cli_saves_inventory_before_effects_and_blocks_real_watch_paths(self):
        import ce_resume_stopped as stopped

        original = self.command
        def inspect(args, *, timeout):
            if args[:3] == ['orca', 'orchestration', 'send']:
                before = json.loads((self.state.with_name('.start-ready-windows') / 'window-night-before.json').read_text())
                self.assertIn(['run_101', 'ctx_active'], before['live_workers'])
                self.assertTrue((self.state / 'window-freeze.json').is_file())
            return original(args, timeout=timeout)

        self.env.run_cmd = inspect
        with patch.object(ready, 'StartReadyEnv', return_value=self.env), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.run(['tasks', 'start-ready', '--freeze-window', 'night']), 0)
        _, result = ready.prepare_watch_start('run_lead', env=self.env, include_queue_state=True)
        self.assertEqual(result['code'], 'window_frozen')
        self.assertEqual(result['queue_state'], 'held')
        _, result = stopped.prepare_watch_restart(
            'run_lead', sr_env=self.env, env=stopped.ResumeStoppedEnv(owner_uid=os.getuid(), euid=os.getuid()))
        self.assertEqual(result['code'], 'window_frozen')
        self.assertEqual(self.invoke('--release-window', 'night')[0], 0)
        self.assertNotEqual(self.invoke('--freeze-window', 'night')[0], 0)
        self.assertEqual(len(self.mail), 2)

    def test_unbound_or_ambiguous_coordinators_refuse_before_sending(self):
        for run in (None, 'run_lead'):
            self.rows[1]['run'] = run
            self.assertNotEqual(self.invoke('--freeze-window', 'window-a')[0], 0)
        self.assertFalse(self.mail)

    def test_several_objectives_on_one_run_freeze_with_one_mail(self):
        # #1297: one coordinator held 2 to 7 objectives on its Run, and the freeze refused all of them.
        self.rows[1]['run'] = 'run_101'
        code, output = self.invoke('--freeze-window', 'window-a')
        self.assertEqual(code, 0, output)
        self.assertEqual(self.mail, ['run:run_101'])
        self.assert_watch_held()

    def test_unsafe_freeze_cannot_be_released_or_bypassed(self):
        self.state.mkdir(mode=0o700)
        (self.state / 'window-freeze.json').symlink_to('missing')
        self.assertNotEqual(self.invoke('--release-window', 'window-a')[0], 0)
        self.assertNotEqual(self.invoke('--freeze-window', 'window-a')[0], 0)
        _, refusal = ready.prepare_watch_start('run_lead', env=self.env)
        self.assertEqual(refusal['code'], 'window_unreadable')
        self.assertFalse(self.mail)

    def test_folder_seats_excluded_and_unrelated_holds_preserved(self):
        self.rows.append(_pod_row('lab', repository='folder-aaaaaaaa-0000-4000-8000-000000000001',
                                   branch=None, run='run_lab'))
        self.state.mkdir(mode=0o700)
        hold = self.state / 'independent-hold.json'
        hold.write_text('held')
        self.assertEqual(self.invoke('--freeze-window', 'window-a')[0], 0)
        self.assertNotIn('run:run_lab', self.mail)
        self.assertEqual(self.invoke('--release-window', 'window-a')[0], 0)
        self.assertEqual(hold.read_text(), 'held')

    def test_documented_equals_syntax_and_no_implicit_release(self):
        with patch.object(ready, 'StartReadyEnv', return_value=self.env), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.run(['tasks', 'start-ready', '--freeze-window=night']), 0)
            self.assertNotEqual(cli.run(['tasks', 'start-ready', '--freeze-window=next']), 0)
            self.assert_watch_held()
            self.assertEqual(cli.run(['tasks', 'start-ready', '--release-window=night']), 0)

    def test_unconfirmed_receipt_stays_frozen_and_attempts_remaining_runs(self):
        original = self.command

        def lost(args, *, timeout):
            reply = original(args, timeout=timeout)
            if args[:3] == ['orca', 'orchestration', 'send'] and 'run:run_101' in args:
                return 0, '{"ok": true, "result": {}}', ''
            return reply

        self.env.run_cmd = lost
        code, output = self.invoke('--freeze-window', 'night')
        self.assertNotEqual(code, 0)
        self.assertIn('run_101', output)
        self.assertCountEqual(self.mail, ['run:run_101', 'run:run_102'])
        self.assert_watch_held()

    def test_released_snapshots_do_not_fill_either_watch_inventory(self):
        import ce_resume_stopped as stopped

        original = self.command

        def empty(args, *, timeout):
            if args == ['pod', 'status', '--all', '--json']:
                return 0, json.dumps({'schema': pod.SCHEMA, 'objectives': []}), ''
            if args == ['pod', 'config', '--json']:
                return 0, json.dumps({'role_holds': []}), ''
            return original(args, timeout=timeout)

        self.env.run_cmd = empty
        restart = stopped.ResumeStoppedEnv(owner_uid=os.getuid(), euid=os.getuid(), run_cmd=empty,
                                           admission_env=self.env, pod_objectives_dir=self.state.parent / 'objectives')
        # Exercise both real admission paths with a small test budget and the real window writer.
        with patch.object(ready, 'MAX_STATE_FILES', 8):
            for i in range(9):
                self.assertEqual(self.invoke('--freeze-window', f'night-{i}')[0], 0)
                self.assertEqual(self.invoke('--release-window', f'night-{i}')[0], 0)
            self.assertEqual(ready.prepare_watch_start('run_lead', env=self.env)[0], 0)
            self.assertEqual(stopped.prepare_watch_restart('run_lead', sr_env=self.env, env=restart)[0], 0)
        snapshots = self.state.with_name('.start-ready-windows')
        self.assertEqual(len(list(snapshots.glob('window-*-before.json'))), 9)
        self.assertEqual(snapshots.stat().st_mode & 0o777, 0o700)
        self.assertFalse(list(self.state.glob('window-*-before.json')))

    def test_snapshot_directory_symlink_refuses_before_freeze(self):
        target = self.state.parent / 'elsewhere'
        target.mkdir(mode=0o700)
        self.state.with_name('.start-ready-windows').symlink_to(target)
        self.assertNotEqual(self.invoke('--freeze-window', 'night')[0], 0)
        self.assertFalse(list(target.iterdir()))
        self.assertFalse((self.state / 'window-freeze.json').exists())
        self.assertFalse(self.mail)

    def test_existing_snapshot_name_is_still_reserved(self):
        self.state.mkdir(mode=0o700)
        legacy = self.state / 'window-night-before.json'
        legacy.write_text('previous snapshot')
        self.assertNotEqual(self.invoke('--freeze-window', 'night')[0], 0)
        self.assertEqual(legacy.read_text(), 'previous snapshot')
        self.assertFalse(self.mail)

    def test_reject_mixed_modes_before_effects(self):
        for args in (('--issue', '101'), ('--dry-run',), ('--release-window', 'window-a')):
            self.assertEqual(self.invoke('--freeze-window', 'window-a', *args)[0], 2)
        self.assertFalse(self.mail)


class WindowBlockers(unittest.TestCase):
    def setUp(self):
        self.fixture = WindowFreeze()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.env = self.fixture.env
        self.directory = self.fixture.state.with_name('.start-ready-windows')
        self.assertEqual(self.fixture.invoke('--freeze-window', 'night')[0], 0)
        self.before = self.directory / 'window-night-before.json'
        self.original = self.before.read_bytes()
        self.terms = []
        self.workers = []
        self.partial = False
        self.worker_runtime = 'runtime-a'
        self.calls = []
        self.env.run_cmd = self.command

    def command(self, args, *, timeout):
        self.calls.append(args[:3])
        self.assertIn('--environment', args)
        self.assertEqual(args[args.index('--environment') + 1], 'local')
        if args[:3] == ['orca', 'terminal', 'list']:
            return 0, json.dumps(support.orca_full({
                'terminals': self.terms, 'truncated': self.partial, 'totalCount': len(self.terms),
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}, runtime='runtime-a')), ''
        if args[:3] == ['orca', 'orchestration', 'worker-list']:
            state = args[args.index('--terminal-state') + 1]
            workers = [w for w in self.workers if w['terminalState'] == state]
            return 0, json.dumps(support.orca_full({
                'workers': workers, 'page': support.orca_worker_page(workers),
                'scope': {'source': 'all'}}, runtime=self.worker_runtime)), ''
        self.fail(f'Unexpected command: {args[:3]}')

    def cleanup(self, name='night'):
        stream = io.StringIO()
        with patch.object(ready, 'StartReadyEnv', return_value=self.env), \
                contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            code = cli.run(['tasks', 'start-ready', '--cleanup-window', name])
        return code, stream.getvalue()

    def records(self):
        return [json.loads(p.read_text()) for p in self.directory.glob('window-night-cleanup-*.json')]

    def test_record_disconnected_or_orphaned_rows_and_missing_dispatches_without_effects(self):
        pane = dict(handle='term_lazy', connected=False, orphaned=False, executionHostId='local',
                    worktreeId='tree', worktreePath='/fixture/lead', tabId='tab', leafId='leaf',
                    incarnationId='', ptyId='', verdict='disconnected', preview='private preview')
        self.terms = [pane, dict(pane, handle='term_other', leafId='other'),
                      dict(pane, handle='term_orphan', connected=True, orphaned=True)]
        self.workers = [dict(runId='run_101', dispatchId='ctx_gone', agentTerminalHandle='term_gone',
                             terminalState='active'), dict(runId='run_102', dispatchId='ctx_kept',
                             agentTerminalHandle='term_lazy', terminalState='retained')]
        code, output = self.cleanup()
        self.assertEqual(code, 1, output)
        self.assertIn('ctx_gone', output)
        record, = self.records()
        self.assertEqual(record['runtime'], 'runtime-a')
        self.assertEqual(record['held_dispatches'], self.workers[:1])
        self.assertCountEqual([row['handle'] for row in record['held_panes']], ['term_lazy', 'term_other', 'term_orphan'])
        self.assertNotIn('private preview', json.dumps(record))
        self.assertEqual(self.before.read_bytes(), self.original)
        self.fixture.assert_watch_held()

    def test_worker_total_must_stay_stable_within_each_state(self):
        def paged(args, *, timeout):
            if 'reclaimable' not in args:
                return self.command(args, timeout=timeout)
            first = '--cursor' not in args
            workers = [dict(runId='run_101', dispatchId=f'ctx_{i}', agentTerminalHandle='term_live',
                            terminalState='reclaimable') for i in (range(50) if first else [50])]
            page = dict(limit=50, total=52 if first else 51, hasMore=first, nextCursor='next' if first else None)
            return 0, json.dumps(support.orca_full(dict(workers=workers, page=page, scope={'source': 'all'}),
                                                   runtime=self.worker_runtime)), ''

        self.env.run_cmd = paged
        self.terms = [dict(handle='term_live', connected=True, orphaned=False, executionHostId='local')]
        self.assertEqual(self.cleanup()[0], 1)
        self.assertFalse(self.records())

    def test_only_proved_remote_workers_are_excluded_from_local_comparison(self):
        host = dict(kind='remote', id='paired')
        self.workers = [dict(runId='run_101', dispatchId='ctx_other', agentTerminalHandle='term_other',
                             terminalState='active', projection=dict(host=host, liveness={'verdict': 'live'}))]
        self.assertEqual(self.cleanup()[0], 0)
        record, = self.records()
        self.assertEqual(record['held_dispatches'], [])
        host['id'] = 'unknown'
        self.assertEqual(self.cleanup()[0], 1)

    def test_empty_report_preserves_earlier_record_and_freeze(self):
        for count in (1, 2):
            code, output = self.cleanup()
            self.assertEqual(code, 0, output)
            self.assertEqual(len(self.records()), count)
        self.fixture.assert_watch_held()

    def test_one_projected_pane_is_always_held_even_inside_split_groups(self):
        self.terms = [dict(handle='term_one', connected=False, orphaned=False, executionHostId='local',
                           worktreeId='tree', worktreePath='/fixture/work', tabId='tab', leafId='leaf',
                           incarnationId=None, ptyId=None, writable=False, verdict='exited')]
        group = {'type': 'group', 'tabs': [{'tabId': 'tab', 'panes': {'type': 'terminal', 'handle': 'term_one'}}]}
        for root in (group, {'type': 'split', 'first': group, 'second': {'type': 'group', 'tabs': []}}):
            def projected(args, *, timeout):
                rc, out, err = self.command(args, timeout=timeout)
                reply = json.loads(out)
                if 'terminals' in reply['result']:
                    reply['result']['visualLayouts'] = [{'worktreeId': 'tree', 'root': root}]
                return rc, json.dumps(reply), err

            self.env.run_cmd = projected
            self.assertEqual(self.cleanup()[0], 1)
        self.assertEqual(len(self.records()), 2)
        for record in self.records():
            self.assertEqual([p['handle'] for p in record['held_panes']], ['term_one'])
            self.assertNotIn('closed', record)

    def test_change_of_lead_during_inventory_prevents_publication(self):
        with patch.object(self.env, 'verify_lead', side_effect=['run_lead', 'run_other']):
            self.assertEqual(self.cleanup()[0], 1)
        self.assertFalse(self.records())
        self.fixture.assert_watch_held()

    def test_partial_mixed_or_duplicate_observations_cannot_prove_absence(self):
        self.partial = True
        self.assertNotEqual(self.cleanup()[0], 0)
        self.partial = False
        self.worker_runtime = 'runtime-b'
        self.assertNotEqual(self.cleanup()[0], 0)
        self.worker_runtime = 'runtime-a'
        self.terms = [dict(handle='term_dup', connected=False, executionHostId='local')] * 2
        self.assertNotEqual(self.cleanup()[0], 0)
        self.assertFalse(self.records())

    def test_wrong_window_lead_or_released_freeze_refuses_before_inventory(self):
        self.assertNotEqual(self.cleanup('wrong')[0], 0)
        for caller in (None, 'run_other'):
            with patch.object(self.env, 'verify_lead', return_value=caller):
                self.assertNotEqual(self.cleanup()[0], 0)
        self.assertEqual(self.fixture.invoke('--release-window', 'night')[0], 0)
        self.assertNotEqual(self.cleanup()[0], 0)
        self.assertFalse(self.calls)
        self.assertFalse(self.records())


if __name__ == '__main__':
    unittest.main()
