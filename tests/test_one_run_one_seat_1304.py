"""#1304: one coordinator is one seat, however many jobs it holds. Replays of real shapes with invented names; nothing is live."""
from __future__ import annotations

import dataclasses
import json
import pathlib
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'kit/lib'))

import support  # noqa: E402,F401  (the suite's guard comes before any kit module)
from test_coordinator_recovery_1166 import (  # noqa: E402
    CLAUDE, OLD, OTHER_RUN, OTHER_SESSION, PANE, RUN, SESSION, CoordinatorDesk, fenced_argv,
)
import om_coordinator_launch as cl  # noqa: E402
import om_core as c  # noqa: E402
import om_pod_reads as pod_reads  # noqa: E402


class OsCoordinatorDesk(CoordinatorDesk):
    """Keep the inherited first job and its Pod log in the same repository as later jobs."""

    def setUp(self):
        super().setUp()
        first, = self.desk.rows
        self.desk.rows[0] = dataclasses.replace(first, repository=c.owner_repo('os'))
        self.write_job_log(first.objective, 'Coordinators come back')

    def write_job_log(self, name, title):
        repo = c.owner_repo('os')
        folder = self.home / '.local/state/pod/objectives' / f'{c.GITHUB_USER.lower()}--os'
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / f'{name}.jsonl'
        log.write_text(json.dumps({'kind': 'objective', 'id': name, 'repository': repo,
                                   'source': {'kind': 'issue', 'repository': repo, 'number': 1166,
                                              'title': title, 'digest': '0' * 64}}) + '\n')


