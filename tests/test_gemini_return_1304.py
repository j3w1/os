"""#1304: Antigravity coordinators come back after an Orca start, like every other seat. Mocked: no live Orca."""
import dataclasses
import json
import os
import pathlib
import subprocess
import sys
import time
import types
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'kit/lib'), str(ROOT / 'tests')]

import support  # noqa: E402,F401  (the suite's guard comes before any kit module)
import om_admin  # noqa: E402
import om_admin_store as cl_store  # noqa: E402
import om_coordinator_launch as cl  # noqa: E402
import om_hermes_broker as broker  # noqa: E402
import om_orca_resume as resume  # noqa: E402
import om_pod_reads as pod_reads  # noqa: E402
import om_quota_handoff as qh  # noqa: E402
import om_roles_thin as roles  # noqa: E402
import test_admin_pod as kernels  # noqa: E402
import test_coordinator_recovery_1166 as desks  # noqa: E402


class GeminiCoordinatorTests(desks.CoordinatorDesk):
    """The reboot of Dec 25, 22:06: every Claude seat came back, no Antigravity coordinator did. Orca's, Pod's and the
    kernel's answers are the ones of that evening."""

    ROUTE = desks.AntigravityCoordinatorRecoveryTests.ROUTE
    start_antigravity = desks.AntigravityCoordinatorRecoveryTests.start_antigravity

    def asleep(self, *, run_of=desks.RUN, waits=()):
        """Orca gave the sleeping tab a new handle; it still answers for it with the Run of the same pane."""
        desk, old = self.desk, desks._binding(desks.OLD, str(self.worktree))
        key = f"{old['tabId']}:{old['leafId']}"
        desk.run(desks.RUN, desks.OLD, 4, key)
        self.receipt(desks.OLD, self.ROUTE, objective='issue-1166', run=desks.RUN)
        desk.pane(desks.PANE, str(self.worktree), connected=False, ptyId=None, incarnationId=None, writable=False,
                  verdict='exited', agentIdentity='antigravity', tabId=old['tabId'], leafId=old['leafId'])
        if run_of != desks.RUN:
            desk.run(run_of, 'term_foreign-1', 2, key)
        desk.before['orchestration', 'run-current'] = lambda words: (
            desk.reply(run=dict(desk.runs[run_of])) if desks.PANE in words else None)
        desk.rows[0] = dataclasses.replace(desk.rows[0], waits=tuple(
            pod_reads.Wait('issue-1166', kind, value, 1) for kind, value in waits))
        return desk

    def pod(self, **changes):
        return {'path': str(qh.POD_CONFIG_DEFAULT), 'status': 'ok', 'paused_agents': ['codex', 'agy-claude'],
                'paused_meta': {}, 'soft_drained_agents': [], 'soft_drained_meta': {}, 'role_holds': [], **changes}

    def back(self, *, owner=None, quota=False, **options):
        """One pass as root. Pod is a real program that names the settings of the home folder it is given: the service has
        none in its environment, so only the owner's adapter gets j3w1's."""
        program, plain = self.home / '.local/bin/pod', self.desk.call
        program.parent.mkdir(parents=True, exist_ok=True)
        program.write_text('#!/bin/sh\nexec cat "${HOME:-$(dirname "$0")}/pod-config.json"\n')
        program.chmod(0o755)
        (self.home / 'pod-config.json').write_text(json.dumps(owner or self.pod()))
        (program.parent / 'pod-config.json').write_text(json.dumps(self.pod(path='/root/.config/pod/config.yaml')))

        def call(argv, **options):
            if argv[-2:] == ['config', '--json']:
                done = subprocess.run(argv, env={'PATH': '/usr/bin', 'HOME': str(self.home)}, capture_output=True, timeout=10)
                return done.returncode, done.stdout, done.stderr
            if argv[0] == 'git':
                return 128, b'', b"fatal: path 'CHANGELOG.md' does not exist"
            return plain(argv, **options)

        # Exercise the recovery safeguards with a simulated compatible Antigravity launcher.
        with (patch.object(cl, 'coordinator_launch_block', return_value=None),
              patch.object(self.desk, 'call', call), patch.object(self.desk, 'start', self.start_antigravity),
              patch.dict(os.environ, {'PATH': '/usr/bin'}, clear=True), patch.object(broker, 'HOME', self.home),
              patch.object(cl, '_read_coordinator_quota', return_value={'ok': quota}),
              patch.object(cl, '_read_coordinator_claude_usage', return_value=None),
              patch.object(cl, '_prove_agy_coordinator_process', return_value={'pid': 3999}),
              patch.object(cl, '_preflight_coordinator_agy'), patch.object(roles, '_rebind_live_process', return_value=None)):
            return self.recover(**options)[1]

    def assertFresh(self, item):
        self.assertEqual((item['status'], item['code'], item['associated']), ('fresh', 'fenced_fresh_session', True), item)
        self.assertEqual((self.desk.closed(), len(self.created())), ([desks.PANE], 1))
        self.assertEqual(self.desk.runs[desks.RUN]['coordinator_handle'], item['handle'])

    def recover_current(self, *, paused=(), effect_check=None):
        from test_coordinator_launch import BatchA5CoordinatorLaunchRegressionTests

        quota = BatchA5CoordinatorLaunchRegressionTests._healthy_quota(time.time())
        with (patch.object(cl, '_owner_pod_config', return_value=self.pod(paused_agents=list(paused))),
              patch.object(cl, '_read_coordinator_quota', return_value=quota)):
            return self.recover(effect_check=effect_check)[1]

    def test_revocation_after_codex_start_preserves_the_receipt_and_run(self):
        desk = self.asleep()
        start = desk.start
        launched = []

        def launch_then_stop(handle, command):
            start(handle, command)
            path = cl.coordinator_status_path(self.worktree, handle)
            launched.append((path, path.read_bytes()))

        def check_authority():
            if launched:
                raise om_admin.Refusal('administration_stopped', 'Stopped.')

        with patch.object(desk, 'start', launch_then_stop):
            item = self.recover_current(effect_check=check_authority)
        self.assertEqual(len(launched), 1)
        path, before = launched[0]
        self.assertEqual(json.loads(before)['route'], desks.CODEX)
        self.assertNotIn('provider_session', json.loads(before))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual((item['status'], item['code']), ('held', 'administration_stopped'))
        self.assertEqual(desk.runs[desks.RUN]['coordinator_handle'], desks.OLD)
        self.assertEqual(desk.uses(), [])
        self.assertEqual(desk.sent(), ['om-coordinator-launch start'])

    def test_sleeping_coordinator_uses_the_next_eligible_route_in_the_same_run(self):
        for paused, route in (((), desks.CODEX), (('codex',), roles.COORDINATOR_DEFAULT_ROUTES[2])):
            with self.subTest(route=route):
                self.setUp()
                desk = self.asleep()
                item = self.recover_current(paused=paused)
                self.assertFresh(item)
                receipt = roles.read_status_file(cl.coordinator_status_path(self.worktree, item['handle']))
                self.assertEqual((receipt['route'], receipt['objective'], receipt['run'], receipt['provider_session']),
                                 (route, 'issue-1166', desks.RUN, desks.SESSION))
                self.assertEqual(len(desk.sent()), 2)
                self.assertIn('pod resume --objective issue-1166', desk.sent()[1])
                self.assertIn('namespace hides root ownership', desk.sent()[1])
                self.assertIn(route['model'], desk.sent()[1])

    def test_no_eligible_replacement_keeps_the_sleeping_tab(self):
        self.asleep()
        item = self.recover_current(paused=('codex', 'claude'))
        self.assertUntouched(item, 'coordinator_no_eligible_route')
        for reason in ('namespace hides root ownership', 'codex/', 'claude/', 'pod_paused'):
            self.assertIn(reason, item['message'])

    def test_replacement_waits_for_the_old_provider_process_to_exit(self):
        self.asleep()
        with patch.object(roles, '_rebind_live_process', return_value={'pid': 3999, 'start_ticks': '3'}):
            self.assertUntouched(self.recover_current(), 'coordinator_session_live_elsewhere')

    def test_a_sleeping_gemini_coordinator_comes_back_once_in_one_new_tab(self):
        self.asleep()
        self.assertFresh(self.back())
        self.assertEqual(self.back()['code'], 'already_live')
        self.assertEqual(len(self.created()), 1)

    def test_a_renamed_tab_with_the_run_of_another_seat_still_stops_the_start(self):
        self.asleep(run_of=desks.OTHER_RUN)
        self.assertUntouched(self.back(), 'rebind_run_conflict')

    def test_the_owners_own_settings_still_decide_also_when_the_usage_cannot_be_read(self):
        """Without j3w1's own settings the same pass would read root's, which name another file (`pod_config_path_mismatch`)."""
        pause, drain = {'paused_agents': ['agy-gemini']}, {'soft_drained_agents': ['agy-gemini']}
        for owner, code in ((self.pod(**pause), 'coordinator_no_eligible_route'), (self.pod(**drain), 'coordinator_no_eligible_route'),
                            (self.pod(path='/root/.config/pod/config.yaml'), 'pod_config_path_mismatch')):
            for quota in (True, False):
                with self.subTest(code=code, quota=quota):
                    self.setUp()
                    self.asleep()
                    self.assertUntouched(self.back(owner=owner, quota=quota), code)

    def test_usage_that_is_too_old_stops_no_comeback(self):
        self.asleep()
        self.assertFresh(self.back(quota=True))     # A reply without fresh numbers for Antigravity.

    def test_settings_that_cannot_be_read_are_asked_for_again(self):
        self.asleep()
        with patch.object(cl, '_owner_pod_config', return_value=None):
            item = self.back()
        self.assertUntouched(item, 'pod_config_unreadable')
        self.assertTrue(item['waiting'])

    def test_whatever_its_job_waits_for_a_seat_that_ran_comes_back(self):
        for waits in ((('parked', 'ci-51793490167'),), (('owner', 'card'),), (('issue', '#9'),), (('release', '#534'),)):
            with self.subTest(waits=waits):
                self.setUp()
                self.asleep(waits=waits)
                self.assertFresh(self.back())

    def test_a_seat_closed_before_the_stop_stays_away_while_its_job_waits(self):
        desk = self.asleep(waits=(('parked', 'later'),))
        desk.panes.clear()
        self.assertUntouched(self.back(), 'wait:parked:later')

    def tries(self):
        """Passes of the service after one Orca start, which remember in the saved state what they began with."""
        self.saved = {}

        def update(change):
            self.assertEqual(self.desk.closed(), [], 'the note comes before the first close') if not self.saved else None
            change(self.saved)
        store = types.SimpleNamespace(state=lambda: json.loads(json.dumps(self.saved)), update_state=update)
        return lambda start='a' * 32, **options: self.back(**resume._begun_coordinators(store, start), **options)

    def test_a_waiting_seat_whose_tab_the_recovery_closed_is_tried_until_it_is_back(self):
        """Whatever ends a try: a failed start, a busy folder, an Orca that does not answer, or the end of the service."""
        desk, attempt = self.asleep(waits=(('parked', 'ci-51793490167'),)), self.tries()
        refuse = lambda _words: (1, b'{"ok":false,"error":{"code":"runtime_busy"}}', b'')
        desk.before['terminal', 'create'] = refuse
        self.assertEqual((attempt()['status'], desk.closed(), desk.made), ('held', [desks.PANE], 0))
        with cl._coordinator_worktree_lock(self.worktree):
            self.assertEqual(attempt()['code'], 'coordinator_lock_busy')
        desk.before['worktree', 'list'] = lambda _words: {'ok': False, 'outage': False, 'code': 'runtime_busy'}
        self.assertIsNone(attempt())        # No seat was looked at in this one.
        del desk.before['worktree', 'list']
        self.assertEqual(self.saved['coordinators_begun']['runs'], [desks.RUN])
        del desk.before['terminal', 'create']
        self.assertEqual((attempt('b' * 32)['code'], desk.made), ('wait:parked:ci-51793490167', 0))  # Another Orca start.
        self.assertEqual((attempt('')['code'], desk.made), ('wait:parked:ci-51793490167', 0))        # Orca names no start.
        again = attempt()
        self.assertEqual((again['status'], again['associated'], desk.made), ('fresh', True, 1), again)
        self.assertEqual(self.saved['coordinators_begun']['runs'], [])      # Whoever closes it now means it.

    def test_a_close_that_could_not_be_checked_afterwards_is_remembered_too(self):
        desk, attempt = self.asleep(waits=(('parked', 'later'),)), self.tries()
        close = roles.close_dead_tab

        def unchecked(*args, **options):
            close(*args, **options)
            raise roles.RoleProblem('waiting', 'tab_process_unverified', 'A process could not be read.')
        with patch.object(roles, 'close_dead_tab', unchecked):
            self.assertEqual((attempt()['code'], desk.closed()), ('tab_process_unverified', [desks.PANE]))
        self.assertEqual((attempt()['status'], desk.made), ('fresh', 1))

    def test_a_tab_that_a_person_closes_after_a_try_that_closed_nothing_stays_closed(self):
        """A last check held the waiting seat before anything was typed or closed: the recovery had not begun with it."""
        desk, attempt = self.asleep(waits=(('parked', 'later'),)), self.tries()
        with patch.object(cl, '_owner_pod_config', side_effect=roles.RoleProblem('waiting', 'pod_config_unreadable', 'No answer.')):
            self.assertEqual((attempt()['code'], desk.closed()), ('pod_config_unreadable', []))
        self.assertEqual(self.saved, {})
        desk.end(desks.PANE, 'gone')
        item = attempt()
        self.assertEqual((item['code'], self.created()), ('wait:parked:later', []), item)

    def test_a_busy_coordinator_that_a_person_closes_before_the_next_try_stays_closed(self):
        for leftover in (False, True):      # A leftover tab of it may be closed: the coordinator itself still runs.
            with self.subTest(leftover=leftover):
                self.setUp()
                self.restored()
                desk, attempt = self.desk, self.tries()
                desk.rows[0] = dataclasses.replace(desk.rows[0], waits=(
                    pod_reads.Wait('issue-1166', 'parked', 'later', 1),))
                if leftover:
                    desk.pane('term_again-1', str(self.worktree), connected=False, agentIdentity=None, incarnationId=None,
                              ptyId=None, verdict='exited', orphaned=False, writable=False, tabId='tab-a', leafId='leaf-a')
                    desk.conversations['tab-a:leaf-a'] = desks.SESSION
                with patch.object(self, 'back', lambda **options: self.recover(**options)[1]):
                    with (patch.object(roles, '_pane_turn_idle', return_value=False),
                          patch.object(roles, 'prove_tab_unused')):
                        self.assertEqual(attempt()['code'], 'seat_mid_turn')
                    self.assertEqual((desk.closed(), self.saved), (['term_again-1'] if leftover else [], {}))
                    desk.end(desks.PANE, 'gone')
                    item = attempt()
                    self.assertEqual((item['code'], self.created()), ('wait:parked:later', []), item)

    def test_nothing_is_closed_when_the_note_cannot_be_saved(self):
        self.asleep(waits=(('parked', 'later'),))

        def full(_run, **_options):
            raise cl_store.StoreError('No space left on device')
        item = self.back(note_begun=full)
        self.assertUntouched(item, 'coordinator_note_unsaved')
        self.assertTrue(item['waiting'])

    def test_a_seat_without_a_wait_needs_no_note(self):
        self.asleep()
        attempt = self.tries()
        self.assertFresh(attempt())
        self.assertEqual(self.saved, {})

    def test_watch_and_the_recovery_in_the_same_second_start_one_coordinator(self):
        watch = lambda: cl.prepare_watch_restart_pane(
            self.worktree, self.ROUTE, objective='issue-1166', run_id=desks.RUN,
            native=lambda *words, **_: self.desk.call(['orca', *words, '--json']))
        desk, refused = self.asleep(), []

        def beside(_words):
            with self.assertRaises(cl.Refused) as busy:
                watch()
            refused.append(busy.exception.code)

        desk.before['terminal', 'create'] = beside      # Watch comes while the recovery opens the tab.
        with patch.object(cl, 'reserved_role_worktree_reason', return_value=None):
            self.assertFresh(self.back())
            self.assertEqual(refused, ['coordinator_lock_busy'])
            self.setUp()
            self.asleep()
            with cl._coordinator_worktree_lock(self.worktree):      # The other way round: Watch is at work.
                item = self.back()
        self.assertUntouched(item, 'coordinator_lock_busy')
        self.assertTrue(item['waiting'])

    def test_a_held_job_stays_away_also_when_its_tab_is_there(self):
        self.asleep(waits=(('parked', 'later'),)).issues[1166]['labels'] = [{'name': 'on-hold:owner'}]
        self.assertUntouched(self.back(), 'on-hold:owner')


