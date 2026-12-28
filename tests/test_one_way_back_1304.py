"""#1304: one way back for each kind of seat, taken by every pass of an Orca start and by hand. Mocked: no live Orca."""
import contextlib
import functools
import json
import os
import pathlib
import shlex
import shutil
import sys
import time
import types
import unittest
from unittest.mock import Mock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'kit/lib'), str(ROOT / 'tests')]

import support  # noqa: E402,F401  (the suite's guard comes before any kit module)
from om_admin_store import canonical  # noqa: E402
import om_coordinator_launch as coord  # noqa: E402
import om_core as c  # noqa: E402
import om_orca_maintenance as maintenance  # noqa: E402
import om_orca_restart as restart  # noqa: E402
import om_orca_resume as resume  # noqa: E402
import om_roles_thin as roles  # noqa: E402
import test_analysts_return_1304 as analysts  # noqa: E402
import test_seat_recovery_663 as before  # noqa: E402
import test_seats_return_1304 as seats  # noqa: E402
import test_coordinators_return_1304 as returning  # noqa: E402
import test_roles_thin as standing  # noqa: E402
import test_unanswered_read_1304 as unanswered  # noqa: E402
from test_seat_report import ANALYST_ROOT  # noqa: E402
from test_seats_return_1304 import LATER_START, START, asleep  # noqa: E402

SERVICE = dict(retry=True, boundary='orca.ready-resume')    # Every try after the first one, and the sweep's.
BY_HAND = dict(retry=True)


MANIFESTS = resume._manifests   # The benches replace it.


def again(out):
    """Whether the sweep would start the service once more for this result."""
    return restart._pass_result(START, out, None)[0]['again']


class RoleRunTests(before.CarriedStandingRoles1165Tests):
    """The real role route over a changing Orca with real Run bindings."""

    def one_pass(self, desk, **options):
        return self.run_desk(desk, start=START, **options)

    def test_a_role_killed_between_its_move_and_its_run_gets_the_run_back_once(self):
        """Its record already names the new tab; its mailbox Run has no holder yet."""
        for options in ({}, SERVICE, BY_HAND):
            with self.subTest(options=options):
                self.setUp()
                desk = self.desk()
                self.prior_boot(desk)
                self.sealed('term_dir-old')
                desk.before['orchestration', 'run-current'] = lambda _words: self.state.update(mode='stopped')
                stopped = self.one_pass(desk)
                self.assertEqual((stopped['status'], desk.uses()), ('fenced', []), stopped)
                self.assertEqual(self.rt.RoleRecords(self.store).get('director')['terminal'], before.DIRECTOR_HANDLE_1165)
                desk.before.clear()
                self.state['mode'] = 'normal'
                for _ in range(3):
                    out = self.one_pass(desk, **options)
                    self.assertEqual((len(desk.uses()), out['owed']), (1, []), out)
                self.assertEqual(desk.runs['run_dir']['coordinator_handle'], before.DIRECTOR_HANDLE_1165)
                self.assertEqual(self.entries()['term_dir-old']['state'], 'verified')

    def test_a_role_that_is_back_and_works_is_only_read(self):
        for options in ({}, SERVICE, BY_HAND):
            with self.subTest(options=options):
                self.setUp()
                desk = self.desk(before.DIRECTOR_HANDLE_1165)
                self.registry.register('run_dir', before.DIRECTOR_HANDLE_1165)
                self.assertEqual(self.one_pass(desk)['owed'], [])
                record = self.rt.RoleRecords(self.store).get('director')
                desk.calls.clear()
                for _ in range(3):
                    out = self.one_pass(desk, **options)
                    self.assertEqual((out['owed'], again(out)), ([], False), out)
                self.assertEqual(self.rt.RoleRecords(self.store).get('director'), record)
                self.assertFalse([words for words in desk.calls if words[1] in ('run-use', 'send', 'close', 'create')])

    def test_a_role_that_loses_its_run_in_a_later_pass_is_held(self):
        for options in (SERVICE, BY_HAND):
            with self.subTest(options=options):
                self.setUp()
                desk = self.desk(before.DIRECTOR_HANDLE_1165)
                self.registry.register('run_dir', before.DIRECTOR_HANDLE_1165)
                self.assertEqual([row['role'] for row in self.one_pass(desk)['resumed']], ['director'])
                desk.pane('term_other', '/w/elsewhere', tabId='tab-o', leafId='leaf-o', incarnationId='inc-o', ptyId='pty-o')
                desk.run('run_dir', 'term_other', 7, 'tab-o:leaf-o')
                out = self.one_pass(desk, **options)
                self.assertEqual((out['resumed'], [row['role'] for row in out['owed']]), ([], ['director']), out)
                self.assertEqual((desk.runs['run_dir']['coordinator_handle'], desk.uses()), ('term_other', []))


def starts(desk):
    """What starts, ends or closes something in a tab."""
    return [words[:2] for words in desk.calls if words[0] == 'terminal' and words[1] in ('create', 'send', 'close')]


def listing(desk, *states):
    """Orca's whole list of agents, one in each state."""
    agents = [dict(kind='terminal', hostId='local', state=state, orcaSessionId='session-' + state) for state in states if state]
    return desk.reply(agents=agents, totalCount=len(agents), truncated=False,
                      hostScope={'hostIds': ['local'], 'omittedHostIds': []})


class NoSecondStartTests(unanswered.Sweeps, unittest.TestCase):
    """The rule against doubled seats: what OS saved may be unreadable or unwritable, a role never starts twice."""

    prepare = unanswered.RoleReadTests.prepare

    def one_pass(self, store, manifests, **options):
        return resume.resume_boot_owed(store, native=self.orca, manifest_root=manifests, use_management_lock=False,
                                       start=START, **options)

    def faults(self, store):
        """Each saved file that a pass reads or writes, failing once or for the whole pass."""
        read, failures = store.state, []

        def state():
            if failures:
                raise failures.pop()
            return read()

        def once():
            failures[:] = [OSError('read_eagain')]
            return patch.object(store, 'state', state)
        yield 'receipt unreadable at first', once
        yield 'captured list unreadable', lambda: patch.object(resume, '_manifests', side_effect=OSError('read_eagain'))
        yield 'captured list not writable', lambda: patch.object(resume, 'save', side_effect=OSError('full disk'))

    def test_a_saved_file_that_fails_costs_a_role_that_is_gone_no_start_and_gives_it_no_second_one(self):
        for role, project in seats.OneRouteTests.SEATS:
            for number in range(3):
                store, manifests, orca = self.prepare(role, project, 'tab asleep')
                before.CarriedStandingRoles1165Tests.sealed(types.SimpleNamespace(resume=resume, manifests=manifests),
                                                            orca.record['terminal'])
                name, fault = list(self.faults(store))[number]
                with self.subTest(name, role=role):
                    with fault():       # However long it lasts: this very try starts the role.
                        out = self.one_pass(store, manifests, retry=True)
                        self.assertEqual(len(orca.live), 1)
                        if name == 'captured list unreadable':      # Named, and no reason to try again.
                            row = restart._pass_result(START, out, None)[0]
                            self.assertEqual((row['errors'], row['again']), (['manifest_reconcile: OSError'], False))
                    for _ in range(2):
                        out = self.one_pass(store, manifests, retry=True)
                    self.assertEqual(([words[1] for words in starts(orca)].count('create'), len(orca.live)), (1, 1))
                    self.assertEqual((len(out['resumed']), out['owed']), (1, []), out)

    def test_a_saved_file_that_fails_never_leads_to_a_second_start_of_a_role(self):
        for role, project in seats.OneRouteTests.SEATS:
            for proved in (True, False):
                for number in range(3):
                    store, manifests, orca = self.prepare(role, project, 'back already')
                    before.CarriedStandingRoles1165Tests.sealed(types.SimpleNamespace(resume=resume, manifests=manifests),
                                                                orca.record['terminal'])
                    if not proved:      # It runs, but its Run is held by another tab.
                        orca.pane('term_other', '/w/elsewhere', tabId='tab-o', leafId='leaf-o', incarnationId='inc-o',
                                  ptyId='pty-o')
                        orca.run(orca.record['run'], 'term_other', 7, 'tab-o:leaf-o')
                    name, fault = list(self.faults(store))[number]
                    with self.subTest(name, role=role, proved=proved):
                        orca.calls.clear()
                        with fault():
                            self.one_pass(store, manifests, retry=True)
                        for _ in range(2):
                            out = self.one_pass(store, manifests, retry=True)
                        self.assertEqual((starts(orca), len(orca.live)), ([], 1))
                        self.assertEqual((len(out['resumed']), len(out['owed'])), (int(proved), int(not proved)), out)


