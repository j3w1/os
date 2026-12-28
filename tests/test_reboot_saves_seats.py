"""os#142: a reboot saves which conversation each coordinator is in. Both reboot paths, on fakes; nothing is live."""
from __future__ import annotations

import support  # noqa: F401  (the suite's guard comes before any kit module)
import json
import os
import subprocess
import time
import unittest
from unittest.mock import patch

import om_admin_exec as ex
import om_admin_fam_dev as dev
import om_admin_store as st
import om_coordinator_launch as cl
import om_core as c
import om_orca_maintenance as om
import om_orca_resume as resume
import om_orca_window as window
import om_peer
import om_pod_reads as pod_reads
from test_coordinator_recovery_1166 import CLAUDE, OLD, OTHER_RUN, PANE, RUN, SESSION, fenced_argv
from test_one_run_one_seat_1304 import OsCoordinatorDesk

REAL_MANIFESTS, REAL_TIME, REAL_WRITE = resume._manifests, time.time, st.write_atomic
BEFORE, AFTER = 'boot-before', 'boot-after'


class RebootSavesSeatsTests(OsCoordinatorDesk):
    def setUp(self):
        super().setUp()
        desk, self.boot = self.desk, BEFORE
        self.store = st.Store(self.home / 'admin', self.home / 'anchor/instance')
        self.store.init()
        self.store.update_state(lambda state: state.update(setup={'at': '2026-12-25T00:00:00Z'}, mode='normal', epoch=1))
        self.request = {'capability': 'dev.reboot', 'args': {}, 'epoch': 1, 'state': 'running',
                        'source': {'kind': 'owner-card'}, 'initiator': {'kind': 'owner-card'}}
        self.op = self.store.create(dict(self.request))['id']
        self.dispatched, self.exit = [], 0
        self.never_cut, self.neighbour, self.busy, self.later = None, None, False, 0

        def orca(*words):
            tabs = [{key: pane.get(key) for key in ('handle', 'incarnationId', 'connected')} for pane in desk.panes.values()]
            return {'ok': True, '_meta': {'runtimeId': desk.runtime}, 'result': {
                'terminals': tabs, 'truncated': False, 'totalCount': len(tabs),
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}}

        # The live unit runs with KillMode=process: agents outlive an Orca stop, but never a reboot.
        service = {'ActiveState': 'active', 'InvocationID': 'a' * 32, 'MainPID': '4000', 'ControlGroup': '/orca',
                   'KillMode': 'process'}
        processes = lambda _group: {'4000': 1, **{str(row['pid']): row['start_ticks'] for row in desk.processes.values()}}
        self.emit = self.enterContext(patch.object(om, '_emit_restart_progress'))
        self.run_command = self.enterContext(patch.object(
            dev, '_run', side_effect=lambda argv, **_: subprocess.CompletedProcess(argv, self.exit, b'', b'')))
        for target, name, value in (
                (window, 'ROOT', self.store.root / 'orca-windows'), (window, '_service', lambda: dict(service)),
                (window, '_orca', orca), (window, '_processes', processes), (c, 'boot_id', lambda: self.boot),
                (time, 'time', lambda: REAL_TIME() + self.later), (resume, '_manifests', REAL_MANIFESTS),
                (ex, 'dispatch', lambda effect: self.dispatched.append(
                    (effect, len(self.files())))),
                (resume, '_directory', lambda path, **_: os.open(path, os.O_RDONLY | os.O_DIRECTORY))):
            self.enterContext(patch.object(target, name, value))
        self.enterContext(patch('om_admin_fam_pod.Native', lambda *_a, **_k: desk))
        self.transaction, self.phase, self.lock = {}, {}, self.home / 'no.lck'
        self.enterContext(patch.object(dev, '_transaction', side_effect=lambda: self.transaction))
        self.enterContext(patch.object(dev, '_json', side_effect=lambda _path: self.phase))
        self.enterContext(patch.object(dev, 'PACMAN_LOCK', self.lock))

        # An old launch record: it names no conversation, so only what is saved can bring this coordinator back.
        desk.pane(OLD, str(self.worktree), incarnationId='inc-old')
        desk.provider(OLD, fenced_argv(CLAUDE, SESSION))
        desk.run(RUN, OLD, 4, 'tab1:leaf1')
        self.live_receipt(OLD)

    def files(self):
        folder = self.store.root / 'orca-resume'
        return sorted(folder.glob('win-*.json')) if folder.is_dir() else []

    def saved(self):
        manifest, = (json.loads(path.read_text()) for path in self.files())
        return [(row['handle'], row['session']) for row in manifest['entries'] if row['kind'] == 'coordinator']

    def reboot(self):
        return dev.reboot({'op': self.op, 'args': {}, 'facts': {'boot_id': BEFORE}}, store=self.store)

    def recovery_reboot(self):
        """The reboot button of /os_recover, which checks for live work once more right before the reboot."""
        def idle(**_):
            if self.busy:
                raise ValueError('A worker is busy.')

        with patch.object(om, 'owner_reader'), patch.object(dev, '_reboot_orca_idle_check', side_effect=idle):
            return dev.reboot({'op': self.op, 'args': {}, 'facts': {'boot_id': BEFORE, 'recover_idle_guard': True}}, store=self.store)

    def one_tap(self):
        """The one-tap window with its real last checks; only what they read is made up."""
        attempt = {}

        def apply(*_args, **options):
            attempt.update(attempt=options['attempt'])
            return 0, 'ok'

        step = {'op': self.op, 'args': {}, 'facts': {
            'scope': 'system', 'installed': {'version': '0.6.1', 'commit': 'a' * 40}, 'selected': {'packages': {}},
            'only': None, 'reboot': True, 'boot_id': BEFORE}}
        with (patch.object(dev, 'installed_identity', return_value=step['facts']['installed']),
              patch.object(dev, '_protected', return_value={'path': str(self.home)}),
              patch('om_maintenance_inputs.verify'), patch.object(dev, '_apply_from', side_effect=apply),
              patch.object(dev, '_json', side_effect=lambda _path: dict(
                  attempt, operation=self.op, phase='accepted', scope='system')),
              patch.object(c, 'reboot_pending', return_value=True),
              patch.object(dev, '_reboot_store', return_value=self.store),
              patch.object(om, 'owner_reader'), patch.object(om, '_acquire_maint_pod_hold'),
              patch.object(om, '_live_window_seats', return_value=[]), patch.object(om, 'release_holds', return_value=[]),
              patch.object(om, 'wait_for_seats_to_save', return_value={
                  'ok': True, 'saved_runs': [], 'unanswered': [], 'seconds': 0}),
              patch.object(om, '_check_never_cut', side_effect=lambda **_: self.never_cut),
              patch.object(om, 'drain_census', return_value={'down': False, 'runtime': 'rt', 'rows': []}),
              patch('om_neighbour_restart.restart_blocker', side_effect=lambda: self.neighbour)):
            return dev.system_maintain(step)

    def during_save(self, change):
        real = self.desk.pod_objectives
        self.enterContext(patch.object(self.desk, 'pod_objectives', side_effect=lambda: (change(), real())[1]))

    def assertRefusedWithNothingLeft(self, path, error=ex.StepError):
        with self.assertRaises(error):
            path()
        self.run_command.assert_not_called()
        self.assertEqual(self.files(), [])

    def assertSavedThenRebootedAndBack(self):
        self.assertEqual(self.saved(), [(OLD, SESSION)])
        self.assertEqual(self.dispatched, [(dev.REBOOT_EFFECT, 1)])     # Saved before the reboot was recorded.
        self.run_command.assert_called_once_with(['systemctl', 'reboot'], timeout=60)
        desk = self.desk
        desk.end(OLD, 'gone')
        self.boot, desk.runtime, desk.calls = AFTER, 'rt-after-boot', []
        desk.pane(PANE, str(self.worktree), tabId='tab2', leafId='leaf2')
        desk.provider(PANE, ['/usr/bin/claude', '--resume', SESSION], scope=False)
        _, item = self.recover()
        self.assertBack(item, 'fenced_in_place')

    def test_a_confirmed_reboot_saves_the_coordinator_and_it_comes_back(self):
        self.reboot()
        self.assertEqual(self.emit.call_args.kwargs['steps'], ['✅ Everything saved'])
        self.assertSavedThenRebootedAndBack()

    def test_the_one_tap_reboot_saves_the_coordinator_and_it_comes_back(self):
        self.assertIs(self.one_tap()['data']['rebooted'], True)
        self.emit.assert_called_once()      # Its message is edited before the last checks, never after them.
        self.assertEqual(self.emit.call_args.kwargs['steps'], ['✅ Packages updated', '✅ Everything saved'])
        self.assertSavedThenRebootedAndBack()

    def assertRebootedNaming(self, name):
        self.reboot()
        self.assertEqual([effect for effect, _ in self.dispatched], [dev.REBOOT_EFFECT])
        self.run_command.assert_called_once_with(['systemctl', 'reboot'], timeout=60)
        self.assertEqual(self.emit.call_args.kwargs['steps'],
                         ['⚠️ Not saved, may need a hand after the reboot: ' + name])

    def test_a_failed_save_never_stops_the_reboot_and_names_the_seat(self):
        with patch.object(resume, 'capture', side_effect=OSError('disk full')):
            self.assertRebootedNaming('os/issue-1166')

    def test_a_save_that_runs_out_of_time_never_stops_the_reboot_and_names_the_seat(self):
        with patch.object(self.desk, 'orca', side_effect=om_peer.Refusal('admission_deadline', 'Ended.')):
            self.assertRebootedNaming('os/issue-1166')
        self.assertEqual(self.files(), [])

    def test_jobs_that_cannot_be_read_never_stop_the_reboot(self):
        with patch.object(self.desk, 'pod_objectives', side_effect=pod_reads.Problem('pod_unavailable', 'No answer.')):
            self.assertRebootedNaming('every coordinator')

    def test_a_failed_save_is_named_in_the_one_tap_message_too(self):
        with patch.object(resume, 'capture', side_effect=OSError('disk full')):
            self.one_tap()
        self.assertEqual(self.emit.call_args.kwargs['steps'], [
            '✅ Packages updated', '⚠️ Not saved, may need a hand after the reboot: os/issue-1166'])

    def test_a_job_whose_coordinator_had_no_live_tab_is_not_named(self):
        self.desk.end(OLD, 'gone')
        self.reboot()
        self.assertEqual((self.files(), self.emit.call_args.kwargs['steps']), ([], ['✅ Everything saved']))

    def test_a_change_while_saving_or_editing_the_message_still_refuses_the_one_tap_reboot(self):
        changes = {
            'the approval expires': lambda: setattr(self, 'later', om.ONE_TAP_MAX_S + 1),
            'administration stops': lambda: self.store.update_state(lambda state: state.update(mode='stopped')),
            'an install starts': lambda: setattr(self, 'never_cut', 'pacman transaction lock held'),
            'the neighbour starts to work': lambda: setattr(self, 'neighbour', 'sending an order')}
        for name in changes:
            for moment in ('save', 'edit'):
                with self.subTest(name, moment=moment):
                    self.setUp()
                    change = changes[name]
                    if moment == 'save':
                        self.during_save(change)
                    else:
                        self.emit.side_effect = lambda *_a, **_k: change()
                    self.assertRefusedWithNothingLeft(self.one_tap)
                    self.assertEqual(self.dispatched, [])

    def test_work_that_starts_while_saving_or_editing_the_message_still_refuses_a_reboot(self):
        work = lambda: self.store.create({'capability': 'dev.tests.run', 'args': {}, 'epoch': 1, 'state': 'running',
                                          'source': {'kind': 'agent'}, 'initiator': {'kind': 'agent'}})
        changes = {
            'pacman takes its lock': lambda: self.lock.write_text(''),
            'a release starts': lambda: setattr(self, 'transaction', {'status': 'running', 'phase': 'install'}),
            'maintenance starts': lambda: setattr(self, 'phase', {'phase': 'packages'}),
            'an operation starts': work,
            'an agent starts': lambda: setattr(self, 'busy', True)}
        for name in changes:
            for path in ('reboot', 'recovery_reboot'):
                for moment in ('save', 'edit'):
                    if (name, path) == ('an agent starts', 'reboot'):
                        continue        # A plain reboot never asked whether Orca is idle.
                    with self.subTest(name, path=path, moment=moment):
                        self.setUp()
                        change = changes[name]
                        if moment == 'save':
                            self.during_save(change)
                        else:
                            self.emit.side_effect = lambda *_a, **_k: change()
                        self.assertRefusedWithNothingLeft(getattr(self, path))
                        self.assertEqual(self.dispatched, [])

    def test_a_plain_reboot_with_an_accepted_consequence_still_ends_running_work(self):
        self.store.create({'capability': 'dev.tests.run', 'args': {}, 'epoch': 1, 'state': 'running',
                           'source': {'kind': 'agent'}, 'initiator': {'kind': 'agent'}})
        dev.reboot({'op': self.op, 'args': {'consequence': 'The tests end.'}, 'facts': {}}, store=self.store)
        self.run_command.assert_called_once_with(['systemctl', 'reboot'], timeout=60)

    def test_the_recovery_reboot_saves_too(self):
        self.recovery_reboot()
        self.assertSavedThenRebootedAndBack()

    def test_a_save_that_hangs_ends_at_its_limit_and_the_reboot_goes_on(self):
        hang = lambda *_a, **_k: time.sleep(60)
        for name, target, attribute in (('reading', self.desk, 'orca'), ('sealing', window, '_orca')):
            with self.subTest(name), patch.object(dev, 'REBOOT_SAVE_S', 2), patch.object(target, attribute, side_effect=hang):
                self.dispatched.clear()
                self.run_command.reset_mock()
                began = time.monotonic()
                self.assertRebootedNaming('os/issue-1166')
                self.assertLess(time.monotonic() - began, 20)
                self.assertEqual(self.files(), [])

    def test_a_record_that_no_boot_can_be_told_from_is_not_written_or_not_read(self):
        with patch.object(window, '_boot_id', return_value=None):
            self.assertRebootedNaming('os/issue-1166')
        self.assertEqual(self.files(), [])
        self.reboot()
        self.boot = AFTER
        with patch.object(st, 'boot_id', side_effect=OSError('unreadable')):
            self.assertEqual(resume._manifests(self.store.root / 'orca-resume'), [])
        self.assertEqual(len(resume._manifests(self.store.root / 'orca-resume')), 1)

    def record(self, **bound):
        cl.coordinator_status_path(self.worktree, OLD).unlink()
        self.live_receipt(OLD, **bound)

    def test_a_launch_record_of_another_job_is_named_at_a_reboot_only(self):
        self.record(objective='earlier-job', run=RUN)
        self.assertRebootedNaming('os/issue-1166')
        self.assertEqual(self.files(), [])
        self.assertEqual(list(resume.capture_coordinators(self.desk)), [OLD])      # An Orca restart saves as before.

    def test_a_second_live_tab_started_for_the_job_is_named(self):
        self.desk.pane('term_twin-1', str(self.worktree), tabId='tab2', leafId='leaf2')
        for connected in (True, None):      # None: Orca does not say whether the tab lives.
            for job in ('issue-1166', 'earlier-job', None):
                with self.subTest(job, connected=connected):
                    self.desk.panes['term_twin-1'].update(connected=connected)
                    self.live_receipt('term_twin-1', **({'objective': job} if job else {}))     # It never got the Run.
                    self.run_command.reset_mock()
                    self.dispatched.clear()
                    self.assertRebootedNaming('os/issue-1166')
                    self.assertEqual(self.files(), [])

    def test_a_second_tab_that_is_gone_or_names_another_run_changes_nothing(self):
        self.desk.pane('term_twin-1', str(self.worktree), tabId='tab2', leafId='leaf2')
        for connected, bound in ((False, {'objective': 'earlier-job'}), (True, {'run': OTHER_RUN})):
            with self.subTest(connected=connected):
                self.desk.panes['term_twin-1'].update(connected=connected)
                self.live_receipt('term_twin-1', **bound)
                self.reboot()
                self.assertEqual(self.saved(), [(OLD, SESSION)])

    def test_a_live_tab_that_does_not_match_is_named(self):
        self.desk.panes[OLD].update(worktreePath='/elsewhere')
        self.assertRebootedNaming('os/issue-1166')

    def test_an_antigravity_coordinator_has_nothing_to_save_but_is_named_when_its_record_is_not_its_own(self):
        route = {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'}
        self.desk.panes[OLD].update(agentIdentity='antigravity')
        cl.coordinator_status_path(self.worktree, OLD).unlink()
        self.live_receipt(OLD, route, objective='issue-1166', run=RUN)
        self.reboot()
        self.assertEqual(self.emit.call_args.kwargs['steps'], ['✅ Everything saved'])
        self.assertEqual(self.files(), [])
        self.desk.panes[OLD].update(incarnationId='inc-other')
        self.run_command.reset_mock()
        self.dispatched.clear()
        self.assertRebootedNaming('os/issue-1166')

    def test_a_live_agent_beside_a_missing_holder_is_named(self):
        self.desk.end(OLD, 'gone')
        self.desk.pane(PANE, str(self.worktree), tabId='tab2', leafId='leaf2')
        self.desk.provider(PANE, fenced_argv(CLAUDE, SESSION))
        self.assertRebootedNaming('os/issue-1166')

    def test_a_long_list_of_names_fits_the_message(self):
        def none(_native, *, diagnostics, reboot):
            diagnostics['coordinators'] = {'status': 'empty', 'skipped': {
                f'{c.GITHUB_USER}/os:job-{n}': 'not_read' for n in range(45)}}
            return {}

        with patch.object(resume, 'capture_coordinators', side_effect=none):
            self.reboot()
        step, = self.emit.call_args.kwargs['steps']
        self.assertTrue(step.endswith('os/job-39 and 5 more'), step)

    def test_a_reboot_record_is_no_open_restart(self):
        self.reboot()
        with (patch('om_orca.latest_ready', return_value={'runtimeId': 'rt-after-boot'}) as ready,
              patch.object(window, 'settle_start', return_value=True) as settle):
            self.assertIs(window.ready_owed(), False)
            ready.assert_not_called()
            self.boot = AFTER       # Now what was saved is owed, and readiness settles it.
            self.assertIs(window.ready_owed(), True)
            settle.assert_called_once_with('rt-after-boot')

    def test_a_failure_after_the_dispatch_record_takes_the_saved_record_back(self):
        def state_fails(_effect):
            self.enterContext(patch.object(self.store, 'update_state', side_effect=OSError('disk full')))

        with patch.object(ex, 'dispatch', state_fails):
            self.assertRefusedWithNothingLeft(self.one_tap, OSError)

    def test_a_reboot_command_that_cannot_start_takes_the_record_back_and_a_timeout_does_not(self):
        self.run_command.side_effect = OSError('no systemctl')
        with self.assertRaises(OSError):
            self.reboot()
        self.assertEqual(self.files(), [])
        self.run_command.side_effect = ex.StepError('timeout', 'systemctl reboot did not finish.')
        with self.assertRaises(ex.StepError):
            self.reboot()
        self.assertEqual(len(self.files()), 1)      # The machine may be going down.

    def test_a_failing_cleanup_after_the_command_keeps_or_removes_the_record_by_the_commands_own_outcome(self):
        def command(outcome):
            self.enterContext(patch.object(self.store, 'update_state', side_effect=OSError('disk full')))
            if isinstance(outcome, Exception):
                raise outcome
            return subprocess.CompletedProcess([], outcome, b'', b'')

        for name, outcome, left in (('timeout', ex.StepError('timeout', 'No answer.'), 1), ('refused', 1, 0)):
            with self.subTest(name):
                self.setUp()
                self.run_command.side_effect = lambda *_a, **_k: command(outcome)
                with self.assertRaises(OSError):
                    self.one_tap()
                self.assertEqual(len(self.files()), left)

    def test_a_later_attempt_replaces_what_an_earlier_one_left(self):
        works, self.run_command.side_effect = self.run_command.side_effect, ex.StepError('timeout', 'No answer.')
        with self.assertRaises(ex.StepError):
            self.reboot()
        first, = self.files()
        self.run_command.side_effect = works
        self.op = self.store.create({**self.request, 'args': {'consequence': 'Again.'}})['id']
        self.reboot()
        second, = self.files()
        self.assertNotEqual(first, second)
        self.op = self.store.create({**self.request, 'args': {'consequence': 'And again.'}})['id']
        self.desk.end(OLD, 'gone')      # Closed before the next attempt: no older record may bring it back.
        old = second.read_bytes()
        for attempt in (self.reboot, self.one_tap):
            with self.subTest(attempt.__name__), patch.object(st, 'boot_id', side_effect=OSError('unreadable')):
                second.write_bytes(old)
                second.chmod(0o600)
                attempt()
                self.assertEqual(self.files(), [])

    def test_a_record_whose_writer_failed_after_publishing_goes_too(self):
        def published(path, data, **options):
            REAL_WRITE(path, data, **options)
            if path.name.startswith('win-'):
                raise OSError('directory sync failed')

        self.exit = 1
        with patch.object(st, 'write_atomic', side_effect=published), self.assertRaises(ex.StepError):
            self.reboot()
        self.assertEqual(self.files(), [])

    def test_a_refused_reboot_takes_its_record_back(self):
        self.exit = 1
        for path in (self.reboot, self.one_tap):
            with self.subTest(path.__name__):
                self.dispatched.clear()
                with self.assertRaises(ex.StepError):
                    path()
                self.assertEqual((self.dispatched, self.files()), ([(dev.REBOOT_EFFECT, 1)], []))
        with patch.object(ex, 'dispatch', side_effect=OSError('read-only')), self.assertRaises(ex.StepError):
            self.reboot()
        self.assertEqual(self.files(), [])

    def test_a_reboot_that_never_happens_leaves_every_coordinator_alone(self):
        self.reboot()
        self.assertEqual((len(self.dispatched), self.saved()), (1, [(OLD, SESSION)]))
        root, before = self.store.root / 'orca-resume', self.files()[0].read_bytes()
        window.settle_start('rt-later')         # Orca restarts in the same boot.
        resume.hold_owed('activation_unverified')
        self.assertEqual((resume._manifests(root), resume.has_owed()), ([], False))
        self.assertEqual(self.files()[0].read_bytes(), before)
        _, item = self.recover()
        self.assertEqual((item['status'], item['code'], item['handle']), ('back', 'already_live', OLD))
        self.assertEqual((self.desk.sent(), self.desk.closed(), self.created()), ([], [], []))
        self.boot = AFTER                       # Only the end of that boot makes it count.
        self.assertEqual(len(resume._manifests(root)), 1)


if __name__ == '__main__':
    unittest.main()
