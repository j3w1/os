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
    OLD, OTHER_RUN, OTHER_SESSION, PANE, RUN, SESSION, CoordinatorDesk,
)
import om_coordinator_launch as cl  # noqa: E402
import om_pod_reads as pod_reads  # noqa: E402


class OneRunOneSeatTests(CoordinatorDesk):
    def job(self, name, *, folder=None, run=RUN, **changes):
        """Another open job; `folder` is its worktree, or the coordinator's own one."""
        worktree = self.worktree if folder is None else self.worktree.parent / folder
        worktree.mkdir(exist_ok=True)
        row = pod_reads.Row(name, 'j3w1/os', worktree=str(worktree), branch='orca/' + name, run=run, **changes)
        self.desk.rows.append(row)
        log = self.home / f'.local/state/pod/objectives/j3w1--os/{name}.jsonl'
        log.write_text(json.dumps({'kind': 'objective', 'id': name, 'repository': 'j3w1/os',
                                   'source': {'kind': 'issue', 'repository': 'j3w1/os', 'number': 1166,
                                              'title': name, 'digest': '0' * 64}}) + '\n')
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


if __name__ == '__main__':
    unittest.main()
