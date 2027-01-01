"""#1304: an Orca start without a reboot, as on Dec 25: three leads, the Director and one Analyst stayed away.

Mocked: the real recovery code with a fake Orca. Nothing here reads a live seat."""
import json
import pathlib
import sys
import time
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'kit/lib'), str(ROOT / 'tests')]

import support  # noqa: E402,F401  (the suite's guard comes before any kit module)
import om_roles_thin as roles  # noqa: E402
import test_analysts_return_1304 as analysts  # noqa: E402
import test_seats_return_1304 as seats  # noqa: E402
from test_seat_report import ANALYST_ROOT  # noqa: E402
from test_seats_return_1304 import LATER_START, START, asleep  # noqa: E402

LAST_BOOT = '1' * 8 + roles.st.boot_id()[8:]


class RoleStartTests(seats.OneRouteTests):
    """The records of that evening: the role runs on this boot, and its history still names the boot before."""

    def ran_since_the_reboot(self, role, project, *, boot=None):
        self.bench(role, project)
        history = [{'kind': 'rebind', 'observed_at': 1798053616.8,
                    'prior': dict(role=role, project=self.record.get('project'), terminal='term_before', boot_id=past)}
                   for past in ('2' * 8 + LAST_BOOT[8:], LAST_BOOT)]
        self.records.change(role, project, lambda row: row.update(
            boot_id=boot or roles.st.boot_id(), runtime_history=history))

    def test_a_start_without_a_reboot_starts_every_role_again(self):
        """On 5.0.605 the service only read these roles again: `rebind_process_unverified`, ten times."""
        for role, project in self.SEATS:
            with self.subTest(role=role):
                self.ran_since_the_reboot(role, project)
                out = self.whole_pass()
                self.assertEqual((self.started, out['owed']), ([['term_new']], []), out)

    def test_a_start_after_a_reboot_starts_every_role_once(self):
        for role, project in self.SEATS:
            with self.subTest(role=role):
                self.ran_since_the_reboot(role, project, boot=LAST_BOOT)
                out = self.whole_pass()
                self.assertEqual((len(self.started), out['owed']), (1, []), out)

    def test_a_role_that_orca_reopened_without_our_settings_is_asked_to_exit(self):
        """The Director at 20:01: Orca itself had started it, without `--settings`. It leaves when idle, then starts."""
        for role, project in self.SEATS:
            with self.subTest(role=role):
                self.ran_since_the_reboot(role, project)
                self.own.update(connected=True, writable=True, verdict='live', incarnationId='inc-2', ptyId='pty-2',
                                agentIdentity='claude')
                argv, sent = ['claude', '--resume', self.record['provider_session']], []
                self.orca.before['terminal', 'send'] = lambda words: (
                    sent.append(words[words.index('--text') + 1]) or self.orca.reply(send={}))
                process = {'pid': 6789, 'start_ticks': '22'}
                with patch.object(roles, '_fence_pane', side_effect=lambda *_a, **_k: dict(self.own)), \
                        patch.object(roles, '_reopened_provider', return_value=(process, argv)), \
                        patch.object(roles, 'require_exit_session'), \
                        patch.object(roles, 'require_empty_composer'), \
                        patch.object(roles, '_pane_turn_idle', return_value=True), \
                        patch.object(roles, '_rebind_live_process', return_value=process):
                    out = self.whole_pass()
                self.assertEqual((sent, [row['code'] for row in out['owed']], self.orca.closed()),
                                 (['/exit'], ['unfenced_exit_pending'], []), out)
                self.assertEqual(out['status'], 'waiting')  # The next try finds the shell and starts it there.

    def test_two_starts_in_one_boot_start_every_role_once_each(self):
        for role, project in self.SEATS:
            with self.subTest(role=role):
                self.ran_since_the_reboot(role, project)
                for number, start in enumerate((START, LATER_START), 1):
                    self.orca.panes.clear()
                    asleep(self.orca.pane(f'term_new{number}', self.record['worktree'], tabId='tab-seat',
                                          leafId='leaf-seat'))
                    with patch.object(seats, 'START', start):
                        self.whole_pass()
                        self.whole_pass()   # The sweep asks again for the same start: the result stands.
                    self.assertEqual(len(self.started), number)


    def test_a_role_held_in_the_first_try_is_started_by_the_next(self):
        """The saved result of this start must not turn its older history into an adoption either (review of Dec 25)."""
        for role, project in self.SEATS:
            for boot in (None, LAST_BOOT):
                with self.subTest(role=role, boot=boot):
                    self.ran_since_the_reboot(role, project, boot=boot)
                    with patch.object(roles, '_launch_role', side_effect=roles.RoleProblem('held', 'launch_refused', 'No.')):
                        first = self.whole_pass()
                    self.assertEqual([row['code'] for row in first['owed']], ['launch_refused'])
                    out = self.whole_pass(retry=True)
                    self.assertEqual((len(self.started), out['owed']), (1, []), out)

    def reopened(self, role, project, *, code='rebind_launch_unverified', retry=True, service=False, **patches):
        """A run while Orca runs, with the saved result of the evening: the role was only read. Its agent still runs."""
        self.ran_since_the_reboot(role, project)
        self.records.change(role, project, lambda row: row.update(provider_process={'pid': 5399, 'start_ticks': '2519'}))
        self.own.update(connected=True, writable=True, verdict='live', incarnationId='inc-2', ptyId='pty-2',
                        agentIdentity='claude')
        self.store.update_state(lambda state: state.update(boot_resume=dict(
            boot_id=roles.st.boot_id(), start=START, completed=False, pending_full_recovery=True, resumed=[], skipped=[],
            trigger='empty', ran_at=time.time(), waiting_seats=[], owed=[dict(
                role=role, project=project or 'os', code=code, associated=False, fenced=False, capture=None,
                terminal=self.record['terminal'], old_handle='term_before', run=self.record['run'], message='', command='')])))
        self.sent = []
        self.orca.before['terminal', 'send'] = lambda words: (
            self.sent.append(words[words.index('--text') + 1]) or self.orca.reply(send={}))
        process, gap = {'pid': 6789, 'start_ticks': '22'}, {'fenced': False, 'associated': False, 'unproved': {
            'code': code, 'message': ''}}
        fakes = dict(dict(_fence_pane=lambda *_a, **_k: dict(self.own), require_exit_session=lambda *_a, **_k: None,
                          _reopened_provider=lambda *_a, **_k: (process, ['claude', '--resume', self.record['provider_session']]),
                          require_empty_composer=lambda *_a, **_k: None, _pane_turn_idle=lambda *_a: True,
                          _rebind_live_process=lambda *_a, **_k: process, standing_role_readback=lambda *_a, **_k: gap), **patches)
        with patch.multiple(roles, **fakes):
            return self.whole_pass(retry=retry, **{'boundary': 'orca.ready-resume'} if service else {})

    def test_a_run_by_hand_ends_a_role_that_runs_without_our_settings(self):
        """The Director after 20:01. No new Orca start is needed, and the service ends it by itself too, once per start."""
        for role, project in self.SEATS:
            for retry, service, sent, code in (
                    (True, False, ['/exit'], 'unfenced_exit_pending'), (False, True, ['/exit'], 'unfenced_exit_pending'),
                    (True, True, ['/exit'], 'unfenced_exit_pending')):  # Every later try of the service, and the sweep.
                with self.subTest(role=role, retry=retry, service=service):
                    out = self.reopened(role, project, retry=retry, service=service)
                    self.assertEqual((self.sent, [row['code'] for row in out['owed']]), (sent, [code]), out)
                    self.assertFalse(self.orca.closed() + self.started)

    def test_a_run_by_hand_waits_for_a_busy_role_and_for_typed_text(self):
        def typed(*_a, **_k):
            raise roles.RoleProblem('held', 'unsent_composer_text', 'Typed text.')

        for name, fake, code in (('_pane_turn_idle', lambda *_a: False, 'seat_mid_turn'),
                                 ('require_empty_composer', typed, 'unsent_composer_text')):
            with self.subTest(name):
                out = self.reopened('director', None, **{name: fake})
                self.assertEqual((self.sent, [row['code'] for row in out['owed']], out['status']), ([], [code], 'waiting'), out)
                self.assertFalse(self.orca.closed() + self.started)

    def test_a_run_by_hand_only_reads_a_role_with_another_gap(self):
        def in_order(_records, _adapter, row, *_a, **_k):
            return dict(ok=True, code='reconciled_live', outcome='completed', fenced=True, associated=False, record=row,
                        unproved={'code': 'run_unbound', 'message': ''})

        out = self.reopened('director', None, code='run_unbound', _reconcile_reopened=in_order)
        self.assertEqual((self.sent, self.orca.closed(), self.started), ([], [], []), out)

    def test_a_second_run_by_hand_changes_nothing(self):
        proof = {'fenced': True, 'associated': True}
        live = dict(ok=True, code='reconciled_live', outcome='completed', **proof)
        for role, project in self.SEATS:
            with self.subTest(role=role):
                in_order = dict(_reconcile_reopened=lambda _r, _a, row, *_x, **_k: dict(live, record=row),
                                standing_role_readback=lambda *_a, **_k: dict(proof))
                out = self.reopened(role, project, **in_order)
                self.assertEqual(([row['role'] for row in out['resumed']], out['owed']), ([role], []), out)
                record = self.records.get(role, project)
                with patch.multiple(roles, **in_order), \
                        patch.object(roles, 'fence_in_place_standing_role', side_effect=AssertionError('It is in order.')):
                    again = self.whole_pass(retry=True)
                self.assertEqual((again['owed'], self.records.get(role, project)), ([], record), again)
                self.assertFalse(self.sent + self.orca.closed() + self.started)