class OneRunOneSeatTests(OsCoordinatorDesk):
    def job(self, name, *, folder=None, run=RUN, **changes):
        """Another open job; `folder` is its worktree, or the coordinator's own one."""
        worktree = self.worktree if folder is None else self.worktree.parent / folder
        worktree.mkdir(exist_ok=True)
        row = pod_reads.Row(name, c.owner_repo('os'), worktree=str(worktree), branch='orca/' + name, run=run, **changes)
        self.desk.rows.append(row)
        self.write_job_log(name, name)
        return row

    def moved(self, folder):
        """The job names another folder than the one its coordinator lives in."""
        (self.worktree.parent / folder).mkdir()
        self.desk.rows[0] = dataclasses.replace(self.desk.rows[0], worktree=str(self.worktree.parent / folder))

    def assertBackOnce(self, out, item, *also):
        self.assertBack(item, 'fenced_in_place')
        self.assertEqual((item['handle'], item['worktree'], len(out['items'])), (PANE, str(self.worktree), 1))
        self.assertEqual(sorted(item.get('same_seat', [])), sorted(also))
        self.assertEqual((self.created(), list(self.desk.panes)), ([], [PANE]))

    def test_several_jobs_in_several_folders_on_one_run_bring_one_coordinator_back_once(self):
        self.restored()
        self.job('job-two', folder='job-two')
        self.job('job-three', folder='job-three')
        out, item = self.recover()
        self.assertBackOnce(out, item, 'job-two', 'job-three')
        typed = len(self.desk.sent())
        out, item = self.recover()
        self.assertEqual((item['status'], item['code'], len(self.desk.sent()), self.created()), ('back', 'already_live', typed, []))

    def test_several_jobs_in_one_folder_on_one_run_bring_one_coordinator_back_once(self):
        self.restored()
        self.job('job-two')
        self.job('job-three')
        self.assertBackOnce(*self.recover(), 'job-two', 'job-three')

    def test_a_coordinator_in_another_folder_than_its_job_comes_back_in_its_own_folder(self):
        self.restored()
        self.moved('job-folder')
        self.assertBackOnce(*self.recover())

    def test_a_coordinator_started_for_an_earlier_job_comes_back_for_the_job_it_holds_now(self):
        self.restored(objective='earlier-job', run=None)
        self.moved('job-folder')
        self.assertBackOnce(*self.recover())

    def test_it_stays_away_only_when_every_one_of_its_jobs_waits_and_its_tab_was_closed(self):
        parked = lambda name: (pod_reads.Wait(name, 'parked', 'later', 1),)
        for both, closed in ((False, False), (True, False), (True, True)):
            with self.subTest(both=both, closed=closed):
                self.setUp()
                self.restored()
                self.desk.rows[0] = dataclasses.replace(self.desk.rows[0], waits=parked('issue-1166'))
                self.job('job-two', folder='job-two', waits=parked('job-two') if both else ())
                if closed:
                    self.desk.end(PANE, 'gone')
                out, item = self.recover()
                if closed:
                    self.assertUntouched(item, 'wait:parked:later')
                else:
                    self.assertBackOnce(out, item, 'job-two')

    def test_two_coordinators_that_claim_one_folder_are_both_held_and_nothing_moves(self):
        self.restored()
        self.job('job-two', run=OTHER_RUN)
        self.desk.run(OTHER_RUN, 'term_other-1', 4, 'tab-other:leaf-other')
        self.receipt('term_other-1', provider_session=OTHER_SESSION, objective='job-two', run=OTHER_RUN)
        from om_coordinator_launch import recover_restored_coordinators
        out = recover_restored_coordinators(self.desk)
        self.assertEqual([(item['status'], item['code']) for item in out['items']], [('held', 'duplicate_worktree_objectives')] * 2)
        self.assertEqual((self.desk.sent(), self.desk.closed(), self.desk.uses(), self.created()), ([], [], [], []))

    def seated(self, **bound):
        """The coordinator in its live tab before a stop, started for issue-1166 unless `bound` says otherwise."""
        self.desk.pane(OLD, str(self.worktree))
        self.desk.provider(OLD, fenced_argv(CLAUDE, SESSION))
        self.desk.run(RUN, OLD, 4, 'tab1:leaf1')
        self.live_receipt(OLD, **{'objective': 'issue-1166', 'run': RUN, **bound})

    def saved(self):
        return [(handle, entry['binding']['objective']['objective'], entry['worktree'], entry['session'])
                for handle, entry in cl.sealed_coordinator_evidence(self.desk).items()]

    def test_a_coordinator_with_several_jobs_on_one_run_is_saved_once(self):
        self.seated()
        self.job('job-two')
        self.job('another-job', folder='another-job')
        self.assertEqual(self.saved(), [(OLD, 'issue-1166', str(self.worktree), SESSION)])

    def test_sealed_evidence_saves_the_job_matching_the_live_worktree_branch(self):
        self.seated()
        self.job('job-two')
        real_orca = self.desk.orca

        def on_second_branch(*words, **options):
            reply = real_orca(*words, **options)
            if words[:2] == ('worktree', 'list'):
                for tree in (reply.get('result') or {}).get('worktrees') or ():
                    tree['branch'] = 'refs/heads/orca/job-two'
            return reply

        self.desk.orca = on_second_branch
        self.assertEqual(self.saved(), [(OLD, 'job-two', str(self.worktree), SESSION)])

    def test_a_second_live_tab_with_a_launch_record_of_the_run_saves_neither(self):
        self.seated()
        self.job('job-two')
        self.desk.pane('term_twin-1', str(self.worktree), tabId='tab2', leafId='leaf2')
        self.live_receipt('term_twin-1', objective='job-two', run=RUN)
        self.assertEqual(self.saved(), [])
        real = cl._valid_coordinator_record
        twin = lambda record: (record or {}).get('terminal', {}).get('handle') == 'term_twin-1'
        with patch.object(cl, '_valid_coordinator_record', side_effect=lambda record: not twin(record) and real(record)):
            self.assertEqual(self.saved(), [])  # A record of a live tab that cannot be read may claim the Run too.
        self.desk.panes.pop('term_twin-1')      # The record of a tab that is gone stays behind after every return.
        self.assertEqual(self.saved(), [(OLD, 'issue-1166', str(self.worktree), SESSION)])

    def test_a_second_live_start_for_one_of_the_jobs_that_never_got_the_run_saves_neither(self):
        self.seated()
        self.job('job-two')
        self.desk.pane('term_twin-1', str(self.worktree), tabId='tab2', leafId='leaf2')
        self.live_receipt('term_twin-1', objective='job-two')
        self.assertEqual(self.saved(), [])

    def test_a_launch_record_of_a_folder_that_no_job_names_is_not_saved(self):
        self.seated()
        self.moved('job-folder')
        self.job('job-two', folder='job-two')
        self.assertEqual(self.saved(), [])

    def test_a_launch_record_of_a_job_that_the_run_does_not_hold_is_not_saved(self):
        self.seated(objective='earlier-job')
        self.job('job-two')
        self.assertEqual(self.saved(), [])

    def test_two_runs_that_name_one_folder_are_not_saved(self):
        self.seated()
        self.job('job-two', run=OTHER_RUN)
        self.desk.run(OTHER_RUN, 'term_other-1', 4, 'tab-other:leaf-other')
        self.assertEqual(self.saved(), [])

    def coordinators(self, count):
        """That many coordinators, each on a Run of its own; the recovery step itself is replaced by the test."""
        self.desk.rows.clear()
        for number in range(count):
            run = f'run_aaaaaaaa{number:04d}'
            self.job(f'job-{number}', folder=f'job-{number}', run=run)
            self.desk.run(run, f'term_seat-{number}', 1, f'tab-{number}:leaf-{number}')

    def test_a_check_that_ran_out_of_time_makes_its_own_seat_wait_and_no_other(self):
        import om_core
        self.coordinators(8)

        def step(_adapter, _guard, row, _view, item, **_options):
            time.sleep(0.01 * (int(row.objective[-1]) % 3))       # The pool hands the seats to its threads in any order.
            if row.objective == 'job-5':
                om_core.note_unanswered('process scan')
            raise cl._hold_seat('coordinator_session_unproved', 'Nothing proves it.')

        with patch.object(cl, '_recover_coordinator', step):
            for _ in range(3):
                items = cl.recover_restored_coordinators(self.desk)['items']
                self.assertEqual([item['objective'] for item in items if item.get('waiting')], ['job-5'])
        self.assertEqual(len(items), 8)

    def test_a_seat_whose_run_or_folder_cannot_be_read_holds_only_itself(self):
        import om_seat_report as report
        self.coordinators(3)
        real = report._read_run
        for error, waits in ((ValueError('odd'), False), (subprocess.TimeoutExpired('orca', 1), False), (OSError('gone'), False)):
            def read(guard, run_id, *rest):
                if run_id.endswith('0001'):
                    raise error
                return real(guard, run_id, *rest)

            def step(_adapter, _guard, row, _view, item, *, placed, **_options):
                if placed.problem is not None:
                    raise placed.problem
                item.update(status='back', code='already_live')
                return True

            with self.subTest(error=type(error).__name__), patch.object(report, '_read_run', read), \
                    patch.object(cl, '_recover_coordinator', step):
                items = {item['objective']: item for item in cl.recover_restored_coordinators(self.desk)['items']}
                self.assertEqual({name: item['status'] for name, item in items.items()},
                                 {'job-0': 'back', 'job-1': 'held', 'job-2': 'back'})
                self.assertEqual(items['job-1']['code'], 'coordinator_recovery_error')

    def test_a_hold_that_can_pass_is_named_before_one_that_cannot(self):
        def asked(_guard, row, *_rest):
            raise cl._hold_seat({'job-one': 'on-hold:owner', 'job-two': 'github_unavailable', 'job-three': 'wait:parked:x'}[row], 'held')

        with patch.object(cl, '_require_resumable_objective', asked):
            for jobs, code in ((('job-one', 'job-two', 'job-three'), 'github_unavailable'),
                               (('job-one', 'job-three'), 'on-hold:owner')):
                with self.subTest(jobs=jobs), self.assertRaises(Exception) as held:
                    cl._require_resumable_seat(None, jobs, 'os', {})
                self.assertEqual(held.exception.code, code)

    def test_it_is_told_to_resume_a_job_that_may_go_on(self):
        self.restored()
        self.desk.rows[0] = dataclasses.replace(
            self.desk.rows[0], waits=(pod_reads.Wait('issue-1166', 'parked', 'later', 1),))
        self.job('job-two', folder='job-two')
        out, item = self.recover()
        self.assertBackOnce(out, item, 'job-two')
        self.assertIn('pod resume --objective job-two', json.dumps(self.desk.sent()))
        self.assertNotIn('pod resume --objective issue-1166', json.dumps(self.desk.sent()))

    def test_recovery_resumes_the_job_matching_the_worktree_branch_and_keeps_the_other_open(self):
        self.restored()
        self.job('job-two')
        real_orca = self.desk.orca

        def on_second_branch(*words, **options):
            reply = real_orca(*words, **options)
            if words[:2] == ('worktree', 'list'):
                for tree in (reply.get('result') or {}).get('worktrees') or ():
                    tree['branch'] = 'refs/heads/orca/job-two'
            elif words[:2] == ('worktree', 'show'):
                tree = (reply.get('result') or {}).get('worktree')
                if isinstance(tree, dict):
                    tree['branch'] = 'refs/heads/orca/job-two'
            return reply

        self.desk.orca = on_second_branch
        out, item = self.recover()
        import om_roles_thin as roles
        self.assertEqual({key: item.get(key) for key in ('status', 'code', 'fenced', 'associated')},
                         {'status': 'back', 'code': 'fenced_in_place', 'fenced': True, 'associated': True}, item)
        self.assertEqual(self.desk.runs[RUN]['coordinator_handle'], item['handle'])
        self.assertIn(item['handle'], roles.run_coordinator_handles(RUN))
        receipt = roles.read_status_file(cl.coordinator_status_path(self.worktree, item['handle']))
        self.assertEqual((receipt['provider_session'], receipt['objective'], receipt['run']), (SESSION, 'job-two', RUN))
        self.assertEqual((item['handle'], item['worktree'], len(out['items'])), (PANE, str(self.worktree), 1))
        self.assertEqual(item.get('same_seat'), ['issue-1166'])
        self.assertEqual((self.created(), list(self.desk.panes)), ([], [PANE]))
        self.assertEqual(item['objective'], 'job-two')
        self.assertIn('pod resume --objective job-two', json.dumps(self.desk.sent()))
        self.assertNotIn('pod resume --objective issue-1166', json.dumps(self.desk.sent()))


if __name__ == '__main__':
    unittest.main()
