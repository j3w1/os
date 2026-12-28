"""#1304: coordinators come back by themselves. Every reply here is a replay with invented names; nothing is live."""
from __future__ import annotations

import dataclasses
import json
import pathlib
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'kit/lib'))

import support  # noqa: E402,F401  (the suite's guard comes before any kit module)
import om_admin  # noqa: E402
import om_admin_fam_pod as pod  # noqa: E402
import om_coordinator_launch as cl  # noqa: E402
import om_core as c  # noqa: E402
import om_orca_maintenance as maintenance  # noqa: E402
import om_orca_restart as restart  # noqa: E402
import om_pod_reads as pod_reads  # noqa: E402
import om_roles_thin as roles  # noqa: E402
import om_seat_report as report  # noqa: E402
import om_start_ready as ready  # noqa: E402
import test_coordinator_recovery_1166 as before  # noqa: E402
from test_coordinator_recovery_1166 import (  # noqa: E402
    CLAUDE, OLD, OTHER_SESSION, PANE, RUN, SESSION, CoordinatorDesk, fenced_argv,
)
from test_seat_report import RT1, RT2  # noqa: E402


def worker_row(handle, worktree_id, *, endpoint, run='run_worker0001'):
    """One active worker as Orca listed it on Dec 24; `endpoint` is the Orca start that made it."""
    return {'dispatchId': 'dispatch-1', 'taskId': 'task-1', 'runId': run, 'workerState': 'running',
            'dispatchStatus': 'dispatched', 'agentTerminalHandle': handle, 'terminalState': 'active',
            'coordinatedFrom': None, 'projection': {}, 'resource': {
                'terminalHandle': handle, 'worktreeId': worktree_id, 'endpointId': endpoint, 'endpointIncarnation': 'inc-w',
                'ownershipState': 'owned', 'releaseState': None}}


class OldWorkerRowTests(CoordinatorDesk):
    """R1.6: a current reply that still carries one worker of an earlier Orca start."""

    def workers(self, *rows, runtime=None):
        def answer(_words):
            reply = self.desk.reply(workers=list(rows), scope={'source': 'all'}, page={
                'limit': 100, 'total': len(rows), 'hasMore': False, 'nextCursor': None})
            if runtime:
                reply['_meta'] = {'runtimeId': runtime}
            return reply
        self.desk.before[('orchestration', 'worker-list')] = answer

    def test_one_old_row_is_named_alone_and_the_coordinator_comes_back(self):
        for worktree in ('wt-elsewhere', 'wt-1'):
            with self.subTest(worktree=worktree):
                self.setUp()
                self.restored()
                self.workers(worker_row('term_worker-old', worktree, endpoint=RT2))
                out, item = self.recover()
                self.assertEqual((item or {}).get('status'), 'back', out)
                self.assertBack(item, 'fenced_in_place')
                self.assertEqual([row['handle'] for row in out['old_workers']], ['term_worker-old'])

    def test_beside_an_old_row_two_live_tabs_are_told_apart_by_their_conversation(self):
        for clear in (True, False):
            with self.subTest(clear=clear):
                self.setUp()
                self.restored()
                self.desk.pane('term_worker-1', str(self.worktree), tabId='tab-w', leafId='leaf-w', incarnationId='inc-w', ptyId='pty-w')
                self.desk.provider('term_worker-1', ['/usr/bin/claude', *(['--resume', OTHER_SESSION] if clear else [])],
                                   scope=False)
                self.workers(worker_row('term_worker-old', 'wt-1', endpoint=RT2))
                _, item = self.recover()
                if clear:
                    self.assertBack(item, 'fenced_in_place')
                    self.assertEqual(item['handle'], PANE)
                else:
                    self.assertUntouched(item, 'duplicate_tabs')
                self.assertIn('term_worker-1', self.desk.panes)
                self.assertEqual([words for words in self.desk.calls if 'term_worker-1' in words and words[:2] in (
                    ('terminal', 'send'), ('terminal', 'close'))], [])

    def test_a_reply_of_another_orca_start_still_stops_the_step(self):
        self.restored()
        self.workers(worker_row('term_worker-old', 'wt-1', endpoint=RT2), runtime=RT2)
        out, item = self.recover()
        self.assertEqual((item, out['errors'], self.desk.sent(), self.desk.closed()), (None, ['mixed_runtime'], [], []))

    def test_beside_an_old_row_a_live_tab_is_the_coordinators_only_by_its_own_conversation(self):
        self.restored(session=OTHER_SESSION)
        self.receipt(OLD, CLAUDE, provider_session=SESSION, objective='issue-1166', run=RUN)
        self.workers(worker_row('term_worker-old', 'wt-1', endpoint=RT2))
        out, item = self.recover()
        self.assertEqual(((item or {}).get('status'), self.desk.sent(), self.desk.closed(), self.created()),
                         ('held', [], [], []), out)

    def test_the_reader_reports_the_old_row_and_keeps_the_current_ones(self):
        self.workers(worker_row('term_worker-old', 'wt-1', endpoint=RT2), worker_row('term_worker-now', 'wt-2', endpoint=RT1))
        found, problem = report._active_workers_by_handle(report._NativeGuard(self.desk), RT1)
        self.assertIsNone(problem)
        self.assertEqual((list(found['by_handle']), found['old']), (
            ['term_worker-now'], [{'handle': 'term_worker-old', 'worktree_id': 'wt-1', 'run': 'run_worker0001'}]))