class LeftoverStartTests(analysts.AnalystDesk):
    """j3w1-os: started by hand on Thursday, its receipt was published and the file of that start stayed."""

    def leftover(self, **changes):
        rec = self.rec
        self.attempt.write_text(json.dumps(dict(
            dict(terminal=rec['terminal'], receipt='0' * 32 + '.analyst', prior='0' * 64, recovery='resume',
                 route=rec['route'], scope=rec.get('analyst_scope', 'single-repo'), dispatcher=rec['dispatcher_role'],
                 successor=dict(run=rec['run'], objective=rec['objective'])), **changes)))
        self.attempt.chmod(0o600)

    def test_a_finished_start_by_hand_keeps_no_analyst_away(self):
        """On 5.0.605 this was `analyst_attempt_pending` at every try."""
        asleep(self.desk.panes['term_lab'])
        self.leftover()
        self.assertBack(self.recover())
        self.assertEqual(len(self.words('terminal', 'create')), 1)

    def test_after_a_reboot_the_leftover_file_keeps_no_analyst_away(self):
        asleep(self.desk.panes['term_lab'])
        self.leftover()
        with patch.object(analysts.coord, 'boot_id', return_value=analysts.OTHER_BOOT):
            self.assertBack(self.recover())
        self.assertEqual(len(self.words('terminal', 'create')), 1)

    def test_a_live_analyst_only_loses_the_file(self):
        asleep(self.desk.panes['term_lab'])
        self.leftover()
        self.assertBack(self.recover())
        self.rec = json.loads(next(self.attempt.parent.glob('*.analyst')).read_text())
        self.leftover()
        self.desk.calls.clear()
        self.assertBack(self.recover())
        self.assertFalse(self.words('terminal', 'create') + self.words('terminal', 'close'))

    def designer(self, terminal):
        path = self.attempt.parent / ('9' * 32 + '.designer')
        path.write_text(json.dumps({'terminal': terminal}))
        path.chmod(0o600)

    def test_only_a_live_designer_keeps_its_analyst_away(self):
        """j3w1-os also had two Designer files. Orca may bring the dead tab of one back as a sleeping row."""
        named = dict(self.rec['terminal'], handle='term_design', tabId='tab-design', leafId='leaf-design')
        for tab in ('gone', 'asleep', 'live'):
            for agent in ('antigravity', None):
                with self.subTest(tab=tab, agent=agent):
                    self.setUp()
                    asleep(self.desk.panes['term_lab'])
                    self.designer(named)
                    if tab != 'gone':  # Orca gives the tab a new handle at its start; tab and leaf stay.
                        pane = self.desk.pane('term_again', ANALYST_ROOT, worktreeId=self.rec['workspace_id'],
                                              tabId='tab-design', leafId='leaf-design', title='Designer', incarnationId='i')
                        if tab == 'asleep':
                            asleep(pane)
                        pane['agentIdentity'] = agent
                    item = self.recover()
                    if tab == 'live':
                        self.assertEqual((item['status'], item['code']), ('held', 'analyst_workspace_invalid'), item)
                        self.assertFalse(self.words('terminal', 'create') + self.words('terminal', 'close'))
                    else:
                        self.assertBack(item)
                        self.assertEqual([w[w.index('--terminal') + 1] for w in self.words('terminal', 'close')],
                                         ['term_lab'])

    def test_an_analyst_that_runs_beside_its_designer_is_only_read(self):
        """That is their normal work, and every later pass and every run by hand looks at it (second review of Dec 25)."""
        self.designer(dict(self.rec['terminal'], handle='term_design', tabId='tab-design', leafId='leaf-design'))
        asleep(self.desk.panes['term_lab'])
        self.assertBack(self.recover())
        self.rec = json.loads(next(self.attempt.parent.glob('*.analyst')).read_text())
        self.desk.pane('term_design', ANALYST_ROOT, worktreeId=self.rec['workspace_id'], tabId='tab-design',
                       leafId='leaf-design', title='Designer', incarnationId='d', agentIdentity='antigravity')
        effects = lambda: [words for step in ('create', 'close', 'send') for words in self.words('terminal', step)]  # noqa: E731
        self.desk.calls.clear()
        self.assertBack(self.recover())
        self.assertFalse(effects())
        self.argv[:] = ['claude', '--resume', self.session]     # Orca started it again without its settings.
        item = self.recover()
        self.assertEqual((item['status'], item['code'], effects()), ('held', 'analyst_workspace_invalid', []), item)

    def test_a_designer_that_wakes_during_the_recovery_holds_its_analyst(self):
        """Every look at the tabs asks for it: before the new tab, and once more inside it before the seat is taken."""
        named = dict(self.rec['terminal'], handle='term_design', tabId='tab-design', leafId='leaf-design')
        for moment in ('before the new tab', 'inside the new tab'):
            with self.subTest(moment):
                self.setUp()
                asleep(self.desk.panes['term_lab'])
                self.designer(named)

                def tab():
                    return self.desk.pane('term_again', ANALYST_ROOT, worktreeId=self.rec['workspace_id'], tabId='tab-design',
                                          leafId='leaf-design', title='Designer', incarnationId='i', agentIdentity='antigravity')

                asleep(tab())
                word = ('terminal', 'close' if moment == 'before the new tab' else 'create')
                usual = self.desk.before[word]

                def wake(words, usual=usual, tab=tab):
                    tab()
                    return usual(words)

                self.desk.before[word] = wake
                item = self.recover()
                self.assertEqual((item['status'], item['code']), ('held', 'analyst_workspace_invalid'), item)
                self.assertEqual(len(self.words('terminal', 'create')), int(moment == 'inside the new tab'))
                self.assertNotIn('term_again', [w[w.index('--terminal') + 1] for w in self.words('terminal', 'close')])
                self.assertTrue((self.attempt.parent / analysts.coord._analyst_receipt_name(self.rec['terminal'])).exists())

    def test_a_designer_file_that_names_no_terminal_still_holds(self):
        asleep(self.desk.panes['term_lab'])
        self.designer(None)
        item = self.recover()
        self.assertEqual((item['status'], item['code']), ('held', 'analyst_workspace_invalid'), item)

    def test_a_start_that_never_published_this_receipt_still_holds(self):
        for change in (dict(successor=None), dict(successor=dict(run='run_other', objective=self.rec['objective'])),
                       dict(terminal=dict(self.rec['terminal'], handle='term_other')), dict(scope='other')):
            with self.subTest(change=change):
                self.setUp()
                asleep(self.desk.panes['term_lab'])
                self.leftover(**change)
                item = self.recover()
                self.assertEqual((item['status'], item['code']), ('held', 'analyst_attempt_pending'), item)
                self.assertFalse(self.words('terminal', 'create') + self.words('terminal', 'close'))
                self.assertTrue(self.attempt.exists())

for inherited in [name for name in dir(seats.OneRouteTests) if name.startswith('test_')]:
    setattr(RoleStartTests, inherited, None)    # Only the bench is shared; those tests run in their own module.

if __name__ == '__main__':
    unittest.main()
