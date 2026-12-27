"""#1304 PoD#1: what Orca answered after the restart of Dec 24, 2026, replayed against the recovery, one case per cause.

`fixtures/restart-1304.json` keeps the shape and Orca's own words of those answers; every id, path, title and text in it
is invented. Each case goes in through a function that 5.0.578 had too, and fails there. Nothing here is live."""
import copy
import json
import pathlib
import sys
import types
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'kit/lib'), str(ROOT / 'tests')]

import support  # noqa: E402,F401  (the suite's guard comes before any kit module)
import om_coordinator_launch as coord  # noqa: E402
import om_roles_thin as roles  # noqa: E402
import test_analysts_return_1304 as analysts  # noqa: E402
import test_coordinators_return_1304 as coordinators  # noqa: E402
import test_seats_return_1304 as seats  # noqa: E402
from test_seat_report import RT2  # noqa: E402

REAL = json.loads((ROOT / 'tests/fixtures/restart-1304.json').read_text())
OURS = ('handle', 'worktreeId', 'worktreePath', 'branch', 'tabId', 'leafId', 'title')


def sleep_as_orca_said(desk, handle):
    """From now on this tab answers exactly as all 47 sleeping tabs did: `exited` in the list, `unverifiable` alone."""
    mine = {key: desk.panes[handle][key] for key in OURS if key in desk.panes[handle]}
    desk.panes[handle] = dict(REAL['sleeping_in_list'], **mine)
    show = desk.before.get(('terminal', 'show'))

    def answer(words):
        if words[words.index('--terminal') + 1] == handle and handle in desk.panes:
            return desk.reply(terminal=dict(REAL['sleeping_in_show'], **mine))
        return show(words) if show else None

    desk.before['terminal', 'show'] = answer