class SleepingTabCase(CoordinatorDesk):
    """R1.3: the coordinator's own old tab goes first. No close, no start."""

    def setUp(self):
        super().setUp()
        plain = roles.prove_tab_unused

        def unused(pane, session, *, holder=None, **options):
            """The desk's process proof, which also allows the seat's own live provider, as the real one does."""
            mine = next((key for key, row in self.desk.processes.items() if holder and row['pid'] == holder['pid']), None)
            if mine is None or pane['handle'] == mine:
                return plain(pane, session, **options)
            with patch.dict(self.desk.processes, clear=False):
                self.desk.processes.pop(mine)
                return plain(pane, session, **options)

        change = patch.object(roles, 'prove_tab_unused', unused)
        change.start()
        self.addCleanup(change.stop)

    def asleep(self):
        desk = self.desk
        desk.run(RUN, OLD, 4, 'tab-old:leaf-old')
        tab = desk.pane(OLD, str(self.worktree), connected=False, agentIdentity=None, incarnationId=None, ptyId=None,
                        verdict='exited', orphaned=False, writable=False, tabId='tab-1', leafId='leaf-1')
        self.receipt(OLD, provider_session=SESSION, objective='issue-1166', run=RUN)
        desk.agents = []
        return tab


class OwnSleepingTabTests(SleepingTabCase):
    def order(self):
        return [words[1] for words in self.desk.calls if words[0] == 'terminal' and words[1] in ('close', 'create')]

    def test_its_sleeping_tab_is_closed_before_the_start(self):
        self.asleep()
        _, item = self.recover()
        self.assertBack(item, 'fenced_session_resumed')
        self.assertEqual((self.order(), list(self.desk.panes)), (['close', 'create'], [item['handle']]))

    def test_the_lead_that_started_it_is_kept_although_its_old_tab_is_closed_first(self):
        self.asleep()
        self.receipt(OLD, provider_session=SESSION, objective='issue-1166', run=RUN, lead_run='run_lead1304')
        _, item = self.recover()
        self.assertBack(item, 'fenced_session_resumed')
        receipt = roles.read_status_file(cl.coordinator_status_path(self.worktree, item['handle']))
        self.assertEqual((self.desk.closed(), receipt.get('lead_run')), ([OLD], 'run_lead1304'))

    def test_a_refused_close_starts_nothing_and_names_the_tab(self):
        self.asleep()
        self.desk.before[('terminal', 'close')] = lambda _words: {
            'ok': False, 'outage': False, 'code': 'terminal_close_failed', '_meta': {'runtimeId': RT1}}
        _, item = self.recover()
        self.assertEqual((item['status'], self.created(), list(self.desk.panes)), ('held', [], [OLD]), item)
        self.assertIn(OLD, item['message'])

    def test_a_start_that_fails_after_the_close_stays_owed_and_the_next_pass_starts_it(self):
        """The lead's condition: the closed tab is not lost work, its conversation is started by the next try."""
        self.asleep()
        refused = {'ok': False, 'outage': False, 'code': 'terminal_create_failed', '_meta': {'runtimeId': RT1}}
        self.desk.before[('terminal', 'create')] = lambda _words: refused
        _, item = self.recover()
        self.assertEqual((item['status'], self.desk.closed(), list(self.desk.panes)), ('held', [OLD], []), item)
        self.assertTrue(item['message'])
        row, _, _ = restart._pass_result('b' * 32, {'status': 'completed', 'coordinators': {'ok': False, 'items': [item]}}, None)
        self.assertEqual([seat['label'] for seat in row['owed']], [item['label']])
        del self.desk.before[('terminal', 'create')]
        _, item = self.recover()
        self.assertBack(item, 'fenced_session_resumed')
        self.assertEqual((self.desk.closed(), list(self.desk.panes)), ([OLD], [item['handle']]))

    def test_a_sleeping_tab_with_a_new_handle_is_its_own_by_pane_or_by_saved_conversation(self):
        for proof in ('pane', 'conversation'):
            with self.subTest(proof):
                self.setUp()
                self.asleep()
                tab = self.desk.panes.pop(OLD)
                tab.update(handle='term_again-1')
                if proof == 'conversation':
                    tab.update(tabId='tab-moved', leafId='leaf-moved')
                    self.desk.conversations['tab-moved:leaf-moved'] = SESSION
                self.desk.panes['term_again-1'] = tab
                _, item = self.recover()
                self.assertBack(item, 'fenced_session_resumed')
                self.assertEqual((self.desk.closed(), list(self.desk.panes)), (['term_again-1'], [item['handle']]))

    def beside(self, handle, **row):
        return self.desk.pane(handle, str(self.worktree), **dict(dict(
            connected=False, agentIdentity=None, incarnationId=None, ptyId=None, verdict='exited', orphaned=False,
            writable=False, tabId='tab-' + handle, leafId='leaf-' + handle), **row))

    def test_no_tab_outside_the_seat_is_ever_closed(self):
        """A sleeping worker, a plain shell, asleep or live, and another saved conversation in the same worktree."""
        self.asleep()
        self.beside('term_worker-1', title='../fix-forms')
        self.beside('term_shell-1', title='')
        self.beside('term_shell-2', title='', connected=True, incarnationId='inc-s', ptyId='pty-s', verdict='running',
                    writable=True)
        self.beside('term_other-1', title='Coordinator')
        self.desk.conversations['tab-term_other-1:leaf-term_other-1'] = OTHER_SESSION
        _, item = self.recover()
        self.assertBack(item, 'fenced_session_resumed')
        self.assertEqual((self.desk.closed(), set(self.desk.panes)), (
            [OLD], {item['handle'], 'term_worker-1', 'term_shell-1', 'term_shell-2', 'term_other-1'}))

    def test_an_older_tab_and_its_sleeping_tab_both_go_before_the_one_start(self):
        for refused in (False, True):
            with self.subTest(refused=refused):
                self.setUp()
                self.asleep()
                self.beside('term_early-1', title='Coordinator')
                self.receipt('term_early-1', provider_session=SESSION, objective='issue-1166', run=RUN)
                self.desk.conversations['tab-term_early-1:leaf-term_early-1'] = SESSION
                if refused:
                    self.desk.before[('terminal', 'close')] = lambda _words: {
                        'ok': False, 'outage': False, 'code': 'terminal_close_failed', '_meta': {'runtimeId': RT1}}
                _, item = self.recover()
                if refused:
                    self.assertEqual((item['status'], self.created(), set(self.desk.panes)),
                                     ('held', [], {OLD, 'term_early-1'}), item)
                    continue
                self.assertBack(item, 'fenced_session_resumed')
                self.assertEqual((self.order(), list(self.desk.panes)), (['close', 'close', 'create'], [item['handle']]))

    def test_a_sleeping_tab_that_may_be_its_own_is_named_and_nothing_happens(self):
        self.asleep()
        self.beside('term_unclear-1', title='Coordinator')
        _, item = self.recover()
        self.assertUntouched(item, 'role_tab_unproved')
        self.assertIn('term_unclear-1', item['message'])

    def test_a_live_coordinator_loses_its_old_tab_and_stays_back_when_that_fails(self):
        for refused in (False, True):
            with self.subTest(refused=refused):
                self.setUp()
                self.restored()
                self.assertEqual(self.recover()[1]['status'], 'back')
                self.beside('term_again-1')
                self.desk.conversations['tab-term_again-1:leaf-term_again-1'] = SESSION
                if refused:
                    self.desk.before[('terminal', 'close')] = lambda _words: {
                        'ok': False, 'outage': False, 'code': 'terminal_close_failed', '_meta': {'runtimeId': RT1}}
                _, item = self.recover()
                self.assertEqual((item['status'], item['code'], item['handle']), ('back', 'already_live', PANE), item)
                self.assertEqual('term_again-1' in self.desk.panes, refused)
                self.assertEqual('term_again-1' in (item.get('message') or ''), refused)


