"""#1370: a tab closed by hand counts as closed at once (Analyst and lead) using one shared proof. Mocked: no live Orca."""
import contextlib
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'kit/lib'), str(ROOT / 'tests')]

import support  # noqa: E402,F401  (the suite's guard comes before any kit module)
import om_coordinator_launch as coord  # noqa: E402
import om_pod_reads  # noqa: E402
import om_roles_thin as roles  # noqa: E402
from om_admin_store import canonical  # noqa: E402
import test_analysts_return_1304 as analysts  # noqa: E402
import test_codex_gemini_analysts_1305 as analysts1305  # noqa: E402
import test_coordinator_launch as launches  # noqa: E402
import test_coordinator_recovery_1166 as coordinators  # noqa: E402
import test_roles_thin as standing  # noqa: E402


def orca_14322_closed_row(pane, **changes):
    """Exact Orca 1.4.322 `terminal show` row for a tab closed by hand: orphaned, no folder, tab/leaf rewritten."""
    pty = f"{pane.get('worktreeId', 'wt-1')}@@deadbeef"
    return {
        **pane,
        'ptyId': pty,
        'orphaned': True,
        'connected': False,
        'writable': False,
        'worktreePath': '',
        'branch': '',
        'tabId': 'pty:' + pty,
        'leafId': 'pty:' + pty,
        'lastOutputAt': 1798209013867,
        'exitCause': {'kind': 'operator_close'},
        'executionHostId': 'local',
        'paneRuntimeId': -1,
        'rendererGraphEpoch': 0,
        **changes,
    }


def orca_14322_closed_reply(pane, *, runtime='rt-1', **changes):
    return {
        'id': 'req-closed-14322',
        'ok': True,
        'result': {'terminal': orca_14322_closed_row(pane, **changes)},
        '_meta': {'runtimeId': runtime},
    }


# Each of these is a tab that sleeps, crashed, lost its connection, or gave an unclear Orca answer.
UNCLEAR_ANSWERS = {
    'only disconnected': dict(orphaned=False, exitCause=None),
    'disconnected after a close, still in workspace': dict(orphaned=False),
    'orphaned without exitCause': dict(exitCause=None),
    'orphaned after signal crash': dict(exitCause={'kind': 'signal'}),
    'still connected': dict(connected=True),
    'still writable': dict(writable=True),
    'writable omitted': dict(writable=None),
    'remote host': dict(executionHostId='laptop-2'),
    'different incarnation': dict(incarnationId='inc-other'),
    'incarnation omitted': dict(incarnationId=None),
}