class RoleReplays(seats.OneRouteTests):
    """The Director and a lead."""

    def test_a_sleeping_tab_keeps_no_role_away(self):
        for role, project in self.SEATS:
            with self.subTest(role=role):
                self.bench(role, project)
                sleep_as_orca_said(self.orca, 'term_new')
                item = self.recover()
                self.assertEqual((item['status'], item['code'], self.started), ('back', 'fenced_session_resumed', [['term_new']]), item)

    def test_a_second_run_on_its_old_tab_keeps_no_role_away(self):
        for role, project in self.SEATS:
            with self.subTest(role=role):
                self.bench(role, project)
                self.orca.runs = {'run_job': None, **self.orca.runs}        # The newer one, which Orca names for that tab.
                self.orca.run('run_job', 'term_old', 1)
                sleep_as_orca_said(self.orca, 'term_new')
                item = self.recover()
                self.assertEqual((item['status'], self.started), ('back', [['term_new']]), item)

    def test_a_lead_comes_back_although_nothing_captured_its_settings(self):
        """Dec 17 the leads ran under sudo, Dec 24 Claude had changed since they started: both times 0 of 5 captured.

        Either way the window's record had no row for the lead."""
        import om_orca_resume as resume

        self.bench('lead', 'pod')
        sleep_as_orca_said(self.orca, 'term_new')
        window = {'id': 'win-000000001304', 'old_runtime': 'rt-old'}
        root = self.store.root / 'orca-resume'
        resume.capture(window, dict(window, operation='op-1304', live_handles=['term_old'], final_read={'complete': True}), root=root)
        manifest = resume.load(window['id'], root=root)
        manifest['ready'] = self.orca.runtime
        resume.save(manifest, root=root)
        native = types.SimpleNamespace(orca=self.orca.orca, call=lambda *_a, **_k: (0, b'{"ok": true, "results": []}', b''))
        recover = roles.recover_standing_roles
        with patch.object(roles, 'recover_standing_roles',   # It looks at the bench's processes, not at this computer's.
                          side_effect=lambda *args, **named: recover(*args, **dict(named, proc=self.proc))), \
                patch.object(coord, 'relink_restored_analysts', return_value={'ok': True, 'items': [], 'errors': []}), \
                patch('om_coordinator_launch.recover_restored_coordinators', return_value={'ok': True, 'state': 'ran', 'items': [], 'errors': []}), \
                patch.object(coord, 'scan_folder_analyst_records', return_value={'ok': True, 'records': [], 'errors': []}), \
                patch.object(resume, '_check_stage_d_fence'), \
                patch('om_orca_maintenance._seat_recovery_notice', return_value={'state': 'sent'}):
            out = resume.resume_boot_owed(self.store, native=native, manifest_root=root, use_management_lock=False)
        self.assertEqual(([row['role'] for row in out.get('resumed') or ()], out.get('owed')), (['lead'], []), out)

    def test_an_observation_that_names_the_old_terminal_keeps_no_role_away(self):
        """demo-client and os: the last bring-back had left the old terminal in the record."""
        for role, project in self.SEATS:
            with self.subTest(role=role):
                self.bench(role, project)
                before = dict(roles.runtime_binding(self.record), terminal='term_before-that', incarnation='inc-before-that')
                seen = dict(id=self.record['provider_session'], source='provider_process', terminal=before['terminal'],
                            incarnation=before['incarnation'])
                self.records.change(role, project, lambda row, seen=seen, before=before: row.update(
                    session_observation=seen, runtime_history=[{'kind': 'bring-back', 'prior': before}]))
                sleep_as_orca_said(self.orca, 'term_new')
                item = self.recover()
                self.assertEqual((item['status'], len(self.started)), ('back', 1), item)
                self.bench(role, project)       # A terminal the role never had proves nothing.
                self.records.change(role, project, lambda row, seen=seen: row.update(session_observation=seen))
                sleep_as_orca_said(self.orca, 'term_new')
                self.assertEqual((self.recover()['status'], self.started), ('held', []))


    def lead_as_recorded(self, shape):
        """The bench's lead with one of the four real records: its terminals, Run, history and outdated observation."""
        self.bench('lead', 'pod')
        place = roles.placement('lead', 'pod')
        text = json.dumps(shape).replace('"LEAD"', '"pod"').replace('"WORKTREE"', json.dumps(place['worktree']))
        self.record = self.records.change('lead', 'pod', lambda row: row.update(json.loads(text))) or self.records.get('lead', 'pod')
        self.orca.runs.clear()
        self.orca.run(shape['run'], shape['terminal'], shape['run_generation'])
        return shape['session_observation']['terminal']

    def test_the_four_leads_come_back_with_the_records_they_really_had(self):
        """demo-client, pod, theme and project.example.com on Dec 24: the observation named the terminal of an earlier start."""
        for number, shape in enumerate(REAL['leads_after_a_bring_back']):
            with self.subTest(lead=number):
                old = self.lead_as_recorded(shape)
                self.assertNotEqual(old, self.record['terminal'])
                sleep_as_orca_said(self.orca, 'term_new')
                item = self.recover()
                self.assertEqual((item['status'], self.started), ('back', [['term_new']]), item)

    def test_nothing_starts_while_the_old_terminal_still_has_a_live_agent(self):
        for number, shape in enumerate(REAL['leads_after_a_bring_back']):
            for place in ('role', 'elsewhere'):
                for sleeping in (True, False):
                    with self.subTest(lead=number, place=place, sleeping_tab=sleeping):
                        old = self.lead_as_recorded(shape)
                        if sleeping:
                            sleep_as_orca_said(self.orca, 'term_new')
                        else:
                            self.orca.panes.pop('term_new')
                        self.orca.pane(old, self.record['worktree'] if place == 'role' else '/w/elsewhere', tabId='tab-old',
                                       leafId='leaf-old', incarnationId=shape['session_observation']['incarnation'])
                        self.orca.conversations['tab-old:leaf-old'] = 'another-conversation'
                        item = self.recover()
                        self.assertEqual((item['status'], self.started, self.orca.closed()), ('held', [], []), item)
                        self.assertIn(old, item['message'])


