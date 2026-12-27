"""#1304: one read without an answer never ends a waiting seat's tries. Mocked: invented names, nothing is live.

Every test runs the service's own passes over a changing Orca. The reads are not listed here: each pass records its own,
and one after the other stays unanswered. So a new read that breaks the rule fails these tests. The Analysts have theirs in
test_analysts_return_1304 (MissedReadTests)."""
from __future__ import annotations

import time
import contextlib
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'kit/lib'))

import support  # noqa: E402,F401  (the suite's guard comes before any kit module)
import ce_admin_fam_pod as pod  # noqa: E402
import ce_coordinator_launch as cl  # noqa: E402
import ce_core  # noqa: E402
import ce_orca_restart as restart  # noqa: E402
import ce_orca_resume as resume  # noqa: E402
import ce_pod_reads as pod_reads  # noqa: E402
import ce_roles_thin as roles  # noqa: E402
import test_seats_return_1304 as seats  # noqa: E402
from test_coordinator_recovery_1166 import OLD, RUN, SESSION, CoordinatorDesk  # noqa: E402

START = 'a' * 32
#: The bench of the roles replaces these. Here the real ones read Orca.
REAL = {(owner, name): getattr(owner, name) for owner, name in (
    (roles, '_launch_role'), (roles, 'standing_role_readback'), (roles, 'recovered_role_proof'),
    (roles, '_refresh_lead_sidebar'), (resume, 'check_no_restored_role_session'))}
#: The process scans of the way back, which the benches replace, with what each one makes of a scan that ran out of time.
SCANS = {(roles, '_reopened_provider'): None, (roles, 'prove_tab_unused'): None, (roles, '_prove_idle_shell_process'): None,
         (roles, '_prove_session_absent'): False, (cl, '_prove_coordinator_session_absent'): False,
         (roles, 'standing_role_process'): 'rebind_process_unverified'}
IDLE = {'ok': True, 'state': 'ran', 'items': [], 'errors': []}


class Late(pod.LauncherScan):
    """A process scan whose time is over at once."""

    def __init__(self, **options):
        super().__init__(**options)
        self.deadline = self.clock() - 1


@contextlib.contextmanager
def late_scan(number, seen):
    """Scan `number` of what runs in here runs out of time. `seen` lists every scan."""
    def scan(name, real, gives):
        def run(*args, **options):
            seen.append(name)
            if len(seen) != number:
                return real(*args, **options)
            try:
                Late().remaining()
            except roles.RoleProblem:
                if gives is None:
                    raise
            if gives:
                raise roles.RoleProblem('held', gives, 'The live process inventory for this role could not be verified.')
            return gives
        return run

    with contextlib.ExitStack() as stack:
        for (owner, name), gives in SCANS.items():
            stack.enter_context(patch.object(owner, name, scan(name, getattr(owner, name), gives)))
        yield


class NotedReadTests(unittest.TestCase):
    """Every kind of read says so itself when it gives up, whatever its caller makes of that."""

    def noted(self, read):
        adapter = roles.answers_noted(types.SimpleNamespace())
        with contextlib.suppress(roles.RoleProblem, cl.Refused, subprocess.TimeoutExpired):
            read()
        return adapter.unanswered

    def test_a_process_scan(self):
        pane = dict(handle='term_1', tabId='tab-1', leafId='leaf-1', agentIdentity='claude', worktreePath='/w/seat')
        with tempfile.TemporaryDirectory() as temp:
            proc = pathlib.Path(temp)
            (proc / '4242').mkdir()
            scans = {'_reopened_provider': lambda: roles._reopened_provider(pane, role='lead', proc=proc),
                     'prove_tab_unused': lambda: roles.prove_tab_unused(pane, SESSION, proc=proc),
                     '_prove_coordinator_session_absent': lambda: cl._prove_coordinator_session_absent(
                         '/w/seat', SESSION, proc=proc)}
            for name, read in scans.items():
                with self.subTest(name), patch.object(pod, 'LauncherScan', Late), \
                        patch.object(ce_core, 'uidgid', return_value=(os.getuid(), os.getgid())):
                    self.assertEqual(set(self.noted(read)), {'process scan'})

    def test_a_command(self):
        late = patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('x', 1))
        with late:
            self.assertEqual(self.noted(lambda: ce_core.capture(['systemctl', 'show'])), ['systemctl'])
            self.assertEqual(self.noted(lambda: cl._run_pod_raw(['config'], cwd='/')), ['pod config'])
        with patch.object(subprocess, 'run', side_effect=FileNotFoundError('x')):
            self.assertEqual(self.noted(lambda: ce_core.capture(['systemctl', 'show'])), [])

    def test_the_agy_check_of_a_coordinator_start(self):
        seat = dict.fromkeys(('config_dir', 'target_dir', 'mcp_config_file', 'agent_name', 'settings_json'), 'x')
        with patch.object(cl, '_stage_coordinator_agy_config', return_value=dict(seat, workspace_mcp_files=[])), \
                patch.object(cl, '_cleanup_agy_seat_dir'), \
                patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('x', 1)):
            self.assertEqual(self.noted(lambda: cl._preflight_coordinator_agy('/', 'agy')), ['agy check'])