class WaitingCoordinatorTests(CoordinatorDesk):
    """R4.5: the sweep asks again for a coordinator that only waits, and for no other one."""

    def woken(self):
        """What the sweep starts after one real pass over this coordinator."""
        with tempfile.TemporaryDirectory() as temp:
            base = pathlib.Path(temp)
            store = roles.st.Store(base / 'admin', anchor=base / 'anchor')
            store.init()
            out, item = self.recover()
            restart.record_pass('a' * 32, {'status': 'completed', 'resumed': [], 'owed': [], 'coordinators': out}, store)
            started = []
            restart.wake_owed(store, service=lambda: {'ActiveState': 'active', 'InvocationID': 'a' * 32},
                              runner=started.append, older=lambda _start: False)
            return item, len(started)

    def test_a_busy_a_drafted_and_an_unfinished_one_are_tried_again(self):
        for code in ('seat_mid_turn', 'unsent_composer_text', 'coordinator_launch_pending'):
            with self.subTest(code):
                self.setUp()
                desk = self.restored()
                if code == 'seat_mid_turn':
                    desk.before[('terminal', 'wait')] = lambda _words, desk=desk: desk.reply(wait={'satisfied': False})
                elif code == 'unsent_composer_text':
                    desk.drafts[PANE] = 'half a thought'
                else:
                    waits = cl._hold_seat(code, 'A start of this coordinator is still open; it expires by itself.')
                    self.enterContext(patch.object(cl, 'fence_in_place_coordinator', side_effect=waits))
                item, started = self.woken()
                self.assertEqual((item['status'], item['code'], started), ('held', code, 1), item)

    def test_one_orca_read_that_does_not_answer_never_ends_the_tries(self):
        """Each read of a whole recovery fails once, as the real adapter reports a timeout. The next pass reads again."""
        missed, reads, at, total, finished = pod.parse_orca(None, b'', b'TimeoutExpired'), [], 0, 0, []
        while at <= total:
            self.setUp()
            self.restored()
            plain, reads = self.desk.orca, []

            def orca(*words, write=False, plain=plain, reads=reads, at=at, **options):
                if not write:
                    reads.append(words[:2])
                    if len(reads) == at:                    # 0 is the pass in which every read answers.
                        return dict(missed)
                return plain(*words, write=write, **options)

            with self.subTest(at=at), patch.object(self.desk, 'orca', orca):
                item, started = self.woken()
                self.assertTrue(started or (item or {}).get('status') == 'back', (reads[at - 1], item))
            if at and (item is None or not self.desk.sent()):      # Nothing was typed yet, so the next pass does it all.
                finished.append(reads[at - 1])
                self.assertBack(self.recover()[1], 'fenced_in_place')
            at, total = at + 1, total or len(reads)
        self.assertLessEqual({('worktree', 'list'), ('orchestration', 'worker-list'), ('orchestration', 'run-show'),
                              ('orchestration', 'run-current'), ('terminal', 'show')}, set(finished))

    def test_a_hold_that_needs_a_person_is_not_tried_again(self):
        self.restored(holder='term_elsewhere-1')
        item, started = self.woken()
        self.assertEqual((item['status'], item['code'], started), ('held', 'rebind_run_conflict', 0), item)

    def test_an_old_tab_whose_process_still_ends_keeps_its_wait(self):
        self.restored()
        waits = roles.RoleProblem('waiting', 'tab_process_alive', 'A process still has it.')
        with patch.object(cl, 'fence_in_place_coordinator', side_effect=waits):
            self.assertEqual(self.woken()[1], 1)