class ClosedTabRuleTests(unittest.TestCase):
    """One shared proof in om_roles_thin: Orca 1.4.322 replay, unclear answers, missing facts, live/unreadable procs."""

    PANE = dict(
        handle='term_a', incarnationId='inc-a', worktreeId='wt-1', worktreePath='/lab',
        tabId='tab-a', leafId='leaf-a', executionHostId='local',
    )

    def _fake_proc(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        proc = root / 'proc'
        proc.mkdir()
        exe = root / 'claude'
        exe.touch()
        return root, proc, exe

    def _add_proc(self, proc, pid, *, exe, cmdline, environ, cwd):
        path = proc / str(pid)
        path.mkdir()
        (path / 'stat').write_text(
            f'{pid} (proc) S 1 {pid} {pid} 0 {pid}' + ' 0' * 11 + ' 1 0 550'
        )
        (path / 'cgroup').write_text('0::/om.slice/om-workloads.slice/orca-serve.service\n')
        (path / 'cwd').symlink_to(cwd, target_is_directory=True)
        (path / 'exe').symlink_to(exe)
        (path / 'cmdline').write_bytes(b'\0'.join(os.fsencode(a) for a in cmdline) + b'\0')
        (path / 'environ').write_bytes(b'\0'.join(os.fsencode(w) for w in environ) + (b'\0' if environ else b''))
        (path / 'fd').mkdir()
        task = path / 'task' / str(pid)
        task.mkdir(parents=True)
        (task / 'children').write_bytes(b'')
        return path

    def test_single_shared_proof_exists_and_no_second_helper_remains(self):
        self.assertFalse(hasattr(coord, '_orphaned_closed_terminal'))
        self.assertTrue(callable(roles.operator_closed_reason))
        self.assertTrue(callable(roles.tab_closed_reason))

    def test_real_orca_14322_closed_reply_counts_as_closed_and_uses_saved_pane_key(self):
        reply = orca_14322_closed_reply(self.PANE)
        with patch.object(roles, 'prove_tab_unused') as used:
            self.assertIsNone(roles.tab_closed_reason(reply, 'rt-1', 'term_a', incarnation='inc-a', pane_key='tab-a:leaf-a'))
            self.assertTrue(roles.tab_closed(reply, 'rt-1', 'term_a', incarnation='inc-a', pane_key='tab-a:leaf-a'))
        self.assertEqual(used.call_args.args[0], {'handle': 'term_a', 'tabId': 'tab-a', 'leafId': 'leaf-a'})

    def test_unclear_orca_answers_hold(self):
        for name, change in UNCLEAR_ANSWERS.items():
            with self.subTest(name), patch.object(roles, 'prove_tab_unused'):
                reply = orca_14322_closed_reply(self.PANE, **change)
                self.assertFalse(roles.tab_closed(reply, 'rt-1', 'term_a', incarnation='inc-a', pane_key='tab-a:leaf-a'))
                self.assertIsNotNone(roles.tab_closed_reason(
                    reply, 'rt-1', 'term_a', incarnation='inc-a', pane_key='tab-a:leaf-a'))
        reply = orca_14322_closed_reply(self.PANE)
        with patch.object(roles, 'prove_tab_unused'):
            self.assertFalse(roles.tab_closed(reply, 'rt-other', 'term_a', incarnation='inc-a', pane_key='tab-a:leaf-a'))
            self.assertFalse(roles.tab_closed(reply, None, 'term_a', incarnation='inc-a', pane_key='tab-a:leaf-a'))
            self.assertFalse(roles.tab_closed(
                orca_14322_closed_reply(self.PANE, handle='term_b'), 'rt-1', 'term_a',
                incarnation='inc-a', pane_key='tab-a:leaf-a'))
            self.assertFalse(roles.operator_closed(
                orca_14322_closed_row(self.PANE, handle=None), None, incarnation='inc-a', pane_key='tab-a:leaf-a'))

    def test_missing_recorded_incarnation_or_pane_key_holds_and_names_missing_fact(self):
        reply = orca_14322_closed_reply(self.PANE)
        with patch.object(roles, 'prove_tab_unused'):
            for facts, expected in (
                ({'incarnation': None, 'pane_key': 'tab-a:leaf-a'}, ('incarnation',)),
                ({'incarnation': '', 'pane_key': 'tab-a:leaf-a'}, ('incarnation',)),
                ({'incarnation': 'inc-a', 'pane_key': None}, ('pane_key',)),
                ({'incarnation': 'inc-a', 'pane_key': ':'}, ('pane_key',)),
                ({'incarnation': 'inc-a', 'pane_key': 'tab-a:'}, ('pane_key',)),
                ({'incarnation': None, 'pane_key': None}, ('incarnation', 'pane_key')),
            ):
                with self.subTest(facts):
                    reason = roles.tab_closed_reason(reply, 'rt-1', 'term_a', **facts)
                    self.assertIsNotNone(reason)
                    for fact in expected:
                        self.assertIn(fact, reason)

    def test_living_process_holds_and_names_pid(self):
        session = '11111111-2222-4333-8444-555555555555'
        for case, pid, cmdline, environ in (
            ('handle', 411, ['zsh'], ['ORCA_TERMINAL_HANDLE=term_a']),
            ('pane_key', 412, ['sleep', '9'], ['ORCA_PANE_KEY=tab-a:leaf-a']),
            ('conversation', 413, ['claude', '--resume', session], []),
        ):
            with self.subTest(case):
                root, proc, exe = self._fake_proc()
                self._add_proc(proc, pid, exe=exe, cmdline=cmdline, environ=environ, cwd=root)
                reply = orca_14322_closed_reply(self.PANE)
                with patch.object(roles.c, 'uidgid', return_value=(os.geteuid(), os.getegid())), \
                        patch.object(roles, 'agent_executable', return_value=str(exe)):
                    reason = roles.tab_closed_reason(
                        reply, 'rt-1', 'term_a', incarnation='inc-a', pane_key='tab-a:leaf-a',
                        session=session, worktree=str(root), proc=proc,
                    )
                self.assertIsNotNone(reason)
                self.assertIn(str(pid), reason)

    def test_unreadable_process_holds_and_names_pid_and_field(self):
        root, proc, exe = self._fake_proc()
        p = self._add_proc(proc, 414, exe=exe, cmdline=['zsh'], environ=[], cwd=root)
        (p / 'environ').unlink()
        reply = orca_14322_closed_reply(self.PANE)
        with patch.object(roles.c, 'uidgid', return_value=(os.geteuid(), os.getegid())), \
                patch.object(roles, 'agent_executable', return_value=str(exe)):
            reason = roles.tab_closed_reason(
                reply, 'rt-1', 'term_a', incarnation='inc-a', pane_key='tab-a:leaf-a', proc=proc,
            )
        self.assertIsNotNone(reason)
        self.assertIn('pid=414', reason)
        self.assertIn('field=environ', reason)

    def test_gone_codes_and_outage_refusal(self):
        def refused(code, **more):
            return {'ok': False, 'outage': False, 'code': code, '_meta': {'runtimeId': 'rt-1'}, **more}

        for code in roles.GONE_TERMINAL_CODES:
            self.assertTrue(roles.tab_closed(refused(code), 'rt-1', 'term_a'))
            self.assertFalse(roles.tab_closed(refused(code, outage=True), 'rt-1', 'term_a'))
        self.assertFalse(roles.tab_closed(refused('orca_timeout'), 'rt-1', 'term_a'))
        self.assertFalse(roles.tab_closed(refused('terminal_not_found'), 'rt-1', 'term_a',
                                          codes=('terminal_handle_stale',)))


class StandingRoleClosedTabTests(unittest.TestCase):
    """Lead/Director retire, park, switch, bring-back and Run handoff with real Orca 1.4.322 closed-tab replay."""

    def seat(self, *, pane_key='tab-old:leaf-old', incarnation='inc-old', **changes):
        base = standing.DirectorSeatRecovery764Tests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        base.record = base.records.change(
            'director', None, lambda row: row.update(pane_key=pane_key, incarnation=incarnation))
        native = base.closing_native(live=False)
        native.run.update(coordinator_handle=None, consumer_generation=9)
        old = orca_14322_closed_row(native.old, **changes)
        show = native.overrides['terminal', 'show']
        native.overrides['terminal', 'show'] = lambda words: (
            native.reply(terminal=old) if native.old['handle'] in words else show(words))
        return base, native

    @staticmethod
    @contextlib.contextmanager
    def processes(base):
        real_reason = roles.operator_closed_reason
        real_check = roles._operator_closed_check
        with patch.object(roles, 'operator_closed_reason',
                          side_effect=lambda *a, **k: real_reason(*a, **{**k, 'proc': base.proc})), \
                patch.object(roles, '_operator_closed_check',
                             side_effect=lambda *a, **k: real_check(*a, **{**k, 'proc': base.proc})):
            yield

    def act(self, action, base, native):
        with self.processes(base):
            return base.switch(native) if action == 'switch' else base.run_action(action, native)

    def test_retire_and_park_accept_orca_14322_hand_closed_tab_and_allow_bring_back(self):
        for action, state in (('retire', 'retired'), ('park', 'parked')):
            with self.subTest(action):
                base, native = self.seat()
                result = self.act(action, base, native)
                self.assertTrue(result['ok'], result)
                saved = base.records.get('director')
                self.assertEqual((saved['state'], saved['exit_proof']['kind']), (state, 'terminal_operator_close'))
                self.assertEqual(native.mutations(), [])
                back = self.act('bring-back', base, native)
                self.assertEqual((back['ok'], back['record']['terminal']), (True, native.new['handle']), back)

    def test_switch_and_bring_back_accept_orca_14322_hand_closed_running_tab(self):
        base, native = self.seat()
        base.assert_switched(native, self.act('switch', base, native), 10)
        self.assertEqual(native.mutations(), [('terminal', 'create'), ('orchestration', 'run-use')])

        base2, native2 = self.seat()
        back = self.act('bring-back', base2, native2)
        self.assertEqual((back['ok'], back['code'], back['record']['terminal']),
                         (True, 'started', native2.new['handle']), back)

    def test_living_process_holds_retire_park_switch_and_bring_back_and_names_pid(self):
        for action in ('retire', 'park', 'switch', 'bring-back'):
            for kind, cmdline, environ in (
                ('conversation', ['claude', '--resume', None], []),
                ('pane_key', ['sleep', '9'], ['ORCA_PANE_KEY=tab-old:leaf-old']),
                ('handle', ['sleep', '9'], ['ORCA_TERMINAL_HANDLE=term_old-role']),
            ):
                with self.subTest(action=action, kind=kind):
                    base, native = self.seat()
                    base.add_proc(
                        305, 1, exe=base.claude,
                        cmdline=[w or base.SESSION for w in cmdline], environ=environ, tty=0, cwd=base.root,
                    )
                    result = self.act(action, base, native)
                    self.assertFalse(result['ok'], result)
                    if action == 'bring-back' and kind == 'conversation':
                        self.assertIn('live process', result['message'].lower())
                    else:
                        self.assertIn('305', result['message'])
                    self.assertEqual(native.mutations(), [])

    def test_unreadable_process_holds_retire_park_switch_and_bring_back_and_names_pid(self):
        for action in ('retire', 'park', 'switch', 'bring-back'):
            with self.subTest(action=action):
                base, native = self.seat()
                p = base.add_proc(306, 1, exe=base.claude, cmdline=['zsh'], environ=[], tty=0, cwd=base.root)
                (p / 'environ').unlink()
                result = self.act(action, base, native)
                self.assertFalse(result['ok'], result)
                self.assertIn('pid=306', result['message'])
                self.assertEqual(native.mutations(), [])

    def test_missing_recorded_incarnation_or_pane_key_holds_and_names_missing_fact(self):
        for action in ('retire', 'park', 'switch', 'bring-back'):
            for missing_key, seat_kw in (
                ('pane_key', {'pane_key': None}),
                ('incarnation', {'incarnation': None}),
            ):
                with self.subTest(action=action, missing=missing_key):
                    base, native = self.seat(**seat_kw)
                    result = self.act(action, base, native)
                    self.assertFalse(result['ok'], result)
                    self.assertIn(missing_key, result['message'])
                    self.assertEqual(native.mutations(), [])

    def test_unclear_orca_answers_hold_retire_park_switch_and_bring_back(self):
        for action in ('retire', 'park', 'switch', 'bring-back'):
            for name, change in UNCLEAR_ANSWERS.items():
                with self.subTest(action=action, case=name):
                    base, native = self.seat(**change)
                    result = self.act(action, base, native)
                    self.assertFalse(result['ok'], result)
                    self.assertEqual(native.mutations(), [])

    def test_run_source_state_accepts_closed_holder_and_names_missing_facts_or_unreadable_proc(self):
        pane = dict(handle='term_old', incarnationId='inc-old', worktreeId='wt-1', worktreePath='/lab',
                    tabId='tab-old', leafId='leaf-old', executionHostId='local')
        run = {'id': 'run_a', 'coordinator_handle': 'term_old', 'consumer_generation': 4, 'legacy': 0,
               'coordinator_pane_key': 'tab-old:leaf-old'}

        def call(former_inc='inc-old', **changes):
            answers = {'run-show': {'run': run}, 'show': {'terminal': orca_14322_closed_row(pane, **changes)}}
            adapter = Mock(orca=lambda *words, **_: {'ok': True, 'result': answers[words[1]], '_meta': {'runtimeId': 'rt-1'}})
            return roles.run_source_state(
                adapter, 'run_a', runtime='rt-1', worktree='/lab', generation=4,
                former=[{'terminal': 'term_old', 'incarnation': former_inc}],
            )

        with patch.object(roles, 'prove_tab_unused') as used:
            self.assertEqual(call()[1], ('term_old', 4))
            self.assertEqual(used.call_args.args[0], {'handle': 'term_old', 'tabId': 'tab-old', 'leafId': 'leaf-old'})
            with self.assertRaises(roles.RoleProblem) as err:
                call(former_inc=None)
            self.assertIn('incarnation', err.exception.message)
            for change in ({'exitCause': None}, {'exitCause': {'kind': 'signal'}}, {'connected': True},
                           {'incarnationId': 'inc-other'}, {'incarnationId': None}):
                with self.subTest(change), self.assertRaises(roles.RoleProblem):
                    call(**change)
            run.pop('coordinator_pane_key')
            with self.assertRaises(roles.RoleProblem) as err2:
                call()
            self.assertIn('pane_key', err2.exception.message)


class CloseAnalystClosedTabTests(unittest.TestCase):
    """`close-analyst` for a seat closed by hand (Orca 1.4.322 reply): c1, c2, c3 and missing/unreadable refusals."""

    def close(self, answer, *, process='gone', census=None, run=None, session_in_projection=False,
              scan_mutator=None, same_boot=False, empty_proc=False):
        base = launches.AnalystStandardLauncherTests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        with tempfile.TemporaryDirectory() as tmp:
            h = base._harness(tmp)
            rc, err, _ = h['run_start']()
            self.assertIsNone(rc, err)
            receipt = h['receipt_path'](base.TERM_A)
            record = json.loads(receipt.read_bytes())
            self.session = record.get('provider_session')
            if session_in_projection:
                self.session = '11111111-2222-4333-8444-555555555555'
                record['projection'] = dict(record.get('projection') or {}, status_nonce=self.session.replace('-', ''))
                record.pop('provider_session', None)
                receipt.write_bytes(canonical(record))
            seat, = h['objectives'].values()
            pane, workspaces, effects = h['terms'].pop(base.TERM_A), {h['ws_a']}, []

            def inventory(name, rows):
                return {name: rows, 'totalCount': len(rows), 'truncated': False,
                        'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}

            def native(*argv):
                if argv[:2] == ('worktree', 'list'):
                    return inventory('worktrees', [{'id': key} for key in workspaces])
                if argv[:2] == ('terminal', 'list'):
                    return inventory('terminals', [])
                if argv[:2] == ('terminal', 'show'):
                    return {'terminal': answer(pane)}
                if argv[:2] == ('worktree', 'rm'):
                    workspaces.clear()
                    effects.append('rm')
                    return {}
                if argv[:2] == ('orchestration', 'run-show'):
                    return {'run': dict(h['runs'][base.TERM_A], **(run or {'coordinator_handle': None}))}
                return h['native'](*argv)

            def pod_runner(args, *, cwd):
                effects.append('drop')
                seat['state'] = 'dropped'
                return {'state': 'dropped'}

            real_scan = coord.scan_folder_analyst_records

            def scanned(*args, **kwargs):
                res = real_scan(*args, **kwargs)
                if scan_mutator is not None and res.get('records'):
                    for rec in res['records']:
                        scan_mutator(rec)
                return res

            fake_proc = pathlib.Path(tmp) / 'empty-proc'
            if empty_proc:
                fake_proc.mkdir()

            with contextlib.ExitStack() as stack:
                stack.enter_context(patch('om_core.HOME', h['home']))
                stack.enter_context(patch.object(roles, 'CLAUDE_STATUS_DIR', h['status_dir']))
                stack.enter_context(patch('om_core.uidgid', return_value=(os.getuid(), os.getgid())))
                stack.enter_context(patch.object(coord, '_is_registered_repo', return_value=True))
                stack.enter_context(patch.object(coord, '_verified_director_caller'))
                stack.enter_context(patch.object(coord, '_recorded_process_state', return_value=process))
                used = stack.enter_context(patch.object(roles, 'prove_tab_unused', side_effect=census))
                stack.enter_context(patch.object(om_pod_reads, 'read_folder_objective_binding',
                                                 side_effect=h['read_binding']))
                if scan_mutator is not None:
                    stack.enter_context(patch.object(coord, 'scan_folder_analyst_records', side_effect=scanned))
                if same_boot:
                    stack.enter_context(patch.object(coord, 'boot_id', return_value=base.BOOT_CUR))
                if empty_proc:
                    stack.enter_context(patch.object(coord, 'PROC', fake_proc))
                try:
                    coord.close_analyst(h['sel_a'], 'Close this finished plan.', native=native, pod_runner=pod_runner)
                    code, detail = None, None
                except coord.Refused as refused:
                    code, detail = refused.code, refused.detail
            self.sessions = [call.args[1] for call in used.call_args_list]
            self.attempt_saved = coord._ANALYST_CLOSE_PENDING in os.listdir(receipt.parent)
            return code, detail, effects

    def test_close_analyst_accepts_orca_14322_hand_closed_tab(self):
        code, _, effects = self.close(orca_14322_closed_row)
        self.assertEqual((code, effects), (None, ['rm', 'drop']))
        self.assertIn(self.session, self.sessions)

    def test_close_analyst_checks_projection_session_too(self):
        code, _, effects = self.close(orca_14322_closed_row, session_in_projection=True)
        self.assertEqual((code, effects), (None, ['rm', 'drop']))
        self.assertIn(self.session, self.sessions)

    def test_close_analyst_checks_run_before_saving_attempt(self):
        for run in ({'coordinator_handle': 'term_other'}, {'consumer_generation': 99}):
            with self.subTest(run):
                code, _, effects = self.close(orca_14322_closed_row, run=run)
                self.assertEqual((code, effects), ('analyst_run_foreign', []))
                self.assertFalse(self.attempt_saved)

    def test_close_analyst_holds_on_unclear_orca_answers(self):
        for name, change in UNCLEAR_ANSWERS.items():
            with self.subTest(name):
                code, _, effects = self.close(lambda pane, change=change: orca_14322_closed_row(pane, **change))
                self.assertEqual((code, effects), ('analyst_close_unattested', []))

    def test_close_analyst_holds_on_null_terminal_reply(self):
        code, detail, effects = self.close(lambda pane: None)
        self.assertEqual((code, effects), ('analyst_close_unattested', []))
        self.assertFalse(self.attempt_saved)
        self.assertIn('closed by hand', detail)

    def test_close_analyst_holds_and_names_live_or_unreadable_process(self):
        for state in ('live', 'uncertain'):
            with self.subTest(state=state):
                code, detail, effects = self.close(orca_14322_closed_row, process=state)
                self.assertEqual((code, effects), ('analyst_close_unattested', []))
                self.assertIn('Recorded process', detail)
        alive = roles.RoleProblem('waiting', 'tab_process_alive', 'Process 701 still belongs to term_a or its conversation.')
        code, detail, effects = self.close(orca_14322_closed_row, census=alive)
        self.assertEqual((code, effects), ('analyst_close_unattested', []))
        self.assertIn('701', detail)
        unreadable = roles.RoleProblem(
            'waiting', 'tab_process_unverified',
            'Not every process could be read (pid=702 field=environ cause=unreadable), so term_a is not proved unused.',
        )
        code, detail, effects = self.close(orca_14322_closed_row, census=unreadable)
        self.assertEqual((code, effects), ('analyst_close_unattested', []))
        self.assertIn('pid=702', detail)

    def test_close_analyst_same_boot_requires_process_positively_dead(self):
        code, detail, effects = self.close(orca_14322_closed_row, same_boot=True, empty_proc=True)
        self.assertEqual((code, effects), ('analyst_close_unattested', []))
        self.assertFalse(self.attempt_saved)
        self.assertIn('Recorded process', detail)

    def test_close_analyst_holds_and_names_missing_pane_key_and_incarnation(self):
        for field, expected in (('leafId', 'pane_key'), ('incarnationId', 'incarnation')):
            with self.subTest(missing=field):
                def drop_field(rec, field=field):
                    rec['origin_terminal'] = dict(rec['terminal'])
                    rec['terminal'].pop(field, None)

                code, detail, effects = self.close(orca_14322_closed_row, scan_mutator=drop_field)
                self.assertEqual((code, effects), ('analyst_close_unattested', []))
                self.assertFalse(self.attempt_saved)
                self.assertIn(expected, detail)


class UnifiedAnalystReplacementTests(analysts1305.FreshAnalystDesk):
    """Verify #1305 replacement paths share the same proof and surface missing facts / unreadable process PID."""

    take = analysts.HandPathTests.take

    def old_tab(self, **changes):
        row = orca_14322_closed_row(dict(self.rec['terminal'], executionHostId='local'), **changes)
        self.desk.before['terminal', 'show'] = lambda words: self.desk.reply(terminal=row) if 'term_lab' in words else None

    def test_replacement_accepts_orca_14322_hand_closed_tab(self):
        for settled in (False, True):
            with self.subTest(settled=settled):
                self.setUp()
                self.old_tab()
                self.assertEqual(self.take('term_lab', settled=settled)[0], 'run_lab')
                self.assertEqual(self.desk.held_by('term_hand')['id'], 'run_lab')

    def test_replacement_names_unreadable_process_and_missing_facts(self):
        self.old_tab()
        (self.alive(603, 'zsh') / 'environ').unlink()
        with self.assertRaises(coord.Refused) as err:
            self.take('term_lab', settled=False)
        self.assertEqual(err.exception.code, 'analyst_workspace_invalid')
        self.assertIn('pid=603', err.exception.detail)

        for field, expected in (('incarnationId', 'incarnation'), ('leafId', 'pane_key')):
            with self.subTest(missing=field):
                self.setUp()
                self.old_tab()
                self.rec['terminal'].pop(field, None)
                with self.assertRaises(coord.Refused) as err2:
                    self.take('term_lab', settled=False)
                self.assertEqual(err2.exception.code, 'analyst_workspace_invalid')
                self.assertIn(expected, err2.exception.detail)


class CoordinatorRecoveryClosedTabTests(coordinators.CoordinatorDesk):
    """Coordinator recovery accepts its own close of an ended tab under Orca 1.4.322."""

    def test_recovery_accepts_own_close_of_ended_tab(self):
        desk, old = self.desk, coordinators.OLD
        desk.run(coordinators.RUN, old, 4, 'tab-old:leaf-old')
        pane = dict(desk.pane(old, str(self.worktree), connected=False, agentIdentity='claude'))
        self.receipt(old, provider_session=coordinators.SESSION, objective='issue-1166', run=coordinators.RUN)
        desk.agents = []
        desk.before['terminal', 'show'] = lambda words: (
            desk.reply(terminal=orca_14322_closed_row(pane)) if old in words and old not in desk.panes else None)
        _, item = self.recover()
        self.assertBack(item, 'fenced_session_resumed')
        self.assertEqual((desk.closed(), list(desk.panes)), ([old], [item['handle']]))


if __name__ == '__main__':
    unittest.main()