class UnreadableOrcaTests(unittest.TestCase):
    """Orca's own live lists decide where a seat may start. Unreadable or incomplete, nothing starts, ends or closes."""

    FAULTS = (('terminal', 'list', 'no answer'), ('terminal', 'list', 'incomplete'), ('agent', 'list', 'no answer'),
              ('agent', 'list', 'incomplete'))

    @staticmethod
    @contextlib.contextmanager
    def fault(desk, first, second, kind):
        plain = desk.orca

        def orca(*words, write=False, **options):
            if words[:2] != (first, second):
                return plain(*words, write=write, **options)
            if kind == 'no answer':
                return unanswered.pod.parse_orca(None, b'', b'TimeoutExpired')
            reply = plain(*words, write=write, **options)
            reply['result'].update(truncated=True)
            return reply
        with patch.object(desk, 'orca', orca):
            yield

    @staticmethod
    def role():
        bench = NoSecondStartTests()
        store, manifests, orca = bench.prepare('lead', 'pod', 'tab asleep')
        return bench, orca, lambda: bench.one_pass(store, manifests, retry=True)

    @staticmethod
    def analyst():
        bench = analysts.AnalystDesk()
        bench.setUp()
        asleep(bench.desk.panes['term_lab'])
        return bench, bench.desk, lambda: {'status': 'completed', 'analysts': bench.base.recover()}

    @staticmethod
    def coordinator():
        bench = returning.OwnSleepingTabTests()
        bench.setUp()
        bench.asleep()
        return bench, bench.desk, lambda: {'status': 'completed', 'coordinators': bench.recover()[0]}

    def test_a_pass_that_could_not_look_at_the_analysts_is_not_the_last_one(self):
        bench = NoSecondStartTests()
        self.addCleanup(bench.doCleanups)
        store, manifests, _ = bench.prepare('lead', 'pod', 'back already')
        unread = {'ok': False, 'items': [], 'errors': [{'code': 'terminal_list_incomplete', 'detail': 'No answer.'}]}
        with patch.object(coord, 'relink_restored_analysts', return_value=unread):
            self.assertTrue(again(bench.one_pass(store, manifests, retry=True)))
        self.assertFalse(again(bench.one_pass(store, manifests, retry=True)))

    def test_no_state_of_a_seat_lets_the_recovery_touch_a_tab_without_the_whole_list_of_agents(self):
        """Review a1.1 to a1.3: also a seat without a sleeping tab, and one that is back with an old tab beside it."""
        def role(state):
            bench = unanswered.RoleReadTests()
            store, manifests, desk = bench.prepare('lead', 'pod', state)
            desk.calls.clear()
            return bench, desk, lambda: resume.resume_boot_owed(
                store, native=desk, manifest_root=manifests, use_management_lock=False, start=START, retry=True)

        def coordinator(state):
            bench = unanswered.CoordinatorReadTests()
            _, _, desk = bench.prepare(state)
            return bench, desk, bench.recover

        def beside_a_live_one(_state):
            bench = returning.OwnSleepingTabTests()
            bench.setUp()
            bench.restored()
            bench.recover()
            bench.beside('term_again-1')
            bench.desk.conversations['tab-term_again-1:leaf-term_again-1'] = returning.SESSION
            bench.desk.before['agent', 'list'] = lambda _: listing(bench.desk, 'working', 'sleeping')
            bench.desk.calls.clear()
            return bench, bench.desk, bench.recover

        def analyst(state):
            bench = analysts.AnalystDesk()
            bench.setUp()
            fenced = state == 'placeholder'
            process = dict(pid=4321, start_ticks='44')
            for name, answer in (('_pane_turn_idle', True), ('_retained_session_file', '/saved')):
                bench.enterContext(patch.object(roles, name, return_value=answer))
            for name in ('require_empty_composer', '_rebind_live_process'):
                bench.enterContext(patch.object(roles, name, return_value=None))
            bench.enterContext(patch.object(coord, '_analyst_provider', return_value=(process, bench.session, fenced)))
            bench.enterContext(patch.object(coord, 'stopped_analyst_twins', return_value=[]))
            bench.desk.before['terminal', 'send'] = lambda _: bench.desk.reply(send={})
            if fenced:      # It runs with them, and its tab from before the restart sleeps under another handle.
                own = {key: bench.rec['terminal'][key] for key in ('worktreeId', 'tabId', 'leafId')}
                del bench.desk.panes['term_lab']
                bench.desk.pane('term_live', ANALYST_ROOT, worktreeId=own['worktreeId'], tabId='tab-new', leafId='leaf-new',
                                incarnationId='inc-new')
                bench.desk.run('run_lab', 'term_live', 1, 'tab-new:leaf-new')
                bench.base.registry.register('run_lab', 'term_live')
                bench.desk.pane('term_rekeyed', ANALYST_ROOT, **own, connected=False, incarnationId=None, ptyId=None,
                                verdict='exited', writable=False)
            return bench, bench.desk, bench.base.recover

        cases = [(role, state) for state in unanswered.RoleReadTests.STATES] + [
            (coordinator, state) for state in unanswered.CoordinatorReadTests.STATES] + [
            (beside_a_live_one, 'old tab'), (analyst, 'without its settings'), (analyst, 'placeholder')]
        for seat, state in cases:
            for kind in ('no answer', 'incomplete'):
                with self.subTest(seat.__name__, state=state, kind=kind):
                    bench, desk, recover = seat(state)
                    try:
                        with self.fault(desk, 'agent', 'list', kind):
                            recover()
                        self.assertEqual(starts(desk), [])
                        out = recover()
                        self.assertEqual(starts(desk) == [], state == 'back already', out)      # So it had something to do.
                    finally:
                        bench.doCleanups()

    def test_nothing_starts_until_orca_answers_with_its_whole_list(self):
        for *command, kind in self.FAULTS:
            for seat in (self.role, self.analyst, self.coordinator):
                bench, desk, recover = seat()
                with self.subTest(seat.__name__, command=' '.join(command), kind=kind):
                    try:
                        with self.fault(desk, *command, kind):
                            out = recover()
                        items = resume.recovery_items(resume.receipt_summary(out))
                        self.assertEqual(starts(desk), [])
                        self.assertNotIn('back', [item['status'] for item in items])
                        if items:
                            self.assertTrue(again(out), out)
                        else:           # No Analyst was looked at. The test below shows what the whole pass makes of that.
                            self.assertEqual([error['code'] for error in out['analysts']['errors']], ['terminal_list_incomplete'])
                        items = resume.recovery_items(resume.receipt_summary(recover()))
                        self.assertEqual([item['status'] for item in items], ['back'], items)
                        for _ in range(2):      # It is back: no later pass starts it again.
                            items = resume.recovery_items(resume.receipt_summary(recover()))
                            self.assertEqual([item['status'] for item in items], ['back'], items)
                        self.assertEqual([words[1] for words in starts(desk)].count('create'), 1)
                    finally:
                        bench.doCleanups()


class UnreadableCaptureTests(returning.SleepingTabCase):
    """A corrupt captured file: it is kept and named once. Only a seat that has nothing else to be known by is held."""

    def corrupt(self, manifests):
        before.CarriedStandingRoles1165Tests.sealed(types.SimpleNamespace(resume=resume, manifests=manifests), 'term_old')
        path = next(manifests.glob('*.json'))
        path.write_bytes(path.read_bytes()[:-9])
        return path

    def test_a_role_comes_back_and_the_file_stays_as_it_is_and_is_named_once(self):
        for role, project in seats.OneRouteTests.SEATS:
            with self.subTest(role=role):
                bench = NoSecondStartTests()
                with contextlib.closing(types.SimpleNamespace(close=bench.doCleanups)), patch.object(resume, '_manifests', MANIFESTS):
                    store, manifests, orca = bench.prepare(role, project, 'tab asleep')
                    path = self.corrupt(manifests)
                    raw, stamp = path.read_bytes(), path.stat().st_mtime_ns
                    out = bench.one_pass(store, manifests, retry=True)
                    self.assertEqual((len(out['resumed']), out['owed'], len(orca.live)), (1, [], 1), out)
                    row = restart._pass_result(START, out, None)[0]
                    self.assertEqual((len(row['errors']), row['again']), (1, False), row)
                    self.assertIn('manifest_reconcile', row['errors'][0])
                    self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns, len(list(manifests.glob('*.json')))),
                                     (raw, stamp, 1))

    def test_a_coordinator_known_only_by_that_file_is_held_and_one_with_its_own_receipt_comes_back(self):
        for own in (True, False):
            with self.subTest(own_receipt=own):
                self.setUp()
                self.asleep()
                if not own:
                    self.receipt(returning.OLD, provider_session=None, objective='issue-1166', run=returning.RUN)
                self.desk.calls.clear()
                with patch.object(resume, '_manifests', side_effect=ValueError('corrupt')):
                    item = self.recover()[1]
                self.assertEqual(item['status'], 'back' if own else 'held', item)
                if not own:
                    self.assertEqual((starts(self.desk), self.desk.uses()), ([], []))