class DriftedCoordinatorTests(CoordinatorDesk):
    """R1.4, PoD#5: a coordinator without its settings reads DRIFTED, not BACK."""

    def look(self, status, argv, *, receipt_at=PANE, reason=None, session=SESSION):
        self.setUp()
        self.receipt(receipt_at, provider_session=SESSION, objective='issue-1166', run=RUN)
        seat = report._seat('coordinator', 'coordinator:x', 'coordinator x', status, project='os', reason=reason,
                            worktree=str(self.worktree), handle=PANE if status == 'BACK' else None, handles=[PANE])
        launches = {} if argv is None else {PANE: {'argv': argv, 'session': session, 'scope': ['none']}}
        found = report._check_coordinator_launch(seat, self.desk.rows[0], lambda: launches)
        return found['status'], found.get('launch_settings'), found.get('detail') or ''

    def test_it_is_drifted_without_its_settings_and_back_with_them(self):
        bare = ['/usr/bin/claude', '--resume', SESSION]
        unproved = 'coordinator_association_unproved'
        self.assertEqual(self.look('BACK', fenced_argv(CLAUDE, SESSION))[:2], ('BACK', 'verified'))
        status, settings, detail = self.look('BACK', bare)
        self.assertEqual((status, settings), ('DRIFTED', 'drifted'))
        self.assertIn('missing --settings', detail)
        # Orca reopened it in a new tab after a restart: its receipt still names the former one.
        self.assertEqual(self.look('UNKNOWN', bare, receipt_at=OLD, reason=unproved)[:2], ('DRIFTED', 'drifted'))

    def test_without_proof_the_status_stays_as_it_was(self):
        unproved = 'coordinator_association_unproved'
        self.assertEqual(self.look('BACK', None)[:2], ('BACK', 'unknown'))
        self.assertEqual(self.look('UNKNOWN', None, receipt_at=OLD, reason=unproved)[:2], ('UNKNOWN', None))
        other = ['/usr/bin/claude', '--resume', OTHER_SESSION]
        self.assertEqual(self.look('UNKNOWN', other, receipt_at=OLD, reason=unproved, session=OTHER_SESSION)[:2],
                         ('UNKNOWN', None))


