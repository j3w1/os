"""#1304 R1.10: a coordinator starts only after its old tabs in that worktree are closed. Replays with invented names."""
from __future__ import annotations

import ast
import contextlib
import json
import io
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'kit/lib'))

import support  # noqa: E402,F401  (the suite's guard comes before any kit module)
import ce_coordinator_launch as cl  # noqa: E402
import ce_core as c  # noqa: E402
import ce_orca_status_prune as saved  # noqa: E402
import ce_roles_thin as roles  # noqa: E402
import test_coordinator_launch as launches  # noqa: E402
from test_coordinator_recovery_1166 import (  # noqa: E402
    CLAUDE, OTHER_SESSION, PANE, RUN, SESSION, CoordinatorDesk, _binding as desk_binding, write_receipt,
)
from test_seat_report import RT1  # noqa: E402
from test_seats_return_1304 import SleepingOrca, asleep  # noqa: E402

NOW = 1_797_300_000.0
OLD, NEW, SLEEPER = 'term_old1095', 'term_new1095', 'term_sleep1095'
OPEN = {'objective': 'issue-1095', 'state': 'open', 'run': 'run_1095', 'coordinator_refusals': []}
SOL = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}
NEON = {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'medium'}


class OneCoordinatorTabTests(unittest.TestCase):
    """Orca lists a sleeping tab as `exited`, without incarnationId and without a process."""

    def bench(self, *, live=True, old_route=None):
        """A coordinator worktree with the seat's own sleeping tab and, with `live`, its idle tab of the old model."""
        from test_coordinator_launch import LeadOrderedCoordinatorRouteSwitch1095Tests as Switch

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = pathlib.Path(temp.name)
        self.switch = Switch()
        self.wt, status, bins, old, receipt = self.switch._setup_env(root, old_route=old_route)
        base, self.closed, self.created, self.sent, _ = self.switch._make_harness(self.wt, old, bins)
        self.orca, self.events = SleepingOrca(None, 'rt-r110'), []
        self.proc = root / 'proc'
        self.proc.mkdir()
        self.row = asleep(self.orca.pane(SLEEPER, str(self.wt), tabId='tab-9', leafId='leaf-9',
                                         title='Coordinator │ sol/med'))
        if not live:
            base('terminal', 'close', '--terminal', OLD)
            self.closed.clear()

        def native(*argv, timeout=None, local=False):
            if argv[:2] == ('terminal', 'list'):
                rows = [*base(*argv)['terminals'], *(dict(row) for row in self.orca.panes.values())]
                return {'truncated': False, 'totalCount': len(rows), 'terminals': rows,
                        'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
            if argv[:2] == ('terminal', 'show') and argv[argv.index('--terminal') + 1] in self.orca.panes:
                return self.orca.orca(*argv)['result']
            if argv[:2] == ('agent', 'list'):
                return {'agents': [], 'truncated': False, 'totalCount': 0,
                        'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
            if argv[:2] in (('terminal', 'create'), ('terminal', 'close')):
                self.events.append((argv[1], sorted(self.orca.panes)))
            if argv[:2] == ('orchestration', 'run-show') and not live:
                return {'run': {'id': 'run_1095', 'coordinator_handle': None}}
            return base(*argv, timeout=timeout, local=local)

        plain = self.orca.orca

        def both(*words, **options):
            """The close proof reads the same tabs, the running coordinator's among them."""
            reply = plain(*words, **options)
            if words[:2] == ('terminal', 'list') and reply.get('ok'):
                rows = native(*words)['terminals']
                reply['result'].update(terminals=rows, totalCount=len(rows))
            return reply

        self.native, self.orca.orca = native, both
        for context in (patch.object(c, 'HOME', root), patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                        patch.object(roles, 'CLAUDE_STATUS_DIR', status), patch.object(cl, 'boot_id', return_value='boot-1095'),
                        patch.object(cl, 'PROC', self.proc), patch.object(cl, '_is_registered_repo', return_value=True),
                        patch.object(cl, '_preflight_coordinator_agy'), patch.object(cl, 'codex_runtime_paths', return_value=()),
                        patch.object(cl, '_LocalOrcaAdapter', lambda: self.orca),
                        patch.object(roles, '_reopened_provider', return_value=({'pid': 20, 'start_ticks': '2'}, ['codex'])),
                        patch.object(saved, '_as_owner', side_effect=lambda what: self.orca.saved_profile(what)),
                        patch('ce_roles_thin.agent_executable', side_effect=lambda agent: bins[agent])):
            context.start()
            self.addCleanup(context.stop)
        for tab in (old, dict(old, handle=SLEEPER, incarnationId='inc-before', ptyId='pty-before', tabId='tab-9',
                              leafId='leaf-9')):
            binding = {key: tab[key] for key in receipt['terminal']}
            self.assertTrue(cl.write_coordinator_launch(
                cl.coordinator_status_path(self.wt, tab['handle']), binding, receipt['process'], receipt['parent'],
                receipt['route'], receipt['placement'], receipt['pty'], receipt['executable'], exception_card=None,
                **({'objective': OPEN['objective'], 'run': OPEN['run']} if not live and tab is old else {})))

    def readers(self):
        import ce_quota_handoff as handoff

        config = dict(self.switch._pod_config(), path=str(handoff.POD_CONFIG_DEFAULT))
        quota = launches.BatchA5CoordinatorLaunchRegressionTests._healthy_quota(NOW)
        return dict(pod_status_reader=lambda _wt: dict(OPEN), pod_config_reader=lambda: config,
                    quota_reader=lambda: quota, claude_reader=lambda: None, now=NOW, native=self.native)

    def route_switch(self):
        return cl.resume_coordinator(self.wt, route='antigravity/gemini-4-neon/medium', wait_ms=0,
                                     words='j3w1 approved switching coordinator to neon med for #1095', lead_verifier=lambda _project: 'run_lead_dev',
                                     **self.readers())

    def other_model(self, **options):
        """Watch moves it to another provider after a refusal."""
        return cl.prepare_quota_resume(self.wt, objective='issue-1095', run_id='run_1095', refused_agent='codex',
                                       refused_reason='You have hit your usage limit.', prior_route=dict(SOL), **options, **self.readers())

    def watch_restart(self, **options):
        return cl.prepare_watch_restart_pane(self.wt, dict(roles.COORDINATOR_DEFAULT_ROUTES[1]), objective='issue-1095', run_id='run_1095', wait_ms=0,
                                             native=self.native, **options)

    def guarded_start(self, **options):
        """What `start --worktree` and `start-ready` call."""
        with patch.object(cl, '_worktree_open_objective_run', return_value=None):
            return cl.start_guarded_coordinator(self.wt, dict(roles.COORDINATOR_DEFAULT_ROUTES[1]), issue_number=1095, wait_ms=0, send_prompt=False,
                                                native=self.native, **options)

    CALLERS = (('route_switch', True), ('guarded_start', False))

    def each(self, check):
        for caller, live in self.CALLERS:
            with self.subTest(caller):
                self.bench(live=live)
                check(getattr(self, caller))

    def tabs(self):
        rows = self.native('terminal', 'list')['terminals']
        return sorted(row['handle'] for row in rows)

    def test_every_caller_closes_the_sleeping_tab_first_and_ends_with_exactly_one(self):
        def check(start):
            started = start()
            self.assertEqual((started['terminal']['handle'], self.tabs()), (NEW, [NEW]), started)
            self.assertEqual(self.orca.closed(), [SLEEPER])
            self.assertEqual([held for event, held in self.events if event == 'create'], [[]])

        self.each(check)

    def test_a_refused_close_starts_nothing_and_names_the_tab(self):
        def check(start):
            self.orca.on_close = lambda _words: self.orca.reply()
            with self.assertRaises(cl.Refused) as refused:
                start()
            self.assertEqual((refused.exception.code, self.created, self.sent), ('coordinator_old_tab_open', [], []))
            self.assertIn(SLEEPER, refused.exception.detail)

        self.each(check)

    def test_a_refused_close_leaves_the_running_coordinator_alone(self):
        self.bench()
        self.orca.on_close = lambda _words: self.orca.reply()
        with self.assertRaises(cl.Refused) as refused:
            self.route_switch()
        self.assertEqual((refused.exception.code, self.closed, self.created), ('coordinator_old_tab_open', [], []))
        self.assertEqual(self.tabs(), [OLD, SLEEPER])

    def by_watch(self):
        """The three starts that Watch's owner unit makes."""
        return (('restart', self.watch_restart), ('quota move', self.other_model),
                ('ready issue', lambda **options: self.guarded_start(prepare_only=True, **options)))

    def test_a_start_by_watch_opens_nothing_beside_a_tab_that_watch_has_not_looked_at(self):
        """Watch's unit has its own PID view: there every tab looks ended and no shell looks idle (review a2.2, a2.3)."""
        for name, start in self.by_watch():
            for woken in (False, True):
                with self.subTest(name, woken=woken):
                    self.bench(live=False)
                    if woken:
                        self.row.update(connected=True, verdict='live', agentIdentity=None, incarnationId='inc-9', ptyId='pty-9')
                    with patch.object(roles, 'prove_tab_unused', side_effect=AssertionError('a proof without a view')), \
                            patch.object(roles, 'require_idle_shell', side_effect=AssertionError('a proof without a view')):
                        with self.assertRaises(cl.Refused) as refused:
                            start()
                        self.assertEqual((refused.exception.code, self.orca.closed(), self.closed, self.created),
                                         ('coordinator_tabs_unseen', [], [], []))
                        self.assertTrue(refused.exception.nothing_started)
                        self.assertEqual(start(seen=(SLEEPER,))['terminal']['handle'], NEW)
                        self.assertEqual((self.orca.closed(), self.closed), ([], []))

    def test_a_quota_move_that_meets_an_unseen_tab_leaves_the_running_coordinator_alone(self):
        self.bench()
        with self.assertRaises(cl.Refused) as refused:
            self.other_model(prior_handle=OLD)
        self.assertEqual((refused.exception.code, refused.exception.nothing_started, self.closed, self.created),
                         ('coordinator_tabs_unseen', True, [], []))
        self.assertEqual(self.tabs(), [OLD, SLEEPER])

    def watch(self):
        """Watch itself, with this bench's Orca and its own processes; its owner unit is `unit`."""
        import ce_monitor as mon

        store = mon.st.Store(self.wt.parents[2] / 'admin')
        store.root.mkdir(mode=0o700)
        monitor = mon.Monitor(root=self.wt.parents[2], store=store)
        self.now = 1_800_000_000.0
        monitor.clock = lambda: self.now
        for context in (patch.object(monitor, '_watch_control_active', return_value=(True, {})),
                        patch.object(monitor, '_dev_os_lead_run', return_value='run_lead'),
                        patch('ce_admin_fam_pod.Native', lambda _project, store=None: self.orca)):
            context.start()
            self.addCleanup(context.stop)
        return monitor, lambda: mon.watch_change(store, lambda watch: [dict(row) for row in watch['rows'].values()])

    def unit(self, start, turns):
        """The owner unit with the real start of this job; `turns` hears whether the next job got its turn too."""
        def answer(_code, lead_run, *args, timeout):
            look = json.loads(args[1]) if len(args) == 2 else {'seen': [], 'skip': []}
            if 'issue-1095' in look['skip']:
                turns.append('next job')
                return {'ok': True, 'state': 'none'}
            try:
                turns.append(start(seen=tuple(look['seen']))['terminal']['handle'])
            except cl.Refused as refused:
                return {'ok': False, 'code': refused.code, 'unseen': {'job': 'issue-1095', 'worktree': str(self.wt)}}
            return {'ok': True, 'state': 'none'}
        return answer

    def test_watch_closes_the_sleeping_tab_itself_and_the_start_ends_with_one_tab(self):
        for name, start in self.by_watch():
            with self.subTest(name):
                self.bench(live=False)
                monitor, mails = self.watch()
                sweep = monitor._watch_start_ready if name == 'ready issue' else monitor._watch_restart_stopped
                with patch.object(monitor, '_watch_ready_unit', side_effect=self.unit(start, turns := [])):
                    self.assertEqual(sweep(8), {'ok': True, 'state': 'none'})
                self.assertEqual((turns, self.orca.closed(), self.tabs(), mails()), ([NEW], [SLEEPER], [NEW], []))

    def test_a_tab_that_cannot_be_closed_opens_nothing_in_ten_sweeps_mails_once_and_stops_nobody_else(self):
        for name, start in self.by_watch():
            with self.subTest(name):
                self.bench(live=False)
                self.orca.on_close = lambda _words: self.orca.reply()
                monitor, mails = self.watch()
                sweep = monitor._watch_start_ready if name == 'ready issue' else monitor._watch_restart_stopped
                with patch.object(monitor, '_watch_ready_unit', side_effect=self.unit(start, turns := [])):
                    for _ in range(10):
                        sweep(8)
                        self.now += 300
                    self.assertEqual((turns, self.created, self.tabs()), (['next job'] * 10, [], [SLEEPER]))
                    mail, = mails()
                    self.assertEqual(mail['to'], 'run:run_lead')
                    for words in ('issue-1095', SLEEPER, str(self.wt), 'looks again in the next sweeps'):
                        self.assertIn(words, mail['subject'] + mail['body'])
                    self.orca.on_close = None           # Somebody clears the tab: the same job starts in the next sweep.
                    sweep(8)
                self.assertEqual((turns[10:], self.tabs(), len(mails())), ([NEW], [NEW], 1))

    def test_stuck_jobs_never_keep_the_sweeps_from_the_job_behind_them(self):
        """Review a1.3: slow calls end a sweep early, so the next one goes on behind the jobs already looked at."""
        for slow in (10, 25, 61, 119):
            with self.subTest(seconds_per_call=slow):
                self.bench(live=False)
                monitor, mails = self.watch()
                clock, started = [0.0], []

                def unit(_code, _lead, *args, timeout):
                    clock[0] += slow
                    self.assertGreaterEqual(timeout, 60)
                    skip = json.loads(args[1])['skip'] if len(args) == 2 else []
                    stuck = [number for number in range(1, 7) if f'issue-{number}' not in skip]
                    if not stuck:
                        started.append('healthy')
                        return {'ok': True, 'state': 'none'}
                    return {'ok': False, 'code': 'coordinator_tabs_unseen', 'unseen': {
                        'job': f'issue-{stuck[0]}', 'worktree': str(self.wt.parent / f'issue-{stuck[0]}')}}

                def look(worktree, *_args, **_named):
                    clock[0] += 3
                    return {'tabs': ['term_' + pathlib.Path(worktree).name], 'code': 'coordinator_active', 'detail': 'x'}

                with patch('ce_monitor.time.monotonic', side_effect=lambda: clock[0]), \
                        patch.object(monitor, '_watch_ready_unit', side_effect=unit), \
                        patch.object(monitor, '_look_for_old_tabs', side_effect=look):
                    for _ in range(7):
                        monitor._watch_restart_stopped(8)
                        self.now += 300
                self.assertTrue(started)
                self.assertEqual(len(mails()), 6)

    def test_a_tab_left_at_a_removed_folder_is_still_found(self):
        """Orca answers `selector_not_found` for the path of a folder that is gone (review a1)."""
        self.bench(live=False)
        self.orca.on_close = lambda _words: self.orca.reply()
        plain = self.orca.orca

        def without_the_folder(*words, **options):
            if words[:3] == ('terminal', 'list', '--worktree'):
                return {'ok': False, 'error': {'code': 'selector_not_found'}}
            return plain(*words, **options)

        self.orca.orca = without_the_folder
        monitor, _ = self.watch()
        looked = monitor._look_for_old_tabs(self.wt, 'os')
        self.assertEqual(looked['tabs'], [SLEEPER], looked)
        self.assertIn(SLEEPER, looked['detail'])

    def test_a_new_folder_with_a_tab_is_always_named_however_long_the_call_took(self):
        self.bench(live=False)
        monitor, mails = self.watch()
        clock = [0.0]

        def unit(_code, _lead, *args, timeout):
            clock[0] += 119
            return {'ok': True, 'state': 'none'} if args else {'ok': False, 'code': 'coordinator_tabs_unseen', 'unseen': {
                'job': 'issue-1095', 'worktree': str(self.wt), 'made': True}}

        with patch('ce_monitor.time.monotonic', side_effect=lambda: clock[0]), \
                patch.object(monitor, '_watch_ready_unit', side_effect=unit):
            monitor._watch_start_ready(8)
        mail, = mails()
        self.assertIn('Watch had just made this folder', mail['body'])

    def test_the_mail_names_only_the_tab_in_the_way_and_comes_once_beside_any_other_tab(self):
        self.bench(live=False)
        self.orca.on_close = lambda _words: self.orca.reply()
        monitor, mails = self.watch()
        with patch.object(monitor, '_watch_ready_unit', side_effect=self.unit(dict(self.by_watch())['restart'], [])):
            for number in range(3):
                self.orca.panes.pop(f'term_worker{number - 1}', None)
                self.orca.pane(f'term_worker{number}', str(self.wt), tabId=f'tab-w{number}', leafId=f'leaf-w{number}')
                monitor._watch_restart_stopped(8)
                self.now += 300
        mail, = mails()
        self.assertIn(SLEEPER, mail['body'])
        self.assertNotIn('term_worker', mail['body'])

    def test_a_coordinator_started_by_hand_after_the_mail_is_never_named_as_in_the_way(self):
        """Review a2.3: the lead follows the mail, so the next look finds the healthy new seat."""
        self.bench(live=False)
        self.orca.on_close = lambda _words: self.orca.reply()
        monitor, mails = self.watch()
        with patch.object(monitor, '_watch_ready_unit', side_effect=self.unit(dict(self.by_watch())['restart'], [])):
            monitor._watch_restart_stopped(8)
            self.assertEqual(len(mails()), 1)
            self.orca.on_close = None
            self.guarded_start()
            self.assertEqual(self.tabs(), [NEW])
            for _ in range(3):
                self.now += 300
                monitor._watch_restart_stopped(8)
            self.now += 1800                    # Long after the first mail, one read of Orca fails: no mail about that.
            with patch.object(monitor, '_look_for_old_tabs',
                              return_value={'tabs': [], 'code': 'watch_orca_unproved', 'detail': 'x'}):
                monitor._watch_restart_stopped(8)
        mail, = mails()
        self.assertNotIn(NEW, mail['body'])
        self.assertEqual((self.tabs(), len(self.created)), ([NEW], 1))

    def test_a_look_that_fails_opens_nothing_and_is_mailed_only_when_it_lasts(self):
        self.bench(live=False)
        monitor, mails = self.watch()
        with patch.object(monitor, '_watch_ready_unit', side_effect=self.unit(dict(self.by_watch())['restart'], turns := [])), \
                patch.object(monitor, '_look_for_old_tabs', return_value={'tabs': [], 'code': 'watch_orca_unproved', 'detail': 'x'}):
            for _ in range(6):
                monitor._watch_restart_stopped(8)
                self.now += 300
            self.assertEqual((turns, self.created, mails()), (['next job'] * 6, [], []))
            monitor._watch_restart_stopped(8)
        self.assertEqual(len(mails()), 1)

    def test_watch_never_closes_a_tab_with_typed_text_a_draft_or_a_running_turn(self):
        live = dict(connected=True, verdict='live', incarnationId='inc-9', ptyId='pty-9')
        for name, facts in (('running turn', dict(live, agentIdentity='codex')),
                            ('draft', dict(live, agentIdentity='codex', draft='half a sentence', pendingInput=True)),
                            ('typed text in a shell', dict(live, agentIdentity=None, preview='% rm half-typed'))):
            for start_name, start in self.by_watch():
                with self.subTest(name, start=start_name):
                    self.bench(live=False)
                    self.row.update(facts)
                    self.orca.before['terminal', 'read'] = lambda words: self.orca.reply(terminal={
                        'handle': SLEEPER, 'source': 'screen', 'status': 'running', 'tail': [facts.get('preview', '')]})
                    monitor, mails = self.watch()
                    with patch.object(monitor, '_watch_ready_unit', side_effect=self.unit(start, turns := [])):
                        monitor._watch_restart_stopped(8)
                    self.assertEqual((turns, self.orca.closed(), self.closed, self.created, self.tabs()),
                                     (['next job'], [], [], [], [SLEEPER]))
                    self.assertEqual(len(mails()), 1)

    def test_before_a_quota_move_watch_closes_the_older_tab_and_leaves_the_running_one(self):
        self.bench()
        monitor, _ = self.watch()
        looked = monitor._look_for_old_tabs(self.wt, 'os', beside=OLD)
        self.assertEqual((sorted(looked['tabs']), looked.get('code')), ([OLD, SLEEPER], None), looked)
        self.assertEqual((self.orca.closed(), self.closed, self.tabs()), ([SLEEPER], [], [OLD]))
        self.assertEqual(self.other_model(prior_handle=OLD, seen=tuple(looked['tabs']))['terminal']['handle'], NEW)
        self.assertEqual(self.tabs(), [NEW])

    def test_a_tab_that_wakes_between_the_proof_and_the_close_stays_and_nothing_starts(self):
        def check(start):
            real = roles.prove_tab_unused

            def wakes(*args, **options):
                real(*args, **options)
                self.row.update(connected=True, verdict='live', agentIdentity='codex', incarnationId='inc-9', ptyId='pty-9')

            with patch.object(roles, 'prove_tab_unused', wakes), self.assertRaises(cl.Refused) as refused:
                start()
            self.assertEqual((self.orca.closed(), self.created, self.sent), ([], [], []), refused.exception.detail)

        self.each(check)

    def test_no_other_tab_is_closed_and_a_sleeping_one_without_proof_stops_the_start(self):
        self.bench(live=False)
        self.orca.pane('term_worker-1', str(self.wt), tabId='tab-w', leafId='leaf-w', agentIdentity='claude', title='Builder │ x')
        self.orca.pane('term_shell-1', str(self.wt), tabId='tab-s', leafId='leaf-s', agentIdentity=None, title='zsh')
        asleep(self.orca.pane('term_sample-1', '/elsewhere', worktreeId='wt-sample', tabId='tab-c', leafId='leaf-c'))
        for name, title in (('worker-2', '../fix-forms'), ('shell-2', ''), ('other-1', 'Coordinator │ sol/med')):
            asleep(self.orca.pane('term_' + name, str(self.wt), tabId='tab-' + name, leafId='leaf-' + name, title=title))
        self.orca.conversations['tab-other-1:leaf-other-1'] = '99999999-9999-4999-8999-999999999999'
        self.assertEqual(self.guarded_start()['terminal']['handle'], NEW)
        self.assertEqual(self.orca.closed(), [SLEEPER])
        self.bench(live=False)
        asleep(self.orca.pane('term_unknown-1', str(self.wt), tabId='tab-u', leafId='leaf-u', title='Coordinator │ sol/med'))
        with self.assertRaises(cl.Refused) as refused:
            self.guarded_start()
        self.assertIn('term_unknown-1', refused.exception.detail)
        self.assertEqual(self.created, [])

    def test_a_second_coordinator_tab_that_opens_beside_the_new_one_stops_the_command(self):
        self.bench(live=False)
        base = self.native

        def native(*argv, **options):
            out = base(*argv, **options)
            if argv[:2] == ('terminal', 'create'):
                self.orca.pane(SLEEPER, str(self.wt), tabId='tab-9', leafId='leaf-9', agentIdentity='codex')
            return out

        self.native = native
        with self.assertRaises(cl.Refused) as refused:
            self.guarded_start()
        self.assertEqual((refused.exception.code, self.sent, self.closed), ('coordinator_active', [], [NEW]))

    def test_a_waking_tab_without_a_named_agent_stops_the_start_and_a_proved_idle_shell_does_not(self):
        """Orca shows a woken pane before it names its agent (review a1.1)."""
        def woken(shell):
            def check(start):
                self.row.update(connected=True, verdict='live', agentIdentity=None, incarnationId='inc-9', ptyId='pty-9')
                with patch.object(roles, 'require_idle_shell', side_effect=shell):
                    if shell is None:
                        self.assertEqual((start()['terminal']['handle'], self.tabs()), (NEW, sorted([NEW, SLEEPER])))
                        return
                    with self.assertRaises(cl.Refused) as refused:
                        start()
                self.assertEqual((self.created, self.sent, self.orca.closed()), ([], [], []), refused.exception.code)
                self.assertIn(SLEEPER, refused.exception.detail)
                self.assertTrue(refused.exception.nothing_started)
            return check

        self.each(woken(roles.RoleProblem('held', 'shell_not_idle', 'A process runs in the pane.')))
        self.each(woken(None))

    def test_a_shell_left_by_an_ended_coordinator_never_stops_a_start(self):
        def check(start):
            self.row.update(connected=True, verdict='live', agentIdentity=None, incarnationId='inc-before', ptyId='pty-before')
            with patch.object(roles, 'require_idle_shell', side_effect=AssertionError('not asked')):
                self.assertEqual(start()['terminal']['handle'], NEW)

        self.each(check)

    def test_a_plain_resume_of_an_idle_coordinator_closes_its_older_tab_or_names_it(self):
        """Reusing the open coordinator is a start too (review a1.4)."""
        for refused_close in (False, True):
            with self.subTest(refused_close=refused_close):
                self.bench(old_route=roles.COORDINATOR_DEFAULT_ROUTES[1])
                if refused_close:
                    self.orca.on_close = lambda _words: self.orca.reply()
                    with self.assertRaises(cl.Refused) as refused:
                        cl.resume_coordinator(self.wt, wait_ms=0, **self.readers())
                    self.assertEqual((refused.exception.code, self.tabs()), ('coordinator_old_tab_open', [OLD, SLEEPER]))
                    self.assertIn(SLEEPER, refused.exception.detail)
                else:
                    resumed = cl.resume_coordinator(self.wt, wait_ms=0, **self.readers())
                    self.assertEqual((resumed['ok'], resumed['reused'], self.tabs()), (True, True, [OLD]), resumed)
                self.assertEqual((self.created, self.closed), ([], []))

    def test_a_sleeping_coordinator_with_an_older_tab_is_left_to_the_recovery(self):
        """Orca's wake would open every tab of the worktree, and the coordinator without its settings."""
        for refused_close in (False, True):
            with self.subTest(refused_close=refused_close):
                self.bench(live=False)
                early = asleep(self.orca.pane('term_early1095', str(self.wt), tabId='tab-e', leafId='leaf-e', title='Coordinator'))
                mine = json.loads(cl.coordinator_status_path(self.wt, SLEEPER).read_text())
                binding = dict(mine['terminal'], handle=early['handle'], tabId='tab-e', leafId='leaf-e')
                self.assertTrue(cl.write_coordinator_launch(
                    cl.coordinator_status_path(self.wt, early['handle']), binding, mine['process'], mine['parent'],
                    mine['route'], mine['placement'], mine['pty'], mine['executable'], exception_card=None))
                if refused_close:
                    self.orca.on_close = lambda _words: self.orca.reply()
                plain, woken = self.native, []

                def native(*argv, **options):
                    if argv[:2] == ('agent', 'list'):
                        return dict(plain(*argv, **options), agents=[{'state': 'sleeping'}], totalCount=1)
                    if argv[:2] == ('worktree', 'activate'):
                        woken.append(self.tabs())
                        raise OSError('the replay ends at the wake')
                    return plain(*argv, **options)

                self.native = native
                with patch.object(cl, '_find_sleeping_terminal_agents', return_value=[{'paneKey': 'tab-9:leaf-9'}]), \
                        patch.object(cl, '_run_coordinator_binding', return_value=(None, 'tab-9:leaf-9')), \
                        self.assertRaises(cl.Refused) as refused:
                    cl.resume_coordinator(self.wt, wait_ms=0, **self.readers())
                self.assertEqual(refused.exception.code, 'coordinator_asleep')
                self.assertIn('host orca resume-owed apply', refused.exception.detail)
                self.assertEqual((woken, self.created, self.closed), ([], [], []))
                self.assertEqual(sorted(self.tabs()), sorted([SLEEPER, early['handle']]))

    def test_a_new_tab_that_cannot_be_closed_again_is_named_and_never_counts_as_nothing_started(self):
        """Otherwise an automatic start would open another one with every pass."""
        for closes in (True, False):
            with self.subTest(closes=closes):
                self.bench(live=False)
                plain = self.native

                def native(*argv, **options):
                    if argv[:2] == ('terminal', 'list') and self.created:
                        raise OSError('no answer after the create')
                    if argv[:2] == ('terminal', 'close') and NEW in argv and not closes:
                        raise OSError('no answer to the close')
                    return plain(*argv, **options)

                self.native = native
                with self.assertRaises(cl.Refused) as refused:
                    self.guarded_start()
                self.assertEqual((refused.exception.nothing_started, NEW in refused.exception.detail, self.sent),
                                 (closes, not closes, []))

    def test_a_slow_close_leaves_the_start_its_own_time(self):
        """Right after an Orca start the host is busy: the close may take longer than the whole start may (review a3)."""
        self.bench(live=False)
        late, real, plain = [0], time.monotonic, self.orca.orca

        def slow(*words, **options):
            if words[:2] == ('terminal', 'close'):
                late[0] = cl.COORDINATOR_RECEIPT_TIMEOUT + 1
            return plain(*words, **options)

        self.orca.orca = slow
        with patch.object(cl.time, 'monotonic', side_effect=lambda: real() + late[0]):
            self.assertEqual((self.guarded_start()['terminal']['handle'], self.tabs()), (NEW, [NEW]))

    def test_a_count_that_runs_out_of_time_closes_the_empty_tab_and_can_be_tried_again(self):
        self.bench(live=False)
        plain, late, real = self.native, [0], time.monotonic

        def native(*argv, **options):
            out = plain(*argv, **options)
            if argv[:2] == ('terminal', 'show') and NEW in argv:
                late[0] = cl.COORDINATOR_RECEIPT_TIMEOUT + 1
            return out

        self.native = native
        with patch.object(cl.time, 'monotonic', side_effect=lambda: real() + late[0]):
            with self.assertRaises(cl.Refused) as refused:
                self.guarded_start()
        self.assertEqual((refused.exception.code, refused.exception.nothing_started, self.closed, self.sent),
                         ('terminal_inventory_unavailable', True, [NEW], []))

    def test_an_unreadable_tab_list_starts_nothing(self):
        self.bench(live=False)
        with patch.object(cl, '_worktree_coordinator_panes', return_value=[]):
            base = self.native
            self.native = lambda *argv, **options: {} if argv[:2] == ('terminal', 'list') else base(*argv, **options)
            with self.assertRaises(cl.Refused) as refused:
                self.guarded_start()
        self.assertEqual((refused.exception.code, self.created), ('terminal_inventory_unavailable', []))

    def test_only_one_function_opens_a_coordinator_tab_and_a_plain_start_is_refused(self):
        tree = ast.parse(pathlib.Path(cl.__file__).read_text())
        opens = {function.name for function in tree.body if isinstance(function, ast.FunctionDef)
                 for call in ast.walk(function) if isinstance(call, ast.Call)
                 and [getattr(word, 'value', None) for word in call.args if isinstance(word, ast.Constant)][:2] == ['terminal', 'create']}
        self.assertEqual({name for name in opens if 'analyst' not in name and 'designer' not in name},
                         {'_launch_coordinator_pane'})
        said = io.StringIO()
        with patch('os.execve') as execute, contextlib.redirect_stderr(said):
            self.assertEqual(cl.main(['start', *SOL.values()]), cl.USAGE)
        execute.assert_not_called()
        self.assertIn('start --worktree WORKTREE codex gpt-6.2-sol medium', said.getvalue())

    def test_an_analyst_still_starts_without_a_worktree_and_without_a_ticket(self):
        class Reached(Exception):
            """The first step after the rule."""

        for form in ([], ['--resume'], ['--relaunch']):
            with self.subTest(form), patch('ce_lead_tasks.excluded', side_effect=Reached), self.assertRaises(Reached):
                cl.start(['--role', 'analyst', '--repo', 'pod', '--task', 'topic-a', *form, 'claude', 'claude-opus-5-6', 'high'])


class RecoveryKeepsOneTabTests(CoordinatorDesk):
    """The recovery after an Orca start keeps the same rule (reviews a1.2 and a1.3)."""

    def older(self):
        """A sleeping tab of an earlier job in the same worktree, with its own receipt and conversation."""
        self.desk.pane('term_early-1', str(self.worktree), connected=False, agentIdentity=None, incarnationId=None, ptyId=None,
                       verdict='exited', orphaned=False, writable=False, tabId='tab-e', leafId='leaf-e')
        binding = dict(desk_binding('term_early-1', str(self.worktree)), tabId='tab-e', leafId='leaf-e')
        write_receipt(self.worktree, binding, CLAUDE, provider_session=OTHER_SESSION, objective='issue-900', run='run_early900')

    def test_a_tab_that_cannot_be_closed_leaves_the_running_coordinator_running(self):
        self.restored()
        self.older()
        self.desk.before[('terminal', 'close')] = lambda _words: {
            'ok': False, 'outage': False, 'code': 'terminal_close_failed', '_meta': {'runtimeId': RT1}}
        _, item = self.recover()
        self.assertEqual((item['status'], self.desk.sent(), self.created()), ('held', [], []), item)
        self.assertIn('term_early-1', item['message'])
        self.assertIn(PANE, self.desk.processes)

    def test_the_older_tab_goes_first_and_then_the_coordinator_restarts_behind_its_fence(self):
        self.restored()
        self.older()
        _, item = self.recover()
        self.assertBack(item, 'fenced_in_place')
        self.assertEqual((self.desk.closed(), list(self.desk.panes)), (['term_early-1'], [PANE]))
        self.assertEqual(item['closed_restored_tabs'], ['term_early-1'])

    def test_a_count_that_gets_no_answer_after_the_create_leaves_no_empty_tab(self):
        self.desk.run(RUN, OLD, 4, 'tab-old:leaf-old')
        self.receipt(OLD, provider_session=SESSION, objective='issue-1166', run=RUN)
        lost = []

        def listing(_words):
            if self.created() and not lost:
                lost.append(True)
                return {'ok': False, 'outage': True, 'code': 'runtime_unavailable'}
            return None

        self.desk.before[('terminal', 'list')] = listing
        _, item = self.recover()
        self.assertEqual((item['status'], item.get('waiting'), lost, list(self.desk.panes)), ('held', True, [True], []), item)
        _, item = self.recover()
        self.assertBack(item, 'fenced_session_resumed')
        self.assertEqual(list(self.desk.panes), [item['handle']])


if __name__ == '__main__':
    unittest.main()