class HandStartTests(returning.SleepingTabCase):
    """`resume` by hand beside a sleeping coordinator, while Orca cannot list the tabs or the agents."""

    def test_it_starts_nothing_beside_what_it_cannot_see(self):
        for *command, kind in UnreadableOrcaTests.FAULTS:
            with self.subTest(command=' '.join(command), kind=kind):
                self.setUp()
                self.asleep()
                with UnreadableOrcaTests.fault(self.desk, *command, kind), self.assertRaises(coord.Refused) as held:
                    coord._refuse_beside_sleeping_coordinator(self.worktree, run_id=returning.RUN, run_holder=returning.OLD,
                                                              native=self.desk)
                self.assertEqual(held.exception.code, 'terminal_list_incomplete')


class ExitOnceTests(seats.OneRouteTests):
    """A screen, or Orca itself, opened a role again without our settings after this start had brought it back."""

    def back(self, role, project):
        """The first pass of this Orca start: the role comes back with its settings."""
        self.bench(role, project)
        self.sent, self.idle, self.typed, self.leaves, self.killed = [], True, False, True, False
        self.agent, self.fenced = 100, True
        self.own.update(connected=True, writable=True, verdict='live', incarnationId='inc-2', ptyId='pty-2',
                        agentIdentity='claude')

        def reconcile(_records, _adapter, row, *_args, **_options):
            if self.agent and self.fenced:
                return dict(ok=True, code='reconciled_live', outcome='completed', record=row, **self.proof())
            return dict(ok=False, code='rebind_launch_unverified', outcome='held', message='', record=row)

        def send(words):
            if self.killed:
                raise KeyboardInterrupt
            self.sent.append(words[words.index('--text') + 1])
            if self.leaves:
                self.gone()
            return self.orca.reply(send={})

        def start(*_args, **_options):
            self.started.append(self.agent)
            self.orca.panes['term_new'] = self.own
            self.agent, self.fenced = self.agent_after, True
            return self.records.get(role, project)

        def composer(*_args, **_options):
            if self.typed:
                raise roles.RoleProblem('held', 'unsent_composer_text', 'Typed text.')

        process = lambda pid=None, **_: (dict(pid=self.agent, start_ticks='1')  # noqa: E731
                                         if self.agent and pid in (None, self.agent) else None)
        for name, fake in dict(
                _reconcile_reopened=reconcile, _launch_role=start, require_empty_composer=composer,
                require_exit_session=lambda *_a, **_k: None, _pane_turn_idle=lambda *_a, **_k: self.idle,
                _fence_pane=lambda *_a, **_k: dict(self.own) if 'term_new' in self.orca.panes else None,
                _reopened_provider=lambda *_a, **_k: (process(), ['claude', '--resume', self.record['provider_session']]),
                _rebind_live_process=process, _prove_session_absent=lambda *_a, **_k: not self.agent,
                _standing_launch_drifted=lambda *_a, **_k: not self.fenced,
                standing_role_readback=lambda *_a, **_k: self.proof(),
                recovered_role_proof=lambda *_a, **_k: self.proof()).items():
            self.enterContext(patch.object(roles, name, fake))
        self.orca.before['terminal', 'send'] = send
        out = self.whole_pass()
        self.assertEqual(([row['role'] for row in out['resumed']], out['owed'], self.sent), ([role], [], []), out)

    def proof(self):
        return {'fenced': self.fenced, 'associated': True, **({} if self.fenced else {'unproved': {
            'code': 'rebind_launch_unverified', 'message': 'It runs without its launch settings.'}})}

    def gone(self):
        self.agent = None
        self.orca.panes.pop('term_new', None)

    def opened(self, pid):
        """Someone opened its conversation again, without our settings."""
        self.agent, self.fenced, self.agent_after = pid, False, pid + 1
        self.orca.panes['term_new'] = self.own

    def codes(self, out):
        return [row['code'] for row in out['owed']]

    def test_it_is_not_ended_while_orca_cannot_name_its_agents_and_that_costs_no_exit(self):
        for role, project in self.SEATS:
            for kind in ('no answer', 'incomplete'):
                with self.subTest(role=role, kind=kind):
                    self.back(role, project)
                    self.enterContext(patch.object(resume, 'check_no_restored_role_session', seats.SESSION_CHECK))
                    # Orca lists the role itself while it runs. That is no other session beside it.
                    self.orca.before['agent', 'list'] = lambda _: listing(self.orca, 'working' if self.agent else None)
                    self.opened(200)
                    with UnreadableOrcaTests.fault(self.orca, 'agent', 'list', kind):
                        out = self.whole_pass(**SERVICE)
                    self.assertEqual((self.sent, again(out)), ([], True), out)
                    self.assertIsNone(self.records.get(role, project).get('exit_start'))
                    out = self.whole_pass(**SERVICE)
                    self.assertEqual((self.sent, out['owed']), (['/exit'], []), out)

    def test_a_later_pass_ends_it_once_and_starts_it_with_its_settings(self):
        for role, project in self.SEATS:
            with self.subTest(role=role):
                self.back(role, project)
                record = self.records.get(role, project)
                self.opened(200)
                out = self.whole_pass(**SERVICE)
                self.assertEqual((self.sent, len(self.started), out['owed']), (['/exit'], 1, []), out)
                saved = self.records.get(role, project)
                self.assertEqual([saved[key] for key in ('provider_session', 'run')],
                                 [record[key] for key in ('provider_session', 'run')])

    def test_a_second_time_in_the_same_orca_start_needs_a_person(self):
        for role, project in self.SEATS:
            with self.subTest(role=role):
                self.back(role, project)
                self.opened(200)
                self.whole_pass(**SERVICE)
                self.opened(300)
                for _ in range(3):
                    out = self.whole_pass(**SERVICE)
                    self.assertEqual((self.sent, self.codes(out), again(out)),
                                     (['/exit'], ['rebind_launch_unverified'], False), out)
                self.assertIn('resume-owed apply', out['owed'][0]['command'] + out['owed'][0]['message'])
                out = self.whole_pass(**BY_HAND)
                self.assertEqual((self.sent, len(self.started), out['owed']), (['/exit'] * 2, 2, []), out)

    def test_a_new_orca_start_may_end_it_once_again(self):
        self.back('director', None)
        self.opened(200)
        self.whole_pass(**SERVICE)
        self.opened(300)
        with patch.object(seats, 'START', LATER_START):
            out = self.whole_pass()
        self.assertEqual((self.sent, len(self.started), out['owed']), (['/exit'] * 2, 2, []), out)

    def test_a_start_just_typed_says_so_and_waits_for_its_proof(self):
        """Its first readback came before Claude had opened, and the report sent the reader to a second bring-back."""
        self.back('director', None)
        self.opened(200)
        shell = dict(pid=1, session=1, start_ticks='1')

        def ends():
            self.agent = None
            self.own.update(agentIdentity=None)
        self.gone = ends        # /exit ends Claude; its tab stays as a shell.
        early = roles._rebind_hold('pane_unverified', 'Orca did not prove the exact live pane.')
        with (patch.object(roles, 'require_idle_shell', return_value=shell),
              patch.object(roles, '_is_trusted_shell', return_value=True),
              patch.object(roles, '_read_bounded_nul_words', return_value=[]),
              patch.object(roles, '_finish_role_fence', side_effect=early)):
            for passes in (1, 2):
                out = self.whole_pass(**SERVICE)
                owed = out['owed'][0]
                self.assertEqual((owed['code'], again(out), len(self.sent)), ('rebind_pane_unverified', True, 2), out)
                self.assertIn('It was started', owed['message'])
                self.assertNotIn('bring-back', owed['command'])
            late = time.time() + roles.ROLE_START_SECONDS + 1
            with patch.object(roles.time, 'time', return_value=late):
                self.assertFalse(again(self.whole_pass(**SERVICE)))

    def test_a_claude_ended_from_outside_is_started_again_in_its_tab(self):
        """Dec 25, 22:00: the lead ended the Director's Claude, and its tab showed the prompt."""
        for role, project in self.SEATS:
            with self.subTest(role=role):
                self.back(role, project)
                self.agent, self.fenced = None, False
                self.own.update(agentIdentity=None)
                record, shell = self.records.get(role, project), dict(pid=1, session=1, start_ticks='1')
                self.leaves = False
                with (patch.object(roles, 'require_idle_shell', return_value=shell),
                      patch.object(roles, '_is_trusted_shell', return_value=True),
                      patch.object(roles, '_read_bounded_nul_words', return_value=[]),
                      patch.object(roles, '_finish_role_fence', side_effect=roles._rebind_hold('pane_unverified', ''))):
                    out = self.whole_pass(**SERVICE)
                self.assertEqual((len(self.sent), self.started, again(out)), (1, [], True), out)
                self.assertTrue(self.sent[0].startswith('exec ') and record['provider_session'] in self.sent[0], self.sent)
                self.assertIsNone(self.records.get(role, project).get('exit_start'))    # It got no /exit.

    def test_an_unreadable_mark_or_an_unknown_start_ends_nothing(self):
        for mark, start in ((7, START), ({'x': 1}, START), (None, None)):
            with self.subTest(mark=mark, start=start):
                self.back('director', None)
                self.opened(200)
                if mark is not None:
                    self.records.change('director', None, lambda row, mark=mark: row.update(exit_start=mark))
                with patch.object(seats, 'START', start):
                    out = self.whole_pass(**SERVICE)
                self.assertEqual((self.sent, self.started, self.codes(out)), ([], [], ['rebind_launch_unverified']), out)

    def test_killed_before_the_send_it_is_never_sent_twice_and_named_after_ten_tries(self):
        """The record cannot show whether /exit was sent, so this looks like a role that is just leaving."""
        for role, project in self.SEATS:
            with self.subTest(role=role):
                self.back(role, project)
                self.opened(200)
                self.killed = True
                with self.assertRaises(KeyboardInterrupt):
                    self.whole_pass(**SERVICE)
                saved = self.records.get(role, project)
                self.assertEqual((saved['pending']['stage'], saved['exit_start']), ('exiting', START))
                self.killed = False
                waits = [again(self.whole_pass(**SERVICE)) for _ in range(restart.TRIES + 1)]
                self.assertEqual((waits[0], waits[-1], sorted(waits, reverse=True)), (True, False, waits))
                out = self.whole_pass(**SERVICE)
                self.assertEqual((self.sent, self.started, self.codes(out), again(out)),
                                 ([], [], ['unfenced_exit_pending'], False), out)
                self.assertIn('resume-owed apply', out['owed'][0]['command'] + out['owed'][0]['message'])
                self.gone()     # It left after all: the next pass still starts it.
                self.agent_after = 201
                self.assertEqual((self.whole_pass(**SERVICE)['owed'], len(self.started)), ([], 1))

    def test_a_busy_role_or_typed_text_keeps_its_one_time(self):
        for name, value, code in (('idle', False, 'seat_mid_turn'), ('typed', True, 'unsent_composer_text')):
            with self.subTest(name):
                self.back('lead', 'pod')
                self.opened(200)
                setattr(self, name, value)
                for _ in range(2):
                    out = self.whole_pass(**SERVICE)
                    self.assertEqual((self.sent, self.codes(out), again(out)), ([], [code], True), out)
                self.assertIsNone(self.records.get('lead', 'pod').get('exit_start'))
                setattr(self, name, not value)
                self.assertEqual((self.whole_pass(**SERVICE)['owed'], self.sent), ([], ['/exit']))