class ImplementHoldTests(CoordinatorDesk):
    """PoD#7: the recovery runs past its first check, also while Pod holds the implement role."""

    HOLD = {'role': 'implement', 'owner': 'j3w1', 'reason': 'freeze'}

    def test_an_implement_hold_keeps_no_coordinator_away_and_is_named_and_kept(self):
        for absent in (False, True):
            with self.subTest(absent=absent):
                self.setUp()
                self.restored()
                if absent:
                    self.desk.end(PANE, 'gone')
                self.desk.role_holds = [dict(self.HOLD)]
                asked, call = [], self.desk.call

                def confined(argv, **options):
                    asked.append(argv)
                    return call(argv, **options)

                self.desk.call = confined
                out, item = self.recover()
                self.assertBack(item, 'fenced_session_resumed' if absent else 'fenced_in_place')
                self.assertIn('freeze', item['message'])
                self.assertIn('freeze', maintenance.format_seat_recovery_report({'coordinators': out}))
                # The hold itself stays: Pod was only read, and it still refuses new implement workers.
                self.assertEqual({tuple(argv[-2:]) for argv in asked if argv[0] != 'gh'}, {('config', '--json')})
                self.assertEqual(self.desk.role_holds, [self.HOLD])
                with self.assertRaises(ready.StartReadyRefused) as refused:
                    ready._check_pod_role_holds({'role_holds': self.desk.role_holds})
                self.assertEqual(refused.exception.code, 'pod_implement_held')

    def test_a_coordinator_that_was_stopped_on_purpose_stays_away_with_and_without_the_hold(self):
        parked = (pod_reads.Wait('issue-1166', 'parked', 'later', 1),)
        for name, stop in (
                ('parked', lambda: self.desk.rows.__setitem__(0, dataclasses.replace(self.desk.rows[0], waits=parked))),
                ('on hold', lambda: self.desk.issues[1166].update(labels=[{'name': 'on-hold:owner'}])),
                ('objective closed', lambda: self.desk.rows.clear())):
            for hold in ([], [self.HOLD]):
                with self.subTest(name, hold=bool(hold)):
                    self.setUp()
                    self.restored()
                    self.desk.end(PANE, 'gone')
                    self.desk.role_holds = list(hold)
                    stop()
                    _, item = self.recover()
                    self.assertNotEqual((item or {}).get('status'), 'back')
                    self.assertEqual((self.desk.sent(), self.created(), self.desk.uses()), ([], [], []))

    def test_an_unreadable_hold_is_held_and_named(self):
        self.restored()
        self.desk.role_holds = [{'role': 'implement'}]
        _, item = self.recover()
        self.assertUntouched(item, 'pod_config_unreadable')
        self.assertTrue(item['message'])


