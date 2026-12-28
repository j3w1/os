"""#1325 Step 2a: a3.6 rollback compensation under KillMode=process and old-release retention under live survivors.
Mocked: no live Orca or systemd."""
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'kit/lib'), str(ROOT / 'tests')]

import support  # noqa: E402,F401  (the suite's guard comes before any kit module)
import om_admin_store as st  # noqa: E402
import om_core as c  # noqa: E402
import om_orca  # noqa: E402
import om_orca_maintenance as om  # noqa: E402
import om_orca_proc  # noqa: E402
import om_orca_window as ow  # noqa: E402
import om_retention as ret  # noqa: E402
from om_admin_exec import StepError  # noqa: E402
import test_confirm_cards as cards  # noqa: E402
import test_retention as ret_tests  # noqa: E402


class DrainAuthorizedHandlesUnitTests(unittest.TestCase):
    """Fail-closed checks on _drain_authorized_handles reading the sealed pre-stop intent.json."""

    def _write_intent(self, tmp, overrides=None, *, mode=0o400):
        intent = {
            'schema': ow.PART,
            'part': 'intent',
            'id': 'win-abc123',
            'operation': 'op-drain-1',
            'effect': 'update',
            'kind': 'restart',
            'invocation': 'inv-before-1',
            'agents_survive': True,
            'live_handles': ['term_director', 'term_pod-lead'],
            'final_read': {'at': '2026-12-25T20:00:00Z', 'complete': True, 'reason': None},
        }
        if overrides:
            intent.update(overrides)
        path = pathlib.Path(tmp) / 'rt1.win-abc123.intent.json'
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(st.canonical(intent))
        window = {'id': 'win-abc123', 'path': str(path), 'digest': st.digest(intent)}
        return path, window, intent

    def test_valid_kill_mode_process_intent_returns_exact_handles(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, window, _ = self._write_intent(tmp)
            allowed = om._drain_authorized_handles(window, op_id='op-drain-1', invocation='inv-before-1')
            self.assertEqual(allowed, frozenset({'term_director', 'term_pod-lead'}))

    def test_unreadable_missing_tampered_symlink_or_mixed_intent_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(om._drain_authorized_handles(None, op_id='op-drain-1', invocation='inv-before-1'))
            self.assertIsNone(om._drain_authorized_handles({}, op_id='op-drain-1', invocation='inv-before-1'))

            path, window, _ = self._write_intent(tmp)
            path.unlink()
            self.assertIsNone(om._drain_authorized_handles(window, op_id='op-drain-1', invocation='inv-before-1'))

        with tempfile.TemporaryDirectory() as tmp:
            _, window, _ = self._write_intent(tmp, mode=0o600)
            self.assertIsNone(om._drain_authorized_handles(window, op_id='op-drain-1', invocation='inv-before-1'))

        with tempfile.TemporaryDirectory() as tmp:
            path, window, _ = self._write_intent(tmp)
            link = pathlib.Path(tmp) / 'symlink.intent.json'
            link.symlink_to(path)
            self.assertIsNone(om._drain_authorized_handles(
                dict(window, path=str(link)), op_id='op-drain-1', invocation='inv-before-1'))

        with tempfile.TemporaryDirectory() as tmp:
            _, window, _ = self._write_intent(tmp)
            self.assertIsNone(om._drain_authorized_handles(
                dict(window, digest='sha256:' + '0' * 64), op_id='op-drain-1', invocation='inv-before-1'))

        with tempfile.TemporaryDirectory() as tmp:
            path, window, _ = self._write_intent(tmp)
            os.link(path, pathlib.Path(tmp) / 'extra-link')
            self.assertIsNone(om._drain_authorized_handles(window, op_id='op-drain-1', invocation='inv-before-1'))

        for name, overrides in (
            ('agents_survive false', {'agents_survive': False}),
            ('agents_survive missing', {'agents_survive': None}),
            ('wrong operation', {'operation': 'op-other'}),
            ('wrong invocation', {'invocation': 'inv-other'}),
            ('incomplete final_read', {'final_read': {'at': '2026-12-25T20:00:00Z', 'complete': False, 'reason': 'x'}}),
            ('non-list live_handles', {'live_handles': 'term_director'}),
            ('empty handle in list', {'live_handles': ['term_director', '']}),
            ('wrong part', {'part': 'stopped'}),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                _, window, _ = self._write_intent(tmp, overrides=overrides)
                self.assertIsNone(om._drain_authorized_handles(window, op_id='op-drain-1', invocation='inv-before-1'))


class DrainRollbackSurvivingAgentsTests(unittest.TestCase):
    """a3.6 end-to-end governed DRAINED-card rollback under KillMode=process vs KillMode=mixed."""

    def setUp(self):
        self.base = cards.DrainCardTests()
        self.addCleanup(self.base.doCleanups)
        with patch.dict(cards.test_admin.POLICY['owner'], login=c.GITHUB_USER):
            self.base.setUp()

    def _run_rollback_scenario(self, *, client_ref, kill_mode='process', running_km='process',
                               replacement_invocation='inv-replacement-2',
                               add_intruder=False, drop_one_survivor=False,
                               before_rollback_stop=None, call_final_stop_check=False):
        b = self.base
        b.service_state['KillMode'] = kill_mode
        op_id = b.deliver(b.tap(b.shown(
            b.propose('dev.orca.maintain', {'action': 'update', 'target': 'reviewed', 'drain': True},
                      reason='Update rollback test.', client_ref=client_ref)['card']))['id'])['confirm_operation']
        op = b.store.read(op_id)
        b.store.update(op_id, lambda o: o.update(state='running'))
        step = {'op': op_id, 'n': 1, 'capability': op['capability'], 'args': op['args'],
                'plan_digest': op['plan_digest'], 'facts': op['plan']['facts']}
        stops = []

        def fake_update_with_rollback(target, gate):
            def stop_runner(argv, **kw):
                stops.append(list(argv))
                if kill_mode == 'process':
                    b.proc_starts.pop(b.service_state['MainPID'], None)
                    b.service_state.update(ActiveState='inactive', InvocationID='', MainPID='0',
                                           ControlGroup='/system.slice/orca-serve.service')
                else:
                    b.proc_starts.clear()
                    b.service_state.update(ActiveState='inactive', InvocationID='', MainPID='0', ControlGroup='')

            gate.check()
            with ow.control(gate.window):
                ow.unit('stop', runner=stop_runner, window=gate.window)
                b.service_state.update(ActiveState='active', InvocationID=replacement_invocation, MainPID='9500',
                                       ControlGroup='/system.slice/orca-serve.service', KillMode=kill_mode)
                b.proc_starts['9500'] = 700
                b.orca.runtime = 'rt-replacement-2'
                if drop_one_survivor:
                    b.orca.terminals = [b.orca.terminals[0]]
                    b.orca.pids = {b.orca.terminals[0]['handle']: 4243}
                    b.cgroup_census.update(
                        processes={'9500': 700, '4243': 101},
                        tty_sessions=1, tty_leaders={4243}, fg_agents=1,
                    )
                elif add_intruder:
                    b.orca.terminals = [
                        *b.orca.terminals,
                        {
                            'handle': 'term_intruder', 'connected': True, 'orphaned': False,
                            'executionHostId': 'local', 'worktreePath': str(c.HOME / 'dev/intruder'),
                            'incarnationId': 'inc-intruder', 'agentIdentity': 'claude',
                            'tabId': 'tab-i', 'leafId': 'leaf-i',
                        },
                    ]
                    b.orca.pids['term_intruder'] = 4245
                    b.proc_starts['4245'] = 103
                    b.cgroup_census.update(
                        processes={'9500': 700, '4243': 101, '4244': 102, '4245': 103},
                        tty_sessions=3, tty_leaders={4243, 4244, 4245}, fg_agents=3,
                    )
                else:
                    b.cgroup_census.update(
                        processes={'9500': 700, '4243': 101, '4244': 102},
                        tty_sessions=2, tty_leaders={4243, 4244}, fg_agents=2,
                    )
                with ow.lifecycle_effect('rollback'):
                    if before_rollback_stop is not None:
                        before_rollback_stop(b.store.root / 'orca-windows')
                    ow.unit('stop', runner=stop_runner, window=gate.window)
                    if call_final_stop_check:
                        b.service_state.update(ActiveState='active', InvocationID=replacement_invocation,
                                               MainPID='9500', ControlGroup='/system.slice/orca-serve.service',
                                               KillMode=kill_mode)
                        b.proc_starts['9500'] = 700
                        gate.stop_check()
            raise StepError('fixture_rollback_done', 'Rollback completed.', definite=True)

        with (patch.object(om, 'update', side_effect=fake_update_with_rollback),
              patch.object(om, 'already', return_value=None),
              patch.object(om_orca, 'running_kill_mode', return_value=running_km),
              patch.object(om_orca_proc, 'database_open', return_value=False)):
            try:
                om.maintain_step(step, read=b.orca, store=b.store, sleep=lambda _s: None, clock=lambda: b.now)
            except Exception as err:
                return err, stops
        self.fail('Expected StepError or refusal from rollback fixture.')

    @patch('om_admin_fam_pod.Native.pod_objectives', lambda *_a, **_kw: [])
    def test_kill_mode_process_rollback_allows_drain_recorded_surviving_handles(self):
        err, stops = self._run_rollback_scenario(
            client_ref='a36-survivors-all', call_final_stop_check=True)
        self.assertIsInstance(err, StepError)
        self.assertEqual(err.code, 'fixture_rollback_done', err)
        self.assertEqual(len(stops), 2)

    @patch('om_admin_fam_pod.Native.pod_objectives', lambda *_a, **_kw: [])
    def test_kill_mode_process_rollback_allows_subset_of_drain_recorded_handles(self):
        err, stops = self._run_rollback_scenario(
            client_ref='a36-survivors-subset', drop_one_survivor=True)
        self.assertIsInstance(err, StepError)
        self.assertEqual(err.code, 'fixture_rollback_done', err)
        self.assertEqual(len(stops), 2)

    @patch('om_admin_fam_pod.Native.pod_objectives', lambda *_a, **_kw: [])
    def test_kill_mode_process_rollback_blocks_new_unknown_handle(self):
        err, stops = self._run_rollback_scenario(
            client_ref='a36-survivors-intruder', add_intruder=True)
        self.assertIsInstance(err, StepError)
        self.assertEqual(err.code, 'drain_compensation_blocked')
        self.assertEqual(len(stops), 1)

    @patch('om_admin_fam_pod.Native.pod_objectives', lambda *_a, **_kw: [])
    def test_kill_mode_process_rollback_blocks_same_invocation(self):
        err, stops = self._run_rollback_scenario(
            client_ref='a36-same-inv', replacement_invocation='inv-before-1')
        self.assertIsInstance(err, StepError)
        self.assertEqual(err.code, 'drain_compensation_blocked')
        self.assertEqual(len(stops), 1)

    @patch('om_admin_fam_pod.Native.pod_objectives', lambda *_a, **_kw: [])
    def test_kill_mode_mixed_rollback_still_blocks_live_handles(self):
        err, stops = self._run_rollback_scenario(
            client_ref='a36-mixed-blocks', kill_mode='mixed', running_km='mixed')
        self.assertIsInstance(err, StepError)
        self.assertEqual(err.code, 'drain_compensation_blocked')
        self.assertEqual(len(stops), 1)

    @patch('om_admin_fam_pod.Native.pod_objectives', lambda *_a, **_kw: [])
    def test_unreadable_pre_stop_intent_holds_rollback_directly_in_verify_drain_stop(self):
        real_helper = om._drain_authorized_handles

        def unreadable_helper(*args, **kwargs):
            with patch.object(om.os, 'open', side_effect=PermissionError('unreadable intent')):
                return real_helper(*args, **kwargs)

        with patch.object(om, '_drain_authorized_handles', side_effect=unreadable_helper):
            err, stops = self._run_rollback_scenario(client_ref='a36-unreadable-intent')
        self.assertIsInstance(err, StepError)
        self.assertEqual(err.code, 'drain_compensation_blocked')
        self.assertEqual(len(stops), 1)

    @patch('om_admin_fam_pod.Native.pod_objectives', lambda *_a, **_kw: [])
    def test_deleted_pre_stop_intent_holds_rollback(self):
        def delete_intent(win_root):
            for p in pathlib.Path(win_root).glob('*.intent.json'):
                p.unlink()

        err, stops = self._run_rollback_scenario(
            client_ref='a36-deleted-intent', before_rollback_stop=delete_intent)
        self.assertIsInstance(err, ValueError)
        self.assertEqual(len(stops), 1)


class OldReleaseRetentionWithSurvivorTests(unittest.TestCase):
    """#1325 item 7: prune_orca_after_update keeps an older release folder while a surviving process uses it."""

    def setUp(self):
        self.base = ret_tests.RetentionFixtures()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)

    def test_older_release_kept_while_survivor_holds_path_or_inode_then_removed_once_free(self):
        b = self.base
        oldest = b.release('v1.4.2')
        prior = b.release('v1.4.9')
        current = b.release(b.current)
        survivor_file = oldest / 'resources/bin/orca-ide'
        survivor_stat = survivor_file.lstat()

        b.processes.return_value = {str(survivor_file)}
        res_path = ret.prune_orca_after_update()
        self.assertEqual(b.removals, [])
        self.assertTrue(oldest.exists())
        self.assertTrue(any(row['path'] == str(oldest) and 'live process' in row['reason'] for row in res_path['kept']))

        b.processes.return_value = {(survivor_stat.st_dev, survivor_stat.st_ino)}
        res_inode = ret.prune_orca_after_update()
        self.assertEqual(b.removals, [])
        self.assertTrue(oldest.exists())
        self.assertTrue(any(row['path'] == str(oldest) and 'inode' in row['reason'] for row in res_inode['kept']))

        b.processes.return_value = set()
        res_free = ret.prune_orca_after_update()
        self.assertEqual(b.removals, [oldest])
        self.assertFalse(oldest.exists())
        self.assertTrue(prior.exists() and current.exists())
        self.assertEqual([row['path'] for row in res_free['removed']], [str(oldest)])


if __name__ == '__main__':
    unittest.main()