class HandCallerTests(analysts.AnalystDesk):
    """The three commands that bring one Analyst back by hand take the route of the service."""

    def setUp(self):
        super().setUp()     # No hand caller names a process list, and the machine's real one is nobody's fixture.
        self.enterContext(patch.object(coord, 'relink_restored_analysts',
                                       functools.partial(coord.relink_restored_analysts, proc=self.base.proc)))

    def moved(self):
        """The Analyst is back with its settings, and Orca then gave its tab a new handle."""
        asleep(self.desk.panes['term_lab'])
        self.assertBack(self.recover())
        pane = self.desk.panes.pop('term_new')
        self.desk.panes['term_moved'] = dict(pane, handle='term_moved', incarnationId='inc-moved')
        self.desk.run('run_lab', None, 2)
        self.desk.calls.clear()
        self.rec = json.loads(next(self.attempt.parent.glob('*.analyst')).read_text())

    def effects(self):
        return [words[1] for words in self.desk.calls if words[1] in ('create', 'close', 'send') and words[0] == 'terminal']

    def by_hand(self, **options):
        out = coord._try_auto_relink_analyst(self.desk, self.rec['workspace_instance_id'], **options)
        return ((out or {}).get('items') or [{}])[0]

    def resume(self):
        """`start --role analyst --resume`: the one that may also start it."""
        shown = lambda terminal: (json.loads(next(self.attempt.parent.glob('*.analyst')).read_text()), {  # noqa: E731
            'workspace_selector': self.rec['workspace_selector'], 'binding': coord.analyst_terminal_binding(terminal)})
        with patch.object(coord, '_validate_analysts_root_dir', return_value=pathlib.Path(ANALYST_ROOT)), \
                patch.object(coord, 'analyst_folder_placement', return_value=self.base.fp), \
                patch.object(coord, '_local_call', side_effect=lambda _native, *words, **_: self.desk.orca(*words)['result']), \
                patch.object(coord, 'read_folder_analyst_seat', side_effect=shown):
            return coord._resume_live_analyst_pane(
                'id:' + self.rec['workspace_id'], self.rec['route'], repo='pod', task='topic',
                scope=self.rec.get('analyst_scope', coord.DEFAULT_ANALYST_SCOPE), native=self.desk)

    def test_claude_page_title_only_below_an_empty_box(self):
        pane = dict(handle='term_lab', agentIdentity='claude')
        rule = '─' * 40
        prefix = '⏵⏵ bypass permissions on (shift+tab to cycle) · ⧉ '
        title = prefix + 'Notes · 第一页 (draft)'

        def gap(*lines, footer=title, **extra):
            return roles.composer_gap(dict(handle='term_lab', source='screen', limited=False, truncated=False,
                                           tail=[rule, *lines, rule, footer], **extra), pane)

        self.assertIsNone(gap('❯'))
        self.assertIsNone(gap('❯', footer=prefix + 'x' * 8000))
        for lines in [('❯ draft',), ('❯ ' + title,), ('❯', title), ('❯ one', 'two')]:
            self.assertEqual(gap(*lines), 'unsent_composer_text')
        for footer in (title[3:], '⧉ Notes', prefix, title + '\nmore'):
            self.assertIsNotNone(gap('❯', footer=footer))
        self.assertIsNotNone(gap('❯', tailRows=[{}, {}, {}, {'wrapped': True}]))
        self.assertIsNotNone(gap('❯', draft=title))

    def test_unreadable_processes_hold_before_exit_or_close_and_name_the_next_step(self):
        for sleeping in (True, False):
            with self.subTest(sleeping=sleeping):
                self.setUp()
                (self.attempt.parent / 'seat.lock').touch(mode=0o600)
                if sleeping:
                    asleep(self.desk.panes['term_lab'])
                for pid, name in ((301, 'systemd'), (302, '(sd-pam)'), (303, 'sshd-session')):
                    path = self.alive(pid, name)
                    (path / 'comm').write_text(name + '\n')
                    (path / 'fd').touch()   # cannot enumerate this process's descriptors
                with (patch.object(coord, '_analyst_provider', return_value=(self.process, self.session, False)),
                      patch.object(roles, '_pane_turn_idle', return_value=True), patch.object(roles, 'require_empty_composer'),
                      self.assertRaises(coord.Refused) as refused):
                    self.resume()
                self.assertEqual(refused.exception.code, 'analyst_session_live')
                for word in ('systemd', '(sd-pam)', 'sshd-session', '303', 'end the SSH login', 'repeat'):
                    self.assertIn(word, refused.exception.detail)
                self.assertEqual(self.effects(), [])
                self.assertFalse(self.attempt.exists())

    def test_owner_check_also_runs_inside_the_new_tab(self):
        asleep(self.desk.panes['term_lab'])

        def start(words):
            path = self.alive(304, 'sshd-session')
            (path / 'comm').write_text('sshd-session')
            (path / 'fd').touch()
            return self.create(words)

        self.desk.before['terminal', 'create'] = start
        item = self.recover()
        self.assertEqual(item['code'], 'analyst_session_live')
        self.assertIn('sshd-session', item['message'])
        self.assertIn('end the SSH login', item['message'])
        self.assertEqual(json.loads(self.attempt.read_bytes())['stage'], 'launching')

    def test_resume_keeps_the_real_composer_refusal(self):
        (self.attempt.parent / 'seat.lock').touch(mode=0o600)
        with (patch.object(coord, '_analyst_provider', return_value=(self.process, self.session, False)),
              patch.object(roles, '_pane_turn_idle', return_value=True),
              patch.object(roles, 'require_empty_composer', side_effect=roles.RoleProblem(
                  'held', 'unsent_composer_text', 'The pane has a draft.')), self.assertRaises(coord.Refused) as refused):
            self.resume()
        self.assertEqual(refused.exception.code, 'unsent_composer_text')
        self.assertIn('The pane has a draft.', refused.exception.detail)
        self.assertIn('repeat', refused.exception.detail)
        self.assertFalse(self.effects())

    def test_hand_resume_explains_busy_then_pending_and_rechecks_a_failed_child(self):
        (self.attempt.parent / 'seat.lock').touch(mode=0o600)
        self.desk.panes['term_lab']['agentWait'] = {'state': 'working'}
        with (patch.object(coord, '_analyst_provider', return_value=(self.process, self.session, False)),
              self.assertRaises(coord.Refused) as busy):
            self.resume()
        self.assertEqual(busy.exception.code, 'seat_mid_turn')
        self.assertIn('when the turn ends', busy.exception.detail)
        self.assertFalse(self.effects())

        def created(words):
            if blocked:
                path = self.alive(305, 'sshd-session')
                (path / 'comm').write_text('sshd-session')
                (path / 'fd').touch()
            return self.desk.reply(terminal=dict(handle='term_new'))

        for blocked in (False, True):
            with self.subTest(blocked=blocked):
                self.setUp()
                (self.attempt.parent / 'seat.lock').touch(mode=0o600)
                asleep(self.desk.panes['term_lab'])
                self.desk.before['terminal', 'create'] = created
                with self.assertRaises(coord.Refused) as held:
                    self.resume()
                self.assertEqual(held.exception.code, 'analyst_session_live' if blocked else 'analyst_attempt_pending')
                self.assertIn('sshd-session' if blocked else 'start or exit', held.exception.detail)
                self.assertIn('repeat the command', held.exception.detail)
                self.assertEqual(self.effects(), ['close', 'create'])

    def test_resume_waits_for_late_exit_without_second_exit_or_second_session(self):
        (self.attempt.parent / 'seat.lock').touch(mode=0o600)
        old_proc = dict(pid=4321, start_ticks='1111')
        old_path = self.alive(4321, 'claude', ticks='1111')
        (old_path / 'fd').mkdir(exist_ok=True)
        self.rec['process'] = old_proc
        self.base.path.write_text(json.dumps(self.rec))
        now = [100.0]
        sleeps, exit_sends, exec_sends = [], [], []

        def fake_sleep(dt):
            sleeps.append(dt)
            now[0] += dt
            if len(sleeps) == 1:
                shutil.rmtree(old_path, ignore_errors=True)
                self.desk.panes['term_lab']['agentIdentity'] = 'shell'

        def send(words):
            text = words[words.index('--text') + 1]
            if text == '/exit':
                exit_sends.append(words)
                return self.desk.reply(send={})
            if text.startswith('exec '):
                exec_sends.append(words)
                command = shlex.split(text[5:])
                pane = self.desk.panes['term_lab']
                with coord._analyst_workspace_lock(self.rec['workspace_id']) as fd:
                    topic, session, projection = coord._consume_analyst_fence(
                        fd, coord._read_analyst_attempt(fd), command[command.index('--launch-ticket') + 1],
                        self.base.fp, coord.analyst_terminal_binding(pane), self.process, self.rec['route'],
                        self.rec['dispatcher_role'], self.rec.get('analyst_scope', coord.DEFAULT_ANALYST_SCOPE),
                        self.base.root)
                self.argv[:] = coord._claude_seat_argv('claude', 'analyst', self.rec['route'], 'pod',
                                                       projection, session, topic=topic, resume=True)
                pane['agentIdentity'] = 'claude'
                return self.desk.reply(send={})
            raise AssertionError(f'Unexpected terminal send: {words}')

        def reopened(*_args, **_kwargs):
            if old_path.exists():
                return old_proc, ['/usr/bin/claude', '--resume', self.session]
            return self.process, self.argv

        self.desk.before['terminal', 'send'] = send
        with (patch.object(coord.time, 'monotonic', side_effect=lambda: now[0]),
              patch.object(coord.time, 'sleep', side_effect=fake_sleep),
              patch.object(roles, '_reopened_provider', side_effect=reopened),
              patch.object(roles, '_pane_turn_idle', return_value=True),
              patch.object(roles, 'require_empty_composer'),
              patch.object(roles, 'require_idle_shell'),
              patch.object(coord, '_analyst_current_session_matches', return_value=True)):
            out = self.resume()

        self.assertEqual(out, {'terminal': 'term_lab', 'workspace': 'id:' + self.rec['workspace_id'],
                               'confirmed': True, 'relinked': False})
        self.assertEqual(len(exit_sends), 1)
        self.assertEqual(len(exec_sends), 1)
        self.assertEqual(self.words('terminal', 'create'), [])
        self.assertGreaterEqual(len(sleeps), 1)

    def test_resume_retries_transient_terminal_list_incomplete_in_one_run(self):
        self.moved()
        now = [100.0]
        sleeps = []

        def fake_sleep(dt):
            sleeps.append(dt)
            now[0] += dt

        def flaky_list(_words):
            self.desk.before.pop(('terminal', 'list'), None)
            return self.desk.reply(terminals=[], truncated=True, totalCount=1,
                                   hostScope={'hostIds': ['local'], 'omittedHostIds': []})

        self.desk.before['terminal', 'list'] = flaky_list
        with (patch.object(coord.time, 'monotonic', side_effect=lambda: now[0]),
              patch.object(coord.time, 'sleep', side_effect=fake_sleep),
              patch.object(coord, '_analyst_current_session_matches', return_value=True)):
            out = self.resume()

        self.assertTrue(out['confirmed'])
        self.assertEqual(out['terminal'], 'term_moved')
        self.assertEqual(self.effects(), [])
        self.assertGreaterEqual(len(sleeps), 1)

    def test_resume_reports_real_start_failure_without_starting_second_session(self):
        (self.attempt.parent / 'seat.lock').touch(mode=0o600)
        asleep(self.desk.panes['term_lab'])
        self.desk.before['terminal', 'create'] = lambda _words: self.desk.reply(terminal=dict(handle='term_new'))
        now = [100.0]
        sleeps = []

        def fake_sleep(dt):
            sleeps.append(dt)
            now[0] += dt

        with (patch.object(coord.time, 'monotonic', side_effect=lambda: now[0]),
              patch.object(coord.time, 'sleep', side_effect=fake_sleep),
              self.assertRaises(coord.Refused) as held):
            self.resume()

        self.assertEqual(held.exception.code, 'analyst_attempt_pending')
        self.assertIn('start or exit', held.exception.detail)
        self.assertIn('repeat the command', held.exception.detail)
        self.assertEqual(len(self.words('terminal', 'create')), 1)
        self.assertEqual(self.words('terminal', 'send'), [])
        self.assertEqual(sleeps, [])

        # A non-waiting refusal (e.g. busy turn or hand-started leftover) fails immediately without sleeping.
        self.setUp()
        (self.attempt.parent / 'seat.lock').touch(mode=0o600)
        self.desk.panes['term_lab']['agentWait'] = {'state': 'working'}
        sleeps.clear()
        with (patch.object(coord.time, 'monotonic', side_effect=lambda: now[0]),
              patch.object(coord.time, 'sleep', side_effect=fake_sleep),
              patch.object(coord, '_analyst_provider', return_value=(self.process, self.session, False)),
              self.assertRaises(coord.Refused) as busy):
            self.resume()
        self.assertEqual(busy.exception.code, 'seat_mid_turn')
        self.assertEqual(sleeps, [])

        # An exiting session that never finishes within the fixed wait stops after 15s without a second /exit.
        self.setUp()
        (self.attempt.parent / 'seat.lock').touch(mode=0o600)
        stuck_proc = dict(pid=4322, start_ticks='2222')
        stuck_path = self.alive(4322, 'claude', ticks='2222')
        (stuck_path / 'fd').mkdir(exist_ok=True)
        self.rec['process'] = stuck_proc
        self.base.path.write_text(json.dumps(self.rec))
        sleeps.clear()
        exit_sends = []
        self.desk.before['terminal', 'send'] = lambda words: (exit_sends.append(words), self.desk.reply(send={}))[1]
        with (patch.object(coord.time, 'monotonic', side_effect=lambda: now[0]),
              patch.object(coord.time, 'sleep', side_effect=fake_sleep),
              patch.object(roles, '_reopened_provider', return_value=(stuck_proc, ['/usr/bin/claude', '--resume', self.session])),
              patch.object(roles, '_pane_turn_idle', return_value=True),
              patch.object(roles, 'require_empty_composer'),
              self.assertRaises(coord.Refused) as timed_out):
            self.resume()
        self.assertEqual(timed_out.exception.code, 'analyst_attempt_pending')
        self.assertEqual(len(exit_sends), 1)
        self.assertEqual(self.words('terminal', 'create'), [])
        self.assertGreaterEqual(sum(sleeps), 15.0)

    def test_close_identifies_a_sleeping_spare_before_any_effect(self):
        (self.attempt.parent / 'seat.lock').touch(mode=0o600)
        asleep(self.desk.pane('term_sleeping', ANALYST_ROOT, worktreeId=self.rec['workspace_id'],
                              tabId='extra', leafId='shell', title='zsh'))
        self.desk.before['worktree', 'list'] = lambda _: self.desk.reply(
            worktrees=[dict(id=self.rec['workspace_id'])], totalCount=1, truncated=False,
            hostScope=dict(hostIds=['local'], omittedHostIds=[]))
        drop = Mock()
        with (patch.object(coord, '_verified_director_caller'),
              patch.object(coord, '_validate_analysts_root_dir', return_value=pathlib.Path(ANALYST_ROOT)),
              patch.object(coord, 'verify_analysts_project', return_value=dict(repo_id=self.rec['analysts_project_id'])),
              patch.object(coord, 'analyst_folder_placement', return_value=self.base.fp),
              self.assertRaises(coord.Refused) as held):
            coord.close_analyst(self.rec['workspace_selector'], 'Close this finished plan.',
                                native=lambda *args: self.desk.orca(*args)['result'], pod_runner=drop)
        self.assertEqual(held.exception.code, 'analyst_terminal_unknown')
        self.assertIn('term_sleeping', held.exception.detail)
        self.assertIn('close it first', held.exception.detail)
        self.assertFalse(self.effects() or self.words('worktree', 'rm'))
        drop.assert_not_called()

    def test_root_recovery_checks_as_the_owner_and_holds_on_an_unreadable_reply(self):
        with (patch('os.geteuid', return_value=0), patch('om_core.uidgid', return_value=(1234, 2345)),
              patch('subprocess.run') as run):
            run.return_value.stdout = b'["sshd-session (303)"]'
            with self.assertRaises(coord.Refused) as held:
                coord._require_analyst_process_access(self.base.proc)
            self.assertIn('sshd-session', held.exception.detail)
            self.assertEqual([run.call_args.kwargs[k] for k in ('user', 'group', 'extra_groups')], [1234, 2345, ()])
            run.return_value.stdout = b'{}'
            with self.assertRaisesRegex(coord.Refused, 'analyst_session_live'):
                coord._require_analyst_process_access(self.base.proc)

    def test_close_names_the_spare_that_workspace_removal_would_destroy(self):
        spare = self.desk.pane('term_spare', ANALYST_ROOT, worktreeId=self.rec['workspace_id'], tabId='extra',
                               leafId='shell', agentIdentity=None)
        with (patch.object(coord, 'read_folder_analyst_seat', return_value=(self.rec, None)),
              patch.object(coord, '_prove_close_analyst_run'), patch.object(coord, '_close_designer_receipt', return_value=None),
              patch.object(coord, '_close_challenger_dispatches', return_value=[]), self.assertRaises(coord.Refused) as held):
            coord._prove_analyst_close_terminals(None, [self.desk.panes['term_lab'], spare], self.rec, None)
        self.assertEqual(held.exception.code, 'analyst_close_helper_unproved')
        self.assertIn('term_spare', held.exception.detail)
        self.assertIn('close it first', held.exception.detail)

    def test_every_caller_finds_the_same_analyst_with_both_proofs(self):
        for name in ('own pane', 'bind a Designer', 'resume'):
            with self.subTest(name):
                self.setUp()
                self.moved()
                if name == 'resume':
                    self.assertEqual(self.resume()['terminal'], 'term_moved')
                else:
                    own = {'ORCA_TERMINAL_HANDLE': 'term_moved' if name == 'own pane' else 'term_director'}
                    with patch.dict('os.environ', own):
                        item = self.by_hand()
                    self.assertEqual((item.get('status'), item.get('handle'), item.get('fenced'), item.get('associated')),
                                     ('back', 'term_moved', True, True), item)
                self.assertEqual((self.desk.held_by('term_moved')['id'], len(self.desk.uses())), ('run_lab', 1))
                saved = json.loads(next(self.attempt.parent.glob('*.analyst')).read_text())
                self.assertEqual([saved[key] for key in ('objective', 'run', 'provider_session')],
                                 [self.rec[key] for key in ('objective', 'run', 'provider_session')])
                self.assertEqual(self.effects(), [])

    def test_a_command_that_needs_a_live_analyst_never_types_closes_or_starts(self):
        for asleep_now in (False, True):
            with self.subTest(asleep=asleep_now):
                self.setUp()
                self.moved()
                self.argv[:] = ['claude', '--resume', self.session]     # Opened again without its settings.
                if asleep_now:
                    asleep(self.desk.panes['term_moved'])
                self.assertNotEqual(self.by_hand().get('status'), 'back')
                self.assertEqual((self.effects(), self.desk.uses(), self.attempt.exists()), ([], [], False))

    def test_resume_starts_a_sleeping_analyst_once(self):
        asleep(self.desk.panes['term_lab'])
        (self.attempt.parent / 'seat.lock').touch(mode=0o600)
        self.assertEqual(self.resume()['terminal'], 'term_new')
        self.assertEqual(self.effects(), ['close', 'create'])
        self.assertEqual(self.desk.held_by('term_new')['id'], 'run_lab')

    def receipts(self):
        return {path.name: path.read_bytes() for path in self.attempt.parent.glob('*.analyst')}

    def service(self, effect_check=lambda: None):
        return coord.relink_restored_analysts(native=self.desk, status_root=self.base.root / 'receipts',
                                              proc=self.base.proc, effect_check=effect_check)

    def test_a_stop_before_any_effect_ends_the_pass_there_and_is_named(self):
        """The administration can be stopped at any moment: each effect asks right before it."""
        from om_admin import Refusal
        self.moved()
        asked = []
        self.assertEqual(self.service(lambda: asked.append(1))['items'][0]['status'], 'back')
        self.assertGreaterEqual(len(asked), 2)      # At least the Run and the receipt.
        for allowed in range(len(asked)):
            with self.subTest(allowed=allowed):
                self.setUp()
                self.moved()
                left, before = [None] * allowed, self.receipts()

                def stop():
                    if not left:
                        raise Refusal('administration_stopped', 'Stopped.')
                    left.pop()

                out = self.service(stop)
                self.assertEqual((out['ok'], out['fenced'], out['items'][0]['code']),
                                 (False, 'administration_stopped', 'administration_stopped'))
                self.assertLessEqual(len(self.desk.uses()), allowed)
                self.assertEqual((self.receipts(), self.effects()), (before, []))

    def test_an_unanswered_run_or_a_changed_or_oversized_record_changes_nothing(self):
        for kind in ('no answer', 'no list', 'empty Run', 'changed', 'too large'):
            with self.subTest(kind):
                self.setUp()
                self.moved()
                changing = contextlib.nullcontext()
                if kind == 'changed':
                    real = coord._analyst_workspace_lock

                    @contextlib.contextmanager
                    def beside(*args, **options):
                        path = next(self.attempt.parent.glob('*.analyst'))
                        path.write_text(json.dumps(dict(self.rec, run_generation=99)))
                        with real(*args, **options) as fd:
                            yield fd
                    changing = patch.object(coord, '_analyst_workspace_lock', side_effect=beside)
                elif kind == 'too large':
                    path = next(self.attempt.parent.glob('*.analyst'))
                    path.write_text(json.dumps(dict(self.rec, topic_title='x' * 1800)))
                else:
                    self.desk.before['orchestration', 'run-current'] = lambda _: {
                        'no answer': {'ok': False, 'code': 'orca_timeout', 'outage': True},
                        'no list': dict(self.desk.reply(), result=['run']),
                        'empty Run': self.desk.reply(run={})}[kind]
                saved = self.receipts()
                with changing:
                    items = self.service()['items']
                item = items[0] if kind != 'too large' else (items or [{'status': 'held'}])[0]
                self.assertEqual(item['status'], 'held', item)
                if kind != 'changed':
                    self.assertEqual(self.receipts(), saved)
                self.assertEqual((self.desk.uses(), self.effects()), ([], []))

    def test_a_receipt_without_room_for_the_first_tab_moves_no_run(self):
        """Review a1.5: after a move the receipt also names the first tab. It is asked whether that fits before the Run moves."""
        for spare, status in ((200, 'back'), (2, 'held')):
            with self.subTest(spare=spare):
                self.setUp()
                path = next(self.attempt.parent.glob('*.analyst'))
                self.assertNotIn('origin_terminal', self.rec)
                room = coord._FOLDER_STATUS_MAX_BYTES - len(canonical(dict(self.rec, topic_title='')))
                path.write_bytes(canonical(dict(self.rec, topic_title='x' * (room - spare))))
                pane = self.desk.panes.pop('term_lab')
                self.desk.panes['term_moved'] = dict(pane, handle='term_moved', incarnationId='inc-moved')
                self.desk.run('run_lab', None, 2)
                saved = self.receipts()
                with patch.object(coord, '_analyst_provider', return_value=(self.process, self.session, True)), \
                        patch.object(coord, 'stopped_analyst_twins', return_value=[]):
                    item = self.service()['items'][0]
                self.assertEqual(item['status'], status, item)
                if status == 'held':
                    self.assertEqual((item['code'], self.desk.uses(), self.receipts()), ('analyst_record_too_large', [], saved))

    def test_the_tab_of_a_designer_is_never_taken_for_the_analyst(self):
        self.moved()
        pane = self.desk.panes.pop('term_moved')
        self.desk.panes['term_designer'] = dict(pane, handle='term_designer', tabId='tab-des', leafId='leaf-des')
        designer = self.attempt.parent / ('d' * 32 + '.designer')
        designer.write_text(json.dumps(dict(terminal=coord.analyst_terminal_binding(self.desk.panes['term_designer']))))
        designer.chmod(0o600)
        saved = self.receipts()
        item = self.service()['items'][0]
        self.assertEqual(item['status'], 'held', item)
        self.assertEqual((self.desk.uses(), self.effects(), self.receipts()), ([], [], saved))

    def test_a_designer_that_is_just_being_bound_has_no_file_yet_and_is_named_by_its_caller(self):
        for named in (True, False):
            with self.subTest(named=named):
                self.setUp()
                self.moved()
                pane = dict(self.desk.panes['term_moved'], handle='term_designer', tabId='tab-des', leafId='leaf-des',
                            incarnationId='inc-des', ptyId='pty-des')
                self.desk.panes['term_designer'] = pane
                beside = (coord.analyst_terminal_binding(pane),) if named else ()
                out = coord._try_auto_relink_analyst(self.desk, self.rec['workspace_instance_id'], beside=beside)
                item = out['items'][0]
                self.assertEqual((item['status'], len(self.desk.uses())), ('back', 1) if named else ('held', 0), item)
                self.assertEqual(self.effects(), [])