class SharedNameWaitTests(CoordinatorDesk):
    """Dec 24, 07:16: one wait on a name that two repositories have open held 33 of 38 coordinators as `unknown_waits`."""

    def listing(self, *broken):
        """The shape of `pod status --all --json` that day: a wait names its objective, never its repository."""
        def row(name, repository, run):
            project = repository.partition('/')[2]
            return dict(objective=name, repository=repository, branch=None, run=run, pr=None, target='main', unaccepted=[],
                        worktree=str(self.home / 'worktrees' / project / name), opened='2026-12-20T00:00:00Z',
                        assignment_records=[], events=[])

        mine = dict(row('issue-1166', f'{c.GITHUB_USER}/os', RUN), worktree=str(self.worktree), target='train')
        wait = lambda name, kind, value: dict(objective=name, type=kind, value=value, at=1764900000)
        return json.dumps(dict(
            schema='pod-objectives/v1', coordinator_refusals=[],
            objectives=[mine, row('issue-7', f'{c.GITHUB_USER}/pod', 'run_000000000007'), row('issue-7', f'{c.GITHUB_USER}/theme', 'run_000000000008'),
                        row('issue-8', f'{c.GITHUB_USER}/os', 'run_000000000009'), *broken],
            waits=[wait('issue-7', 'parked', 'later'), wait('issue-8', 'issue', '#9')]))

    def test_a_wait_in_doubt_holds_its_own_name_and_no_other_coordinator(self):
        import om_resume_stopped as stopped

        unreadable = {'objective': 'issue-5', 'repository': f'{c.GITHUB_USER.lower()}--theme', 'problem': 'log_unreadable'}
        for broken in ((), (unreadable,)):
            with self.subTest(broken=len(broken)):
                self.setUp()
                rows = pod_reads.objectives(0, self.listing(*broken))
                env = types.SimpleNamespace(repo_slug=f'{c.GITHUB_USER}/os', now=1)
                states = [stopped._evaluate_waits(row, env, {9: {'state': 'OPEN'}}, {}) for row in rows if not row.problem]
                self.assertEqual(states, [('no_waits', None), ('unknown', 'unknown_waits'), ('unknown', 'unknown_waits'),
                                          ('unmet', 'wait:issue:#9')])
                self.assertEqual([row.waits for row in rows if row.problem], [None] * len(broken))
                self.restored()
                self.desk.rows[:] = rows[:1]
                self.assertBack(self.recover()[1], 'fenced_in_place')

    def test_a_whole_answer_that_cannot_be_read_still_says_nothing_about_any_wait(self):
        whole = json.loads(self.listing())
        first = whole['waits'][0]
        for change in (dict(waits=None), dict(waits=[dict(first, objective='issue-unlisted')]), dict(schema='other'),
                       dict(waits=[dict(first, repository=f'{c.GITHUB_USER}/os')]), dict(waits=[dict(first, repository=None)])):
            with self.subTest(change=list(change)), self.assertRaises(pod_reads.Problem):
                pod_reads.objectives(0, json.dumps(dict(whole, **change)))