class Sweeps:
    """The service as the sweep starts it: one try per start, over one store that keeps what the last try saved."""

    maxDiff = None

    def store_for_sweeps(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = pathlib.Path(temp.name)
        store = roles.st.Store(base / 'admin', anchor=base / 'anchor')
        store.init()
        return store, base / 'manifests'

    def manifests(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return temp.name

    def waits(self, store):
        """The ten tries of the service are over, and the seat still waits."""
        store.update_state(lambda state: state.__setitem__('orca_start', {
            'boot_id': roles.st.boot_id(), 'start': START, 'status': 'completed', 'sent': None, 'owed': [], 'errors': [],
            'again': True, 'at': time.time()}))

    def sweep(self, store, manifests, orca, *, miss=0, refuse=None, lose=None, taken=True, starting=False, scan=None):
        """One sweep: (whether it started the service, the reads of that pass). Read number `miss` gets no answer.
        Orca refuses each read that starts with `refuse`. After a tab was created, the first call that starts with `lose`
        gets no answer; a lost write took effect when `taken`. With `starting`, read number `miss` is answered, but a tab
        elsewhere is just starting then, so a list of the tabs is not complete. With `scan`, process scan number `scan`
        runs out of time, and the scans of the pass come back instead of the reads."""
        reads, plain, objectives, command = [], orca.orca, orca.pod_objectives, orca.call

        def read(what):
            reads.append(what)
            return len(reads) == miss

        def answer(*words, write=False, **options):
            nonlocal lose
            if words[:2] == lose and any(call[:2] == ('terminal', 'create') for call in orca.calls):
                lose = None
                if write and taken:
                    plain(*words, write=write, **options)
                else:
                    orca.calls.append(words)
                return pod.parse_orca(None, b'', b'TimeoutExpired')
            if not write and read(words[:2]):
                if not starting:
                    return pod.parse_orca(None, b'', b'TimeoutExpired')
                reply = plain(*words, write=write, **options)
                if words[:2] == ('terminal', 'list'):
                    reply['result']['terminals'].append(dict(
                        handle='term_elsewhere', worktreePath='/w/elsewhere', worktreeId='wt-9', executionHostId='local',
                        connected=True, orphaned=False, writable=True, verdict='live', tabId='tab-9', leafId='leaf-9',
                        ptyId='pty-9', incarnationId=None, agentIdentity=None, title='zsh'))
                    reply['result'].update(totalCount=len(reply['result']['terminals']))
                return reply
            if words[:2] == refuse:
                return {'ok': False, 'outage': False, 'code': 'forbidden', '_meta': {'runtimeId': orca.runtime}}
            return plain(*words, write=write, **options)

        def pod_list(**options):
            if read(('pod', 'status')) and not starting:
                return pod_reads.objectives(None, b'')
            return objectives(**options)

        def confined(argv, **options):
            return (None, b'', b'TimeoutExpired') if read(tuple(argv[-3:])) and not starting else command(argv, **options)

        def attempt(store, *, start, retry, **_kw):
            return resume.resume_boot_owed(store, native=orca, manifest_root=manifests, use_management_lock=False,
                                           start=start, retry=retry)

        started = []
        restart.wake_owed(store, service=lambda: {'ActiveState': 'active', 'InvocationID': START},
                          runner=started.append, older=lambda _start: False)
        if started:
            seen = []
            with patch.multiple(orca, orca=answer, pod_objectives=pod_list, call=confined), patch('builtins.print'), \
                    patch.object(restart, '_mail_director_change', return_value=True), late_scan(scan, seen):
                restart.return_seats(store, START, attempt=attempt, setting=lambda: False,
                                     notify=lambda *_: {'state': 'sent'}, sleep=lambda _s: None)
            if scan is not None:
                reads = seen
        return bool(started), reads

    def every_read(self, prepare, running, **how):
        """Leave each read of a whole sweep pass unanswered once. The seat is back then, or the next sweep brings it back."""
        at, total, lost, reads_of = 0, 0, [], []
        while at <= total:
            if at and how.get('starting') and reads_of[at - 1] != ('terminal', 'list'):
                at += 1                     # Only a list of the tabs shows a tab that is just starting.
                continue
            store, manifests, orca = prepare()
            self.waits(store)
            _, reads = self.sweep(store, manifests, orca, miss=at, **how)
            for _ in range(2):              # What a pass started may still be starting in the next one.
                if running() == 1 and not restart.start_result(store, START)['owed']:
                    break
                self.sweep(store, manifests, orca)
            row = restart.start_result(store, START)
            if (running(), row['owed']) != (1, []):
                lost.append(f"{at} {' '.join(reads[at - 1]) if at else 'every read answered'}: {running()} running, "
                            f"{[seat['code'] for seat in row['owed']] or row['errors']}")
            reads_of = reads_of or reads
            at, total = at + 1, total or len(reads)
        self.assertEqual(lost, [], f'{len(lost)} of {total} reads end the tries')
        return total


    def every_scan(self, prepare, running):
        """Let each process scan of a whole sweep pass run out of time once."""
        at, total, lost = 0, 0, []
        while at <= total:
            store, manifests, orca = prepare()
            self.waits(store)
            _, scans = self.sweep(store, manifests, orca, scan=at)
            for _ in range(2):
                if running() == 1 and not restart.start_result(store, START)['owed']:
                    break
                self.sweep(store, manifests, orca)
            row = restart.start_result(store, START)
            if (running(), row['owed']) != (1, []):
                lost.append(f"{at} {scans[at - 1] if at else 'every scan in time'}: {running()} running, "
                            f"{[seat['code'] for seat in row['owed']] or row['errors']}")
            at, total = at + 1, total or len(scans)
        self.assertEqual(lost, [], f'{len(lost)} of {total} scans end the tries')
        return total

    def refused(self, prepared, running):
        """A read that Orca answers with a refusal is no missed read: the seat stays held and nothing asks again."""
        store, manifests, orca = prepared
        self.waits(store)
        self.assertTrue(self.sweep(store, manifests, orca, refuse=('agent', 'list'))[0])
        row = restart.start_result(store, START)
        self.assertEqual(([seat['code'] for seat in row['owed']], row['again'], running()),
                         (['restored_session_check_unverified'], False, 0))
        self.assertEqual(self.sweep(store, manifests, orca), (False, []))
        self.assertNotIn(('terminal', 'create'), [words[:2] for words in orca.calls])


class CoordinatorReadTests(Sweeps, CoordinatorDesk):
    STATES = ('runs, keeps its shell', 'runs, tab closes', 'shell there', 'tab asleep', 'tab closed')

    def prepare(self, state):
        self.setUp()
        store, manifests = self.store_for_sweeps()
        idle = patch.object(cl, 'relink_restored_analysts', return_value=dict(IDLE))
        idle.start()
        self.addCleanup(idle.stop)
        if state.startswith('runs'):
            self.restored()
            self.desk.exits = 'shell' if 'shell' in state else 'gone'
            return store, manifests, self.desk
        self.desk.run(RUN, OLD, 4, 'tab-1:leaf-1')
        self.receipt(OLD, provider_session=SESSION, objective='issue-1166', run=RUN)
        self.desk.agents = []
        if state == 'shell there':
            self.desk.pane(OLD, str(self.worktree), agentIdentity=None, tabId='tab-1', leafId='leaf-1')
        elif state == 'tab asleep':
            self.desk.pane(OLD, str(self.worktree), connected=False, agentIdentity=None, incarnationId=None, ptyId=None,
                           verdict='exited', orphaned=False, writable=False, tabId='tab-1', leafId='leaf-1')
        return store, manifests, self.desk

    def running(self):
        return sum(any(SESSION in word for word in row['argv']) and row['scope'] for row in self.desk.processes.values())

    def test_no_read_without_an_answer_ends_the_tries(self):
        for state in self.STATES:
            with self.subTest(state):
                self.assertGreater(self.every_read(lambda: self.prepare(state), self.running), 20)

    def test_a_list_that_is_not_complete_yet_never_ends_the_tries(self):
        for state in self.STATES:
            with self.subTest(state):
                self.every_read(lambda: self.prepare(state), self.running, starting=True)

    def test_no_scan_that_runs_out_of_time_ends_the_tries(self):
        for state in self.STATES:
            with self.subTest(state):
                self.assertGreater(self.every_scan(lambda: self.prepare(state), self.running), 1)

    def test_a_refused_read_is_an_answer(self):
        self.refused(self.prepare('tab closed'), self.running)


class RoleDesk(seats.SleepingOrca):
    """Orca and the providers of one standing seat: a created tab runs its provider with the seat's own arguments."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.live, self.record = {}, None

    def provider(self, handle, command):
        pane, typed = self.panes[handle], shlex.split(command)
        pane.update(agentIdentity='claude')
        self.live[handle] = {'process': {'pid': 900 + len(self.live), 'start_ticks': '12'}, 'handle': handle,
                             'pane_key': f"{pane['tabId']}:{pane['leafId']}", 'scope': ['none'],
                             'argv': typed[typed.index(roles.provider_argv(self.record)[0]):]}

    def orca(self, *words, write=False, **options):
        value = lambda flag: words[words.index(flag) + 1]
        row, scope = self.record, {'totalCount': 0, 'truncated': False,
                                     'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
        tree = {'id': 'wt-1', 'instanceId': 'inst-1', 'hostId': 'local', 'path': row['worktree'], 'isMainWorktree': False,
                'branch': 'refs/heads/' + row['branch'], 'parentWorktreeId': None}
        command = words[:2]
        if command == ('terminal', 'create'):
            self.calls.append(words)
            made = f'term_made-{sum(call[:2] == command for call in self.calls)}'
            pane = self.pane(made, row['worktree'], tabId='tab-' + made, leafId='leaf-' + made, incarnationId='inc-' + made,
                             ptyId='pty-' + made)
            self.provider(made, value('--command'))
            return self.reply(terminal=dict(pane))
        if command == ('terminal', 'send'):
            self.calls.append(words)
            if value('--text').startswith('exec '):
                self.provider(value('--terminal'), value('--text'))
            return self.reply(send={'handle': value('--terminal'), 'accepted': True, 'prompt': {'stages': ['turn_started']}})
        if command == ('terminal', 'list'):
            reply = super().orca(*words, write=write, **options)
            tabs = sorted({pane['tabId'] for pane in self.panes.values()})
            reply['result']['visualLayouts'] = [{'worktreePath': row['worktree'], 'worktreeId': 'wt-1', 'root': {
                'type': 'group', 'tabs': [{'tabId': tab} for tab in tabs]}}]
            return reply
        answer = {('worktree', 'list'): lambda: self.reply(worktrees=[tree], **dict(scope, totalCount=1)),
                  ('worktree', 'show'): lambda: self.reply(worktree=tree),
                  ('agent', 'list'): lambda: self.reply(agents=[], **scope),
                  ('terminal', 'wait'): lambda: self.reply(wait={'satisfied': True}),
                  ('terminal', 'read'): lambda: self.reply(terminal={
                      'handle': value('--terminal'), 'source': 'screen', 'truncated': False, 'limited': False,
                      'status': 'running', 'tail': ['', f"~/{pathlib.Path(row['worktree']).relative_to(roles.c.HOME)} \ue0b0  "
                                                        f"{row['branch']} \ue0b0"]}),
                  ('orchestration', 'worker-list'): lambda: self.reply(workers=[], scope={'source': 'all'}, page={
                      'limit': 100, 'total': 0, 'hasMore': False, 'nextCursor': None}),
                  ('orchestration', 'check'): lambda: self.reply(messages=[])}.get(command)
        if answer:
            self.calls.append(words)
            return answer()
        return super().orca(*words, write=write, **options)

    def pod_objectives(self, **_options):
        return []

    def call(self, argv, **_options):
        raise AssertionError(f'Unexpected command: {argv}')


class RoleReadTests(Sweeps, unittest.TestCase):
    #: `same boot`: only Orca restarted, and the record is as a normal start writes it, without a proof of its exit.
    STATES = ('shell there', 'tab asleep', 'tab closed', 'back already', 'tab asleep, same boot', 'tab closed, same boot')

    def prepare(self, role, project, state):
        self.doCleanups()
        bench = self.bench = seats.OneRouteTests()
        self.addCleanup(bench.doCleanups)
        with patch.object(seats, 'SleepingOrca', RoleDesk):
            bench.bench(role, project)
        orca = self.orca = bench.orca
        state, _, same_boot = state.partition(', ')
        if same_boot:
            bench.record.update(boot_id=roles.st.boot_id())
            bench.records.change(role, project, lambda row: row.update(boot_id=bench.record['boot_id']))
        orca.record = bench.record
        for (owner, name), real in REAL.items():
            self.enterContext(patch.object(owner, name, real))
        recover = roles.recover_standing_roles
        self.enterContext(patch.object(roles, 'recover_standing_roles',
                                       lambda *a, **k: recover(*a, **k, proc=bench.proc)))
        absent = lambda *_a, **_k: not orca.live
        for census in ('standing_role_process', '_reconcile_process_observation'):
            self.enterContext(patch.object(roles, census, lambda record, **_k: next(
                (dict(seen) for handle, seen in orca.live.items() if handle == record['terminal']), None)))
        self.enterContext(patch.object(roles, '_prove_session_absent', absent))
        self.enterContext(patch.object(roles, '_reopened_provider', lambda pane, **_k: (
            orca.live[pane['handle']]['process'], orca.live[pane['handle']]['argv'])))
        self.enterContext(patch.object(roles, '_check_role_process'))
        self.enterContext(patch.object(roles, '_rebind_claude_status', lambda *_a, **_k: {
            'session_id': bench.record['provider_session']}))
        if state in ('tab closed', 'back already'):
            orca.panes.clear()
        elif state == 'shell there':
            bench.own.update(connected=True, writable=True, ptyId='pty-1', incarnationId='inc-1', verdict='running',
                             agentIdentity=None)
            self.enterContext(patch.object(roles, '_prove_idle_shell_process', lambda *_a, **_k: {
                'pid': 77, 'session': 77, 'start_ticks': '1'}))
            self.enterContext(patch.object(roles, '_is_trusted_shell', lambda *_a: True))
            self.enterContext(patch.object(roles, '_read_bounded_nul_words', lambda *_a: ['-zsh']))
        made = bench.store, pathlib.Path(tempfile.mkdtemp(dir=self.manifests())), orca
        if state == 'back already':      # The sweep runs for another seat and reads this one again.
            self.waits(bench.store)
            self.sweep(*made)
            self.assertEqual((len(orca.live), restart.start_result(bench.store, START)['owed']), (1, []))
        return made

    def test_no_read_without_an_answer_ends_the_tries(self):
        for role, project in seats.OneRouteTests.SEATS:
            for state in self.STATES:
                with self.subTest(state, role=role):
                    self.assertGreater(self.every_read(lambda: self.prepare(role, project, state),
                                                       lambda: len(self.orca.live)),
                                       3 if state == 'back already' else 6)

    def test_a_list_that_is_not_complete_yet_never_ends_the_tries(self):
        for role, project in seats.OneRouteTests.SEATS:
            for state in self.STATES:
                with self.subTest(state, role=role):
                    self.every_read(lambda: self.prepare(role, project, state), lambda: len(self.orca.live), starting=True)

    def test_no_scan_that_runs_out_of_time_ends_the_tries(self):
        for role, project in seats.OneRouteTests.SEATS:
            for state in self.STATES:
                with self.subTest(state, role=role):
                    self.assertGreaterEqual(self.every_scan(lambda: self.prepare(role, project, state),
                                                            lambda: len(self.orca.live)), 0 if state == 'back already' else 1)

    def test_a_refused_read_is_an_answer(self):
        for role, project in seats.OneRouteTests.SEATS:
            with self.subTest(role=role):
                self.refused(self.prepare(role, project, 'tab closed'), lambda: len(self.orca.live))


class HalfDoneStartTests(RoleReadTests):
    """A role whose new tab is there while a call after its creation got no answer: the next pass finishes that start."""

    test_no_read_without_an_answer_ends_the_tries = test_a_refused_read_is_an_answer = None
    test_a_list_that_is_not_complete_yet_never_ends_the_tries = test_no_scan_that_runs_out_of_time_ends_the_tries = None
    CASES = [(*seat, state) for seat in seats.OneRouteTests.SEATS for state in ('tab closed', 'tab closed, same boot')]

    def half_done(self, role, project, state='tab closed', **lost):
        made = self.prepare(role, project, state)
        self.waits(made[0])
        self.sweep(*made, **lost)
        row = self.record(role, project)
        self.assertEqual((row['state'], row['pending']['recovery'], self.count('create'), self.owed(made)[1]),
                         ('starting', True, 1, True))
        return made

    def record(self, role, project):
        return self.bench.records.get(role, project)

    def count(self, verb):
        return sum(words[1] == verb for words in self.orca.calls)

    def owed(self, made):
        row = restart.start_result(made[0], START)
        return [seat['code'] for seat in row['owed']], row['again']

    def test_the_next_pass_finishes_it_in_its_one_tab(self):
        for role, project, state in self.CASES:
            made = self.half_done(role, project, state, lose=('terminal', 'show'))
            self.assertEqual(self.count('run-use'), 0)
            self.sweep(*made)
            row = self.record(role, project)
            self.assertEqual((self.owed(made), row['state'], row['pending'], row['terminal']),
                             (([], False), 'running', None, next(iter(self.orca.live))))
            self.assertEqual((self.count('create'), self.count('run-use'), len(self.orca.panes)), (1, 1, 1))

    def test_only_a_start_that_the_recovery_began_on_this_orca_start_is_finished(self):
        def by_hand(made, role, project):
            self.bench.records.change(role, project, lambda row: row['pending'].pop('recovery'))

        def earlier(made, role, project):
            made[0].update_state(lambda state: state['boot_resume'].update(start='b' * 32))

        def not_awaited(made, role, project):
            made[0].update_state(lambda state: state['boot_resume'].update(waiting_seats=[]))

        for case in (by_hand, earlier, not_awaited):
            for role, project in seats.OneRouteTests.SEATS:
                made = self.half_done(role, project, lose=('terminal', 'show'))
                case(made, role, project)
                before = self.record(role, project)
                self.waits(made[0])
                self.sweep(*made)
                self.assertEqual(self.record(role, project), before, case.__name__)
                self.assertEqual((self.count('create'), self.count('run-use')), (1, 0), case.__name__)
                self.assertEqual((len(self.owed(made)[0]), self.owed(made)[1]), (1, False), case.__name__)

    def test_a_run_use_with_an_unknown_end_is_read_and_never_sent_again(self):
        for holder in ('this tab', 'nobody', 'another tab'):
            for role, project, state in self.CASES:
                made = self.half_done(role, project, state, lose=('orchestration', 'run-use'), taken=holder == 'this tab')
                self.assertIs(self.record(role, project)['pending']['run_use'], True)
                run = next(iter(self.orca.runs.values()))
                if holder != 'this tab':
                    run.update(coordinator_handle=None if holder == 'nobody' else 'term_other')
                self.sweep(*made)
                codes, again = self.owed(made)
                self.assertEqual((self.count('create'), self.count('run-use'), again), (1, 1, False), (role, holder))
                self.assertEqual((not codes, self.record(role, project)['state']),
                                 (True, 'running') if holder == 'this tab' else (False, 'starting'), (holder, codes))

    def test_a_run_use_lost_in_the_finishing_pass_is_read_once_more(self):
        for holder in ('this tab', 'nobody', 'another tab'):
            for role, project, state in self.CASES:
                made = self.half_done(role, project, state, lose=('terminal', 'show'))
                self.sweep(*made, lose=('orchestration', 'run-use'), taken=holder == 'this tab')
                self.assertEqual((self.owed(made), self.count('run-use')), ((['run_use_unverified'], True), 1), (role, holder))
                if holder != 'this tab':
                    next(iter(self.orca.runs.values())).update(
                        coordinator_handle=None if holder == 'nobody' else 'term_other')
                self.sweep(*made)
                codes, again = self.owed(made)
                self.assertEqual((self.count('create'), self.count('run-use'), again), (1, 1, False), (role, holder))
                self.assertEqual((not codes, self.record(role, project)['state']),
                                 (True, 'running') if holder == 'this tab' else (False, 'starting'), (holder, codes))

    def test_a_new_agent_that_proves_nothing_yet_gets_time_but_not_for_ever(self):
        """The agent needs seconds before Orca names it and /proc proves it. After the service's own time it is held."""
        for role, project, state in self.CASES:
            for late in (False, True):
                made = self.prepare(role, project, state)
                proved, self.up = roles._reopened_provider, False

                def provider(pane, **options):
                    if not self.up:
                        raise roles._rebind_hold('process_unverified', 'The exact pane has no unique provable running provider.')
                    return proved(pane, **options)

                with patch.object(roles, '_reopened_provider', provider):
                    self.waits(made[0])
                    for _ in range(2):
                        self.assertTrue(self.sweep(*made)[0])
                        self.assertEqual(self.owed(made), (['rebind_process_unverified'], True))
                    if late:
                        self.bench.records.change(role, project, lambda row: row['pending'].update(
                            create_sent=row['pending']['create_sent'] - roles.ROLE_START_SECONDS))
                        self.sweep(*made)
                        self.assertEqual(self.owed(made), (['rebind_process_unverified'], False))
                        self.assertEqual(self.sweep(*made), (False, []))
                    else:
                        self.up = True
                        self.sweep(*made)
                        self.assertEqual((self.owed(made), self.record(role, project)['state']), (([], False), 'running'))
                self.assertEqual((self.count('create'), len(self.orca.live)), (1, 1))

    def test_a_refusal_ends_the_tries_and_leaves_the_start_for_the_hand_command(self):
        for role, project in seats.OneRouteTests.SEATS:
            made = self.half_done(role, project, lose=('terminal', 'show'))
            before = self.record(role, project)
            self.sweep(*made, refuse=('worktree', 'show'))
            self.assertEqual((len(self.owed(made)[0]), self.owed(made)[1]), (1, False))
            self.assertEqual(self.sweep(*made), (False, []))
            self.assertEqual((self.record(role, project), self.count('create'), self.count('run-use')), (before, 1, 0))
            # A later pass, here for another seat, starts nothing, and still names the hand command.
            self.waits(made[0])
            self.sweep(*made)
            self.assertEqual(self.owed(made), (['role_start_unfinished'], False))
            row = next(row for row in made[0].state()['boot_resume']['owed'] if row['role'] == role)
            self.assertIn(' reconcile apply', row['command'])
            self.assertEqual((self.record(role, project), self.count('create'), self.count('run-use')), (before, 1, 0))


if __name__ == '__main__':
    unittest.main()