class EndOfWaitingTests(analysts.AnalystDesk):
    def closed_objective(self):
        with self.base.log.open('a') as log:
            print(json.dumps(dict(kind='objective', dropped=True, n=2, at='2026-12-01T00:00:02Z')), file=log)

    def without_a_conversation(self):
        rec = dict(self.rec, projection={}, provider_session=None)
        self.base.path.write_text(json.dumps(rec))

    def test_a_closed_analyst_without_a_conversation_is_closed_not_missing(self):
        for kind in ('plan', 'objective', 'open'):
            with self.subTest(kind):
                self.setUp()
                asleep(self.desk.panes['term_lab'])
                self.without_a_conversation()
                if kind == 'objective':
                    self.closed_objective()
                with patch.object(coord, 'analyst_plan_closed', return_value=kind == 'plan'):
                    item = self.recover()
                self.assertEqual((item['status'], item['code']), ('held', 'analyst_session_unproved') if kind == 'open'
                                 else ('skipped', 'analyst_seat_closed'), item)
                self.assertFalse(self.words('terminal', 'create') + self.words('terminal', 'close'))

    def test_a_leftover_start_file_is_held_and_ends_the_waiting(self):
        """A start by hand that never finished: no later pass can settle it."""
        asleep(self.desk.panes['term_lab'])
        self.attempt.write_text(json.dumps(dict(
            terminal=self.rec['terminal'], receipt='0' * 32 + '.analyst', prior='0' * 64, recovery='resume',
            route=self.rec['route'], scope='single-repo', dispatcher='director', successor=None)))
        self.attempt.chmod(0o600)
        item = self.recover()
        self.assertEqual((item['status'], item['code'], bool(item['waiting'])), ('held', 'analyst_attempt_pending', False), item)
        self.assertTrue(item['message'])
        self.assertFalse(again(seats.outcome(item)))
        self.assertTrue(self.attempt.exists())

    def test_a_running_start_and_a_busy_analyst_still_wait(self):
        self.desk.panes.clear()
        self.save('launching')
        self.alive(77, 'om-coordinator-launch', '--launch-ticket', '7' * 32)
        item = self.recover()
        self.assertEqual((item['code'], item['waiting']), ('analyst_attempt_pending', True), item)
        self.setUp()
        self.argv[:] = ['claude', '--resume', self.session]
        with patch.object(roles, '_pane_turn_idle', return_value=False), patch.object(roles, 'require_exit_session'):
            item = self.recover()
        self.assertEqual((item['code'], item['waiting']), ('seat_mid_turn', True), item)