class UnreadUsageTests(CoordinatorDesk):
    """PoD#7: a failed usage read stops no comeback. Only a fresh Antigravity start reads usage at all."""

    ROUTE = before.AntigravityCoordinatorRecoveryTests.ROUTE
    start_antigravity = before.AntigravityCoordinatorRecoveryTests.start_antigravity

    def test_a_failed_usage_read_stops_no_comeback_but_unreadable_holds_do(self):
        for code, status in (('coordinator_quota_unreadable', 'fresh'), ('pod_config_unreadable', 'held')):
            with self.subTest(code):
                self.setUp()
                self.desk.run(RUN, OLD, 4, 'tab-old:leaf-old')
                self.receipt(OLD, self.ROUTE, objective='issue-1166', run=RUN)

                def prove(_adapter, _seat, pane, **_options):
                    if pane and pane['handle'].startswith('term_new-'):
                        return {'pid': 3999, 'start_ticks': '3'}
                    raise cl._hold_seat('rebind_launch_unverified', 'No exact guarded fresh launch.')

                with (patch.object(self.desk, 'start', self.start_antigravity),
                      patch.object(cl, '_prove_agy_coordinator_process', side_effect=prove),
                      patch.object(cl, '_assess_kept_coordinator_route', side_effect=cl.Refused(code)),
                      patch.object(cl, '_preflight_coordinator_agy'),
                      patch.object(roles, '_rebind_live_process', return_value=None)):
                    item = self.recover()[1]
                self.assertEqual((item['status'], len(self.created())), (status, 1 if status == 'fresh' else 0), item)


class FourAtOnceTests(CoordinatorDesk):
    """R1.9: at most four coordinators at once, each with its own guard. One failed seat never stops the others."""

    def rows(self, count):
        self.desk.rows = [pod_reads.Row(f'issue-{n}', f'{c.GITHUB_USER}/os', worktree=f'{self.worktree}-{n}',
                                        branch=f'orca/issue-{n}', run=f'run_seat{n:04d}') for n in range(count)]

    def test_four_run_at_once_with_their_own_guards_and_a_failure_stops_none(self):
        self.rows(9)
        gate, lock, running, most, guards = threading.Barrier(4), threading.Lock(), [0], [0], set()

        def one(_adapter, guard, row, _view, item, **_options):
            with lock:
                running[0] += 1
                most[0] = max(most[0], running[0])
                guards.add(id(guard)); kept.append(guard)
            if row.objective in ('issue-0', 'issue-1', 'issue-2', 'issue-3'):
                gate.wait(timeout=5)        # Only four at the same time can pass this.
            with lock:
                running[0] -= 1
            if row.objective == 'issue-1':
                raise ValueError('broken')
            if row.objective == 'issue-2':
                raise cl.Refused('terminal_unknown')
            item.update(status='back', code='already_live', fenced=True, associated=True)
            return True

        kept, finished = [], []
        with patch.object(cl, '_recover_coordinator', one):
            out = cl.recover_restored_coordinators(self.desk, on_item=lambda item: finished.append(item['objective']))
        self.assertEqual([item['objective'] for item in out['items']], [f'issue-{n}' for n in range(9)])
        self.assertEqual([item['status'] for item in out['items']], ['back', 'held', 'held', *['back'] * 6])
        self.assertEqual((most[0], len(guards)), (4, 9))
        self.assertEqual(sorted(finished), [f'issue-{n}' for n in range(9)])
        self.assertTrue(all(isinstance(item['seconds'], float) for item in out['items']))

    def test_lost_authority_starts_no_further_coordinator(self):
        self.rows(12)
        seen = []

        def one(_adapter, _guard, row, _view, _item, **_options):
            seen.append(row.objective)
            raise om_admin.Refusal('administration_stopped', 'Stopped.')

        with patch.object(cl, '_recover_coordinator', one):
            out = cl.recover_restored_coordinators(self.desk)
        self.assertEqual(out['fenced'], 'administration_stopped')
        self.assertLessEqual(len(seen), 4)
        self.assertFalse(out['ok'])


if __name__ == '__main__':
    unittest.main()