class GeminiStreamTests(unittest.TestCase):
    """Antigravity 1.6.4 sends its own output to a log file once it runs; only its input stays on the terminal."""

    def snapshot(self, kernel, **options):
        return kernels.fam._proc_snapshot(kernel.node_pid, proc=kernel.proc, include_pty_inode=True, **options)

    def test_output_in_a_log_file_is_allowed_for_the_input_only_proof_and_nowhere_else(self):
        with kernels.ProviderShellFixture() as kernel:
            whole, log, fds = self.snapshot(kernel), kernel.proc / 'cli.log', kernel.proc / str(kernel.node_pid) / 'fd'
            log.touch()
            for fd in ('1', '2'):
                (fds / fd).unlink()
                (fds / fd).symlink_to(log)
            with self.assertRaisesRegex(ValueError, 'controlling terminal changed'):
                self.snapshot(kernel)
            self.assertEqual(self.snapshot(kernel, input_only=True), whole)

    def test_a_process_on_another_terminal_is_still_unproved(self):
        for other in ('/dev/zero', None):
            with self.subTest(other=other), kernels.ProviderShellFixture() as kernel:
                fd = kernel.proc / str(kernel.node_pid) / 'fd/0'
                fd.unlink()
                if other is None:
                    other = kernel.proc / 'plain'
                    other.touch()
                fd.symlink_to(other)
                with self.assertRaisesRegex(ValueError, 'controlling terminal changed'):
                    self.snapshot(kernel, input_only=True)


if __name__ == '__main__':
    unittest.main()