class BackgroundClaudeTests(unittest.TestCase):
    """Dec 25, 21:38: seven processes of Claude's own background service ran below the Director's Claude."""

    TAB, DAEMON, OTHER = 222, 300, '6f84d963-752e-46b2-9223-63238b7c4e81'

    def setUp(self):
        self.desk = desk = standing.DirectorSeatRecovery764Tests()
        desk.setUp()
        self.addCleanup(desk.doCleanups)
        self.pane = standing.RunWriterNative(desk.record, live=True).old
        self.env = desk.pane_env(handle=self.pane['handle'], pane_key=self.pane['tabId'] + ':' + self.pane['leafId'])
        for name, value in (('orca_service_group_before', (100, '/om.slice/om-workloads.slice/orca-serve.service')),
                            ('agent_executable', str(desk.claude))):
            self.enterContext(patch.object(roles, name, return_value=value))
        self.enterContext(patch.object(roles.st, 'boot_id', return_value=desk.BOOT))
        self.enterContext(patch.object(roles.c, 'uidgid', return_value=(os.geteuid(), os.getegid())))
        self.enterContext(patch.object(roles.c, 'HOME', desk.root))
        self.files = desk.root / '.local/state/claude/sessions'
        self.files.mkdir(parents=True, exist_ok=True)

    def seven(self, *, session=None, prompted=False, tab=True):
        desk, session = self.desk, session or self.OTHER
        if tab:
            desk.add_fenced_role(desk.record, self.TAB, self.pane)

        def add(pid, parent, words, *, tty=0, cwd='/tmp', group=None, foreground=None):
            desk.add_proc(pid, parent, exe=desk.claude, cmdline=words, environ=self.env, tty=tty, cwd=cwd,
                          group=group, session=group, foreground=foreground if tty else -1)
        folder, claude = desk.place['worktree'], str(desk.claude)
        add(300, self.TAB if tab else 1, [claude, 'daemon', 'run', '--origin', 'transient', '--spawned-by',
                                          json.dumps({'label': 'claude', 'cwd': folder, 'pid': self.TAB})])
        for host, spare, cwd, tty in ((301, 304, folder, 51), (302, 305, '/tmp', 0)):
            add(host, 300, ['claude bg-pty-host', '--bg-pty-host', f'/tmp/{host}.pty.sock', '200', '50', '--', claude,
                            '--bg-spare', f'/tmp/{host}.claim.sock'])
            add(spare, host, ['claude bg-spare', '--bg-spare', f'/tmp/{host}.claim.sock'], tty=tty, cwd=cwd,
                group=None if tty else host)
        job = [claude, '--session-id', session, '--agent', 'claude', '--inherit-permission-mode']
        add(303, 300, ['claude bg-pty-host', '--bg-pty-host', '/tmp/303.sock', '249', '84', '--', *job], cwd=folder)
        add(306, 303, job, tty=52, cwd=folder)
        self.session_file(306, sessionId=session, **({'promptedAt': 1766670000000} if prompted else {}))

    def session_file(self, pid, **fields):
        (self.files / f'{pid}.json').write_text(json.dumps(dict(pid=pid, procStart='550', kind='bg', jobId='6f84d963', **fields)))

    def provider(self):
        return roles._reopened_provider(self.pane, role='director', proc=self.desk.proc)[0]['pid']

    def absent(self):
        record = dict(self.desk.record, terminal=self.pane['handle'], incarnation=self.pane['incarnationId'],
                      boot_id=self.desk.BOOT, provider_process=None)
        return roles._prove_session_absent(record, proc=self.desk.proc)

    def unused(self):
        roles.prove_tab_unused(self.pane, self.desk.SESSION, proc=self.desk.proc)

    def test_the_tab_keeps_one_claude_beside_its_own_background_service(self):
        self.seven()
        self.assertEqual(self.provider(), self.TAB)
        found = roles.standing_role_process(self.desk.record, proc=self.desk.proc)
        self.assertEqual(found['process']['pid'], self.TAB)

    def test_the_service_alone_keeps_no_tab_alive_after_its_claude_ended(self):
        self.seven(tab=False)
        self.unused()
        self.assertTrue(self.absent())
        with self.assertRaises(roles.RoleProblem):
            self.provider()     # Nor is it taken for the seat's own Claude.

    def test_a_copy_of_the_conversation_or_one_that_was_given_work_still_counts(self):
        for name, options in (('copy', {'session': self.desk.SESSION}), ('given work', {'prompted': True})):
            for tab in (True, False):
                with self.subTest(name, tab=tab):
                    self.setUp()
                    self.seven(tab=tab, **options)
                    if tab:
                        with self.assertRaisesRegex(roles.RoleProblem, '306'):
                            self.provider()
                        with self.assertRaises(roles.RoleProblem):
                            roles.standing_role_process(self.desk.record, proc=self.desk.proc)
                    else:
                        with self.assertRaisesRegex(roles.RoleProblem, '30[36]'):
                            self.unused()
                        self.assertFalse(self.absent())

    def test_a_spare_that_took_work_and_what_cannot_be_read_still_count(self):
        def claimed():
            self.session_file(304, sessionId=self.OTHER, promptedAt=1766670000000)

        def unreadable():
            (self.files / '306.json').write_text('{')

        def reused():
            self.session_file(306, sessionId=self.OTHER)
            path = self.files / '306.json'
            path.write_text(path.read_text().replace('550', '549'))

        for change in (claimed, unreadable, reused, lambda: (self.files / '306.json').unlink()):
            with self.subTest(change.__name__):
                self.setUp()
                self.seven(tab=False)
                change()
                self.assertFalse(self.absent())
                with self.assertRaises(roles.RoleProblem):
                    self.unused()


