"""os#142: a reboot saves which conversation each coordinator is in. Both reboot paths, on fakes; nothing is live."""
from __future__ import annotations

import support  # noqa: F401  (the suite's guard comes before any kit module)
import json
import os
import subprocess
import unittest
from unittest.mock import patch

import ce_admin_exec as ex
import ce_admin_fam_dev as dev
import ce_admin_store as st
import ce_core as c
import ce_orca_maintenance as om
import ce_orca_resume as resume
import ce_orca_window as window
import ce_peer
import ce_pod_reads as pod_reads
from test_coordinator_recovery_1166 import CLAUDE, OLD, PANE, RUN, SESSION, CoordinatorDesk, fenced_argv

REAL_MANIFESTS = resume._manifests
BEFORE, AFTER = 'boot-before', 'boot-after'


class RebootSavesSeatsTests(CoordinatorDesk):
    def setUp(self):
        super().setUp()
        desk, self.boot = self.desk, BEFORE
        self.store = st.Store(self.home / 'admin', self.home / 'anchor/instance')
        self.store.init()
        self.store.update_state(lambda state: state.update(setup={'at': '2026-12-25T00:00:00Z'}, mode='normal', epoch=1))
        self.op = self.store.create({'capability': 'dev.reboot', 'args': {}, 'epoch': 1, 'state': 'running',
                                     'source': {'kind': 'owner-card'}, 'initiator': {'kind': 'owner-card'}})['id']
        self.dispatched, self.exit = [], 0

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
                (resume, '_manifests', REAL_MANIFESTS), (ex, 'dispatch', lambda effect: self.dispatched.append(
                    (effect, len(self.files())))),
                (resume, '_directory', lambda path, **_: os.open(path, os.O_RDONLY | os.O_DIRECTORY))):
            self.enterContext(patch.object(target, name, value))
        self.enterContext(patch('ce_admin_fam_pod.Native', lambda *_a, **_k: desk))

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
        return dev.reboot({'op': self.op, 'args': {}, 'facts': {}}, store=self.store)

    def one_tap(self):
        attempt = {}

        def apply(*_args, **options):
            attempt.update(attempt=options['attempt'])
            return 0, 'ok'

        step = {'op': self.op, 'args': {}, 'facts': {
            'scope': 'system', 'installed': {'version': '0.6.1', 'commit': 'a' * 40}, 'selected': {'packages': {}},
            'only': None, 'reboot': True, 'boot_id': BEFORE}}
        with (patch.object(dev, 'installed_identity', return_value=step['facts']['installed']),
              patch.object(dev, '_protected', return_value={'path': str(self.home)}),
              patch('ce_maintenance_inputs.verify'), patch.object(dev, '_apply_from', side_effect=apply),
              patch.object(dev, '_json', side_effect=lambda _path: dict(
                  attempt, operation=self.op, phase='accepted', scope='system')),
              patch.object(c, 'reboot_pending', return_value=True),
              patch.object(dev, '_reboot_store', return_value=self.store),
              patch.object(om, 'begin_one_tap_reboot_window', return_value={'ok': True})):
            return dev.system_maintain(step)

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
        self.emit.assert_not_called()       # Its message was edited before the last checks.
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
        with patch.object(self.desk, 'orca', side_effect=ce_peer.Refusal('admission_deadline', 'Ended.')):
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