class RunReplays(unittest.TestCase):
    def test_a_pane_that_answers_with_its_own_run_under_its_former_handle_is_no_conflict(self):
        """The Director: Orca kept the pane, so it answered with its Run while the Run still named the old handle."""
        from test_seat_report import CoordinatorRegistry, OrcaRuns
        import contextlib
        import tempfile

        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            registry = CoordinatorRegistry(pathlib.Path(tmp))
            stack.enter_context(registry.reader())
            desk = OrcaRuns(registry)
            desk.pane('term_now', '/w/director', tabId='tab-1', leafId='leaf-1')
            run = desk.run('run_dir', 'term_before', 4, 'tab-1:leaf-1')
            desk.before['orchestration', 'run-current'] = lambda _: desk.reply(run=dict(run))
            seat = roles.RunSeat('term_now', 'inc-1', 'tab-1:leaf-1', '/w/director', desk.runtime)
            former = [dict(terminal='term_before', incarnation='inc-before')]
            state = lambda: roles.run_seat_state(desk, seat, 'run_dir', former=former, generation=4)
            self.assertEqual(state(), ('term_before', 4))
            for change in (dict(id='run_other'), dict(consumer_generation=5), dict(coordinator_handle='term_stranger')):
                desk.before['orchestration', 'run-current'] = lambda _, change=change: desk.reply(run=dict(run, **change))
                with self.assertRaises(roles.RoleProblem) as held:
                    state()
                self.assertEqual(held.exception.code, 'rebind_run_conflict', change)

    def test_a_lead_whose_old_tab_also_held_the_run_of_its_own_job_gets_its_own_run_back(self):
        """demo-client and project.example.com, Dec 24: a Pod job opened without --run gave the lead's tab a second Run."""
        from test_seat_report import CoordinatorRegistry, OrcaRuns
        import contextlib
        import tempfile

        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            registry = CoordinatorRegistry(pathlib.Path(tmp))
            stack.enter_context(registry.reader())
            desk = OrcaRuns(registry)
            desk.run('run_job', 'term_before', 1, 'tab-old:leaf-old')       # The newer one, which Orca names for that tab.
            desk.run('run_lead', 'term_before', 4, 'tab-old:leaf-old')
            self.assertEqual(desk.held_by('term_before')['id'], 'run_job')
            desk.pane('term_now', '/w/lead', tabId='tab-new', leafId='leaf-new')
            seat = roles.RunSeat('term_now', 'inc-1', 'tab-new:leaf-new', '/w/lead', desk.runtime)
            self.assertEqual(roles.reassociate_run(
                desk, seat, 'run_lead', former=[dict(terminal='term_before', incarnation='inc-before')], generation=4,
                guard=contextlib.nullcontext), 5)
            self.assertEqual((desk.held_by('term_now')['id'], desk.runs['run_job']['coordinator_handle'], len(desk.uses())),
                             ('run_lead', 'term_before', 1))


class AnalystReplays(analysts.AnalystDesk):
    def test_a_sleeping_tab_keeps_no_analyst_away(self):
        sleep_as_orca_said(self.desk, 'term_lab')
        self.assertBack(self.recover())

    def test_a_record_of_a_closed_plan_is_no_failure(self):
        sleep_as_orca_said(self.desk, 'term_lab')
        with self.base.log.open('a') as log:
            print(json.dumps(dict(kind='objective', dropped=True, n=2, at='2026-12-01T00:00:02Z')), file=log)
        out = self.base.recover()
        self.assertEqual((out['items'][0]['status'], out['ok']), ('skipped', True), out)

    def test_an_attempt_of_dec_17_keeps_no_analyst_away(self):
        sleep_as_orca_said(self.desk, 'term_lab')
        self.save('launching')
        self.assertBack(self.recover())


class SleepingCoordinatorReplays(coordinators.OwnSleepingTabTests):
    def test_a_sleeping_tab_keeps_no_coordinator_away(self):
        self.asleep()
        sleep_as_orca_said(self.desk, coordinators.OLD)
        _, item = self.recover()
        self.assertBack(item, 'fenced_session_resumed')


class OldWorkerReplays(coordinators.CoordinatorDesk):
    def test_one_worker_of_the_old_orca_stops_no_coordinator(self):
        """Two dead workers of the Orca before it blocked every coordinator, on both paths."""
        self.restored()
        old = copy.deepcopy(REAL['worker_of_the_old_orca'])
        old['resource']['endpointId'] = RT2
        self.desk.before['orchestration', 'worker-list'] = lambda _: self.desk.reply(
            workers=[old], scope={'source': 'all'}, page={'limit': 100, 'total': 1, 'hasMore': False, 'nextCursor': None})
        _, item = self.recover()
        self.assertBack(item, 'fenced_in_place')


def load_tests(loader, _tests, _pattern):
    """Only the replays: the benches they stand on bring tests of their own, which run in their own modules."""
    return unittest.TestSuite(case(name) for case in (RoleReplays, RunReplays, AnalystReplays, SleepingCoordinatorReplays,
                                                         OldWorkerReplays)
                              for name in loader.getTestCaseNames(case) if name in vars(case))


if __name__ == '__main__':
    unittest.main()