class SleepingCoordinatorTests(unittest.TestCase):
    """`resume` woke a sleeping coordinator through Orca, which starts it without OS's settings."""

    TREE, KEY = str(c.HOME / 'worktrees/os/issue-924'), 'tab-1:leaf-1'

    def resume(self, *, places=None, listed=True, **options):
        calls, started = [], coord.Refused('a_new_tab_would_start')
        agent = {'orcaSessionId': 'asleep', 'kind': 'terminal', 'agent': 'antigravity', 'state': 'done', 'hostId': 'local',
                 'repo': 'os', 'worktreeId': 'repo::' + self.TREE, 'title': 'Coordinator'}

        def orca(_native, *words, **_options):
            calls.append(words)
            whole = {'truncated': False, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
            return {('agent', 'list'): {'agents': [agent] if listed else [], **whole},
                    ('agent', 'show'): {'places': [{'paneKey': self.KEY}] if places is None else places},
                    ('terminal', 'list'): {'terminals': [], 'totalCount': 0, **whole}}.get(words[:2], {})
        route = {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'}
        status = {'state': 'open', 'objective': 'issue-924', 'run': 'run_924', 'coordinator_refusals': []}
        with contextlib.ExitStack() as stack:
            for name, value in dict(
                    _normalize_coordinator_worktree=lambda _tree: pathlib.Path(self.TREE), _is_registered_repo=lambda *_a: True,
                    _coordinator_worktree_lock=lambda _tree: contextlib.nullcontext(), _local_call=orca,
                    _run_coordinator_holder=lambda *_a, **_k: 'term_old924', _worktree_coordinator_panes=lambda *_a, **_k: ([], []),
                    _run_coordinator_binding=lambda *_a, **_k: ('term_old924', self.KEY),
                    _stored_coordinator_receipt_route=lambda *_a, **_k: route, _preflight_coordinator_agy=lambda *_a, **_k: None,
                    select_coordinator_recovery_route=Mock(side_effect=started),
                    _assess_kept_coordinator_route=Mock(side_effect=started)).items():
                stack.enter_context(patch.object(coord, name, value))
            with self.assertRaises(coord.Refused) as refused:
                coord.resume_coordinator(self.TREE, objective='issue-924', pod_status_reader=lambda _tree: status, **options)
        self.assertFalse([words for words in calls if words[1] not in ('list', 'show')], calls)
        return refused.exception

    def test_it_is_never_woken_and_nothing_starts_beside_it(self):
        held = self.resume()
        self.assertEqual(held.code, 'coordinator_asleep')
        self.assertIn('sudo omctl host orca resume-owed apply', held.detail)

    def test_a_row_without_a_place_and_a_refused_provider_do_not_stop_a_start(self):
        for name, options in (('no place', {'places': []}), ('no agent', {'listed': False}),
                              ('refused', {'refused_reason': 'usage limit exceeded', 'refused_agent': 'antigravity'})):
            with self.subTest(name):
                self.assertEqual(self.resume(**options).code, 'a_new_tab_would_start')


class SessionListTests(unittest.TestCase):
    """Dec 25, 21:47: the Director's tab showed Claude's own list of sessions, whose grey hint Orca calls a draft."""

    HINT = 'describe a task for a new session'

    def held(self, *, pane=None, frame=None):
        orca = seats.SleepingOrca(None, 'rt-1304')
        tab = dict(orca.pane('term_dir', '/w/director', tabId='tab-dir', leafId='leaf-dir'), **{'agentIdentity': 'claude', **(pane or {})})
        rows = ['─' * 60, '❯ ' + self.HINT, '─' * 60, '  ? for shortcuts']
        orca.before['terminal', 'read'] = lambda _words: orca.reply(terminal=dict(
            handle='term_dir', source='screen', limited=False, status='running', tail=rows, **frame or {}))
        with self.assertRaises(roles.RoleProblem) as held:
            roles.require_empty_composer(orca, tab, 'rt-1304')
        self.assertFalse([words for words in orca.calls if words[:2] == ('terminal', 'send')])
        return held.exception

    def test_its_hint_is_no_typed_text_and_the_hold_says_how_the_seat_gets_back(self):
        for where in ({'pane': {'draft': self.HINT}}, {'frame': {'draft': self.HINT}}):
            with self.subTest(where):
                problem = self.held(**where)
                self.assertEqual((problem.outcome, problem.code), ('held', 'claude_session_list_open'))
                self.assertIn('/exit would start a new session', str(problem))
                self.assertIn('sudo omctl host orca resume-owed apply', str(problem))
        self.assertFalse(roles._role_waits(Mock(get=Mock(return_value={})), 'director', None, 'held', problem.code))

    def test_any_other_text_and_another_agent_still_hold_as_typed(self):
        for name, where in (('more', {'pane': {'draft': self.HINT + 's'}}), ('own words', {'pane': {'draft': 'fix it'}}),
                            ('input on its way', {'pane': {'draft': self.HINT, 'pendingInput': True}}),
                            ('codex', {'pane': {'draft': self.HINT, 'agentIdentity': 'codex'}}),
                            ('only on the screen', {})):
            with self.subTest(name):
                self.assertEqual(self.held(**where).code, 'unsent_composer_text')


class HardEndTests(seats.ServiceCase):
    def test_an_hour_after_the_orca_start_the_sweep_stops_and_names_the_seats(self):
        self.serve(seats.outcome(seats.seat('seat_mid_turn', waiting=True, name='Lead pod')))
        wakes = []

        def sweep():
            return restart.wake_owed(self.store, service=lambda: {'ActiveState': 'active', 'InvocationID': START},
                                     runner=wakes.append, older=lambda _start: False)

        sweep()
        self.assertEqual(len(wakes), 1)
        first = self.saved()['since']
        self.serve(seats.outcome(seats.seat('seat_mid_turn', waiting=True, name='Lead pod')))
        self.assertEqual(self.saved()['since'], first)      # Later tries never move the end.
        with patch.object(restart.time, 'time', return_value=time.time() + 3601):
            sweep()
            row = sweep()
        self.assertEqual((len(wakes), row['again']), (1, False))
        self.assertIn('Lead pod', ' '.join(map(str, row['errors'])))

    def test_a_progress_message_that_cannot_be_deleted_ends_the_tries_too_and_leaves_nothing_behind(self):
        """Joined with #1302: only a seat that waits is named, and a later Orca start tells nothing of this one."""
        waits = seats.outcome(seats.seat('seat_mid_turn', waiting=True, name='Lead pod'))
        unread = dict(seats.outcome(seats.seat()), manifest_reconcile={'ok': False, 'updated': 0, 'error': 'OSError'})
        for name, out, relay, newer, errors in (
                ('all back', seats.outcome(seats.seat()), 'sent', False, 0), ('a seat waits', waits, 'sent', False, 1),
                ('all back, a file unread', unread, 'sent', False, 1), ('no answer to the result', waits, 'failed', False, 1),
                ('a newer restart has begun', seats.outcome(seats.seat()), 'sent', True, 0)):
            with self.subTest(name):
                self.setUp()
                note = lambda mid: maintenance.record_restart_progress(self.store, message_id=mid, pre_stop_seats=['Lead pod'])
                note(7)

                def notify(_store, _reference, _summary, relay=relay):
                    return {'state': relay, 'message_id': 8}
                with patch.object(restart, '_delete_progress_message', return_value='retry'):
                    restart.return_seats(self.store, START, attempt=lambda *_a, out=out, **_k: out, setting=lambda: False,
                                         notify=notify, sleep=self.sleep, clock=lambda: self.now)
                self.assertTrue(self.saved()['again'])
                if newer:
                    note(9)
                with patch.object(restart.time, 'time', return_value=time.time() + 3601):
                    row = restart.wake_owed(self.store, service=lambda: {'ActiveState': 'active', 'InvocationID': START},
                                            runner=lambda words: self.fail(words), older=lambda _start: False)
                self.assertEqual((row['again'], len(row['errors'])), (False, errors), row)
                self.assertEqual('Not back' in ' '.join(row['errors']), out is waits)
                self.assertEqual((self.store.state().get('restart_progress') or {}).get('message_id'), 9 if newer else None)


for case, bench in ((RoleRunTests, before.CarriedStandingRoles1165Tests), (ExitOnceTests, seats.OneRouteTests)):
    for inherited in [name for name in dir(bench) if name.startswith('test_')]:
        setattr(case, inherited, None)      # Only the bench is shared; those tests run in their own module.
del case, bench                             # A class left under a second name would run twice.

if __name__ == '__main__':
    unittest.main()
