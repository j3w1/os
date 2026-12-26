"""#1305: Codex and Gemini Analysts come back fresh after a restart, and closed/orphaned tabs work for --replace-terminal and --relaunch. Mocked: no live Orca."""
import fcntl
import json
import os
import pathlib
import shlex
import shutil
import sys
import threading
import unittest
from unittest.mock import Mock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'kit/lib'), str(ROOT / 'tests')]

import support  # noqa: E402,F401  (the suite's guard comes before any kit module)
import ce_agents  # noqa: E402
import ce_coordinator_launch as coord  # noqa: E402
import ce_quota_handoff as qh  # noqa: E402
import ce_roles_thin as roles  # noqa: E402
import ce_seat_report  # noqa: E402
import ce_toolchain  # noqa: E402
import test_analysts_return_1304 as analysts  # noqa: E402
from test_restart_replays_1304 import sleep_as_orca_said  # noqa: E402
from test_seat_report import ANALYST_ROOT, RT1  # noqa: E402


GEMINI_ROUTE = {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'high'}
AGY_LEGACY_ROUTE = {'agent': 'agy', 'model': 'gemini-4-neon', 'effort': 'high'}
CODEX_ROUTE = {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'high'}
ORCA_CGROUP = '/user.slice/user-1000.slice/orca-serve.service'
_REAL_IDENTITY = coord.identity


def _pod_config(*, paused=(), drained=(), enabled=None, path=None):
    return {
        'path': str(qh.POD_CONFIG_DEFAULT if path is None else path),
        'status': 'ok',
        'preferred': None,
        'pinned': None,
        'enabled': list(enabled) if enabled is not None else [
            'antigravity/gemini-4-neon/high',
            'codex/gpt-6.3-astra/high',
            'claude/claude-opus-5-6/high',
        ],
        'paused_agents': list(paused),
        'soft_drained_agents': list(drained),
        'paused_meta': {},
        'soft_drained_meta': {},
    }


def _orca_14322_orphaned_closed(handle, inc, worktree_id, *, runtime=RT1, **overrides):
    """Exact Orca 1.4.322 `terminal show` reply shape for an operator-closed tab."""
    pty = f'{worktree_id}@@deadbeef'
    term = {
        'handle': handle,
        'ptyId': pty,
        'incarnationId': inc,
        'orphaned': True,
        'worktreeId': worktree_id,
        'worktreePath': '',
        'branch': '',
        'tabId': 'pty:' + pty,
        'leafId': 'pty:' + pty,
        'title': 'Analyst │ opus/high',
        'connected': False,
        'writable': False,
        'lastOutputAt': 1798209013867,
        'preview': 'Resume this session with:\nclaude --resume ...',
        'exitCause': {'kind': 'operator_close'},
        'executionHostId': 'local',
        'agentIdentity': 'claude',
        'paneRuntimeId': -1,
        'rendererGraphEpoch': 0,
    }
    term.update(overrides)
    return {'id': 'req-closed-1', 'ok': True, 'result': {'terminal': term}, '_meta': {'runtimeId': runtime}}


class FreshAnalystDesk(analysts.AnalystDesk):
    """Real Analyst recovery against a fake Orca for Gemini and fresh Codex Analysts."""

    def setUp(self):
        super().setUp()
        self.pod_cfg = _pod_config()
        self.prompts = []
        self.desk.call = lambda cmd, **_k: (0, json.dumps(self.pod_cfg).encode(), b'')
        self.desk.before[('terminal', 'send')] = self._handle_send
        self.desk.before[('terminal', 'read')] = lambda words: self.desk.reply(terminal={
            'handle': words[words.index('--terminal') + 1],
            'tail': ['>', ''], 'source': 'screen', 'limited': False, 'truncated': False,
        })
        self.version_dir = self.base.root / '.local/share/agy/versions/1.6.4'
        self.version_dir.mkdir(parents=True, exist_ok=True)
        self.agy_bin = self.version_dir / 'agy'
        self.agy_bin.touch()
        self.agy_launcher = self.version_dir / 'launch-agy'
        self.agy_launcher.touch()
        self.codex_bin = self.base.root / 'codex'
        self.codex_bin.touch()
        self.enterContext(patch.object(ce_toolchain, 'HOME', self.base.root))
        self.enterContext(patch.object(roles, 'agent_executable', side_effect=self._agent_exe))
        self.enterContext(patch.object(coord, 'codex_runtime_paths', return_value=(self.codex_bin, self.codex_bin)))
        self.enterContext(patch.object(roles, 'orca_service_group_before', return_value=(4000, ORCA_CGROUP)))
        self.enterContext(patch.object(
            coord, 'identity',
            side_effect=lambda pid, *, proc=None, live=True: _REAL_IDENTITY(
                pid, proc=self.base.proc if proc is None else proc, live=live),
        ))
        self._write_proc(4000, 'orca', argv=('orca',))
        self._write_proc(os.getpid(), 'python3', argv=('python3',))

    def _agent_exe(self, name):
        if name in ('antigravity', 'agy'):
            return str(self.agy_launcher)
        if name == 'codex':
            return str(self.codex_bin)
        return '/fixture/' + name

    def _write_proc(self, pid, comm, *, state='S', ppid=1, pgrp=1, session=1, tty=0, tpgid=1,
                    ticks='1', argv=('proc',), env=(), exe=None, cwd=ANALYST_ROOT):
        p = self.base.proc / str(pid)
        p.mkdir(exist_ok=True)
        # 50 fields after ')': state ppid pgrp session tty_nr tpgid + 11 zeros + num_threads(1) + 0 + starttime + 30 zeros.
        fields = [state, str(ppid), str(pgrp), str(session), str(tty), str(tpgid),
                  *(['0'] * 11), '1', '0', str(ticks), *(['0'] * 30)]
        (p / 'stat').write_text(f'{pid} ({comm}) ' + ' '.join(fields) + '\n')
        cwd_link = p / 'cwd'
        if cwd_link.exists() or cwd_link.is_symlink():
            cwd_link.unlink()
        cwd_link.symlink_to(cwd)
        exe_link = p / 'exe'
        if exe_link.exists() or exe_link.is_symlink():
            exe_link.unlink()
        exe_link.symlink_to(exe or self.codex_bin)
        (p / 'cmdline').write_bytes(('\0'.join(argv) + '\0').encode())
        (p / 'environ').write_bytes(('\0'.join(env) + '\0').encode() if env else b'PATH=/usr/bin\0')
        (p / 'fd').mkdir(exist_ok=True)
        return p

    def alive(self, pid, *argv, ticks='42'):
        return self._write_proc(pid, 'python3', ticks=ticks, argv=argv or ('python3',))

    def _write_live_agy_proc(self, pid, start_ticks, pane, route, *, extra_env=(), exe=None, argv=None, ppid=4000,
                             include_role_env=True, cgroup=ORCA_CGROUP):
        expected_argv = argv if argv is not None else [
            str(self.agy_bin), '--model', f"{route['model']}-{route['effort']}",
        ]
        env = [
            f"ORCA_TERMINAL_HANDLE={pane['handle']}",
            f"ORCA_PANE_KEY={pane['tabId']}:{pane['leafId']}",
            'CE_BROWSER_SCOPE=none',
            *(('CE_BROWSER_ROLE=Analyst',) if include_role_env else ()),
            ce_toolchain.AGY_NO_UPDATE,
            *extra_env,
        ]
        p = self._write_proc(
            pid, 'agy', ppid=ppid, pgrp=200, session=200, tty=34816, tpgid=200,
            ticks=start_ticks, argv=expected_argv, env=env, exe=exe or self.agy_bin, cwd=pane['worktreePath'],
        )
        (p / 'cgroup').write_text(f'0::{cgroup}\n')
        return p

    def _handle_send(self, words):
        text = words[words.index('--text') + 1]
        handle = words[words.index('--terminal') + 1]
        self.prompts.append((handle, text))
        # a1.7: seat.lock must be free during TUI prompt waits while recover.lock stays held.
        seat_dir = self.base.path.parent
        with (seat_dir / 'seat.lock').open('r+') as seat_lock:
            fcntl.flock(seat_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(seat_lock.fileno(), fcntl.LOCK_UN)
        with (seat_dir / 'recover.lock').open('r+') as rec_lock:
            self.assertRaises(BlockingIOError, fcntl.flock, rec_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return self.desk.reply(send={'handle': handle, 'accepted': True, 'prompt': {'stages': ['turn_started']}})

    def set_seat(self, route, *, session=None):
        rec = dict(self.rec, route=dict(route), projection={})
        if session is not None:
            rec['provider_session'] = session
        else:
            rec.pop('provider_session', None)
        self.rec = rec
        self.base.rec = rec
        self.base.path.write_text(json.dumps(rec))
        self.desk.panes['term_lab']['agentIdentity'] = ce_agents.normalize(route['agent'])

    def create(self, words):
        pane = self.desk.pane('term_new', ANALYST_ROOT, worktreeId=self.rec['workspace_id'], tabId='tab-new',
                              leafId='leaf-new', incarnationId='inc-new', ptyId='pty-new', agentIdentity=None)
        command = shlex.split(words[words.index('--command') + 1])
        with coord._analyst_workspace_lock(self.rec['workspace_id']) as fd:
            topic, session, projection = coord._consume_analyst_fence(
                fd, coord._read_analyst_attempt(fd), command[command.index('--launch-ticket') + 1], self.base.fp,
                coord.analyst_terminal_binding(pane), self.process, self.rec['route'], self.rec['dispatcher_role'],
                self.rec.get('analyst_scope', coord.DEFAULT_ANALYST_SCOPE), self.base.root)
        agent = ce_agents.normalize(self.rec['route']['agent'])
        if agent == 'claude':
            self.argv[:] = coord._claude_seat_argv('claude', 'analyst', self.rec['route'], 'pod', projection, session,
                                                   topic=topic, resume=True)
        elif agent == 'codex':
            base = [*coord.codex_start_arguments(str(self.codex_bin), self.rec['route']['model'],
                                                 self.rec['route']['effort']),
                    *roles.role_mcp_flags('analyst', 'codex')]
            self.argv[:] = [str(self.codex_bin), 'resume', session, *base[1:]] if session else base
        else:
            self._write_live_agy_proc(self.process['pid'], self.process['start_ticks'], pane, self.rec['route'])
        pane['agentIdentity'] = agent
        return self.desk.reply(terminal=pane)

    def assertFresh(self, item):
        self.assertEqual((item['status'], item['code'], item.get('handle'), item.get('associated'), item.get('fenced')),
                         ('fresh', 'fenced_fresh_session', 'term_new', True, True), item)
        self.assertEqual(self.desk.held_by('term_new')['id'], 'run_lab')
        self.assertFalse(self.words('orchestration', 'run-create'))
        self.assertFalse(self.attempt.exists())


class CodexAndGeminiRecoveryTests(FreshAnalystDesk):
    def test_1_gemini_analyst_sleeping_tab_comes_back_fresh_once_with_brief_plan_objective_and_mail(self):
        for name, route in (('antigravity', GEMINI_ROUTE), ('legacy agy', AGY_LEGACY_ROUTE)):
            with self.subTest(name):
                self.setUp()
                self.set_seat(route)
                sleep_as_orca_said(self.desk, 'term_lab')
                self.mail = [{'id': 'msg_wait_1'}]
                out = self.base.recover()
                self.assertTrue(out['ok'], out)
                item = out['items'][0]
                self.assertFresh(item)
                self.assertEqual([w[w.index('--terminal') + 1] for w in self.words('terminal', 'close')], ['term_lab'])
                self.assertEqual(len(self.words('terminal', 'create')), 1)
                self.assertEqual(len(self.prompts), 1)
                prompt_handle, prompt_text = self.prompts[0]
                self.assertEqual(prompt_handle, 'term_new')
                self.assertIn('/usr/local/lib/ce-dev/templates/roles/analyst.md', prompt_text)
                self.assertIn('PLAN.md', prompt_text)
                self.assertIn(self.rec['objective'], prompt_text)
                self.assertIn('gone', prompt_text.lower())
                sent_mail = self.words('orchestration', 'send')
                self.assertEqual([w[w.index('--to') + 1] for w in sent_mail], ['run:run_lab'])
                # Second pass sees it live and starts no second copy or prompt.
                self.prompts.clear()
                second = self.base.recover()
                self.assertTrue(second['ok'], second)
                self.assertEqual((second['items'][0]['status'], second['items'][0]['code']), ('back', 'already_live'))
                self.assertEqual(len(self.words('terminal', 'create')), 1)
                self.assertEqual(self.prompts, [])

    def test_2_codex_analyst_without_session_comes_back_fresh_once_and_delivers_waiting_mail(self):
        self.set_seat(CODEX_ROUTE, session=None)
        sleep_as_orca_said(self.desk, 'term_lab')
        self.mail = [{'id': 'msg_wait_2'}]
        out = self.base.recover()
        self.assertTrue(out['ok'], out)
        item = out['items'][0]
        self.assertFresh(item)
        self.assertNotIn('resume', self.argv)
        self.assertEqual([w[w.index('--terminal') + 1] for w in self.words('terminal', 'close')], ['term_lab'])
        self.assertEqual(len(self.words('terminal', 'create')), 1)
        self.assertEqual(len(self.prompts), 1)
        _, prompt_text = self.prompts[0]
        self.assertIn('/usr/local/lib/ce-dev/templates/roles/analyst.md', prompt_text)
        self.assertIn('PLAN.md', prompt_text)
        self.assertIn(self.rec['objective'], prompt_text)
        self.assertIn('gone', prompt_text.lower())
        sent_mail = self.words('orchestration', 'send')
        self.assertEqual([w[w.index('--to') + 1] for w in sent_mail], ['run:run_lab'])
        # Second pass sees it already live with no second copy or prompt.
        self.prompts.clear()
        second = self.base.recover()
        self.assertTrue(second['ok'], second)
        self.assertEqual((second['items'][0]['status'], second['items'][0]['code']), ('back', 'already_live'))
        self.assertEqual(len(self.words('terminal', 'create')), 1)
        self.assertEqual(self.prompts, [])

    def test_3_old_process_alive_or_unreadable_or_live_unfenced_closes_and_starts_nothing(self):
        expected_codes = {
            'old pid alive': 'analyst_session_live',
            'handle env alive': 'tab_process_alive',
            'unreadable proc': 'tab_process_unverified',
            'live unfenced': 'analyst_launch_unverified',
        }
        for route in (GEMINI_ROUTE, CODEX_ROUTE):
            for case, want_code in expected_codes.items():
                with self.subTest(agent=route['agent'], case=case):
                    self.setUp()
                    self.set_seat(route)
                    if case == 'live unfenced':
                        self.argv[:] = ['codex', '--model', 'gpt-6.3-astra']
                    else:
                        sleep_as_orca_said(self.desk, 'term_lab')
                    if case == 'old pid alive':
                        old_pid = self.rec['process']['pid']
                        old_ticks = self.rec['process']['start_ticks']
                        p = self.alive(old_pid, 'agy', ticks=old_ticks)
                        (p / 'environ').write_bytes(b'OTHER=1\0')
                    elif case == 'handle env alive':
                        p = self.alive(777, 'agy')
                        (p / 'environ').write_bytes(b'ORCA_TERMINAL_HANDLE=term_lab\0ORCA_PANE_KEY=tab1:leaf1\0')
                    elif case == 'unreadable proc':
                        p = self.alive(778, 'agy')
                        (p / 'environ').unlink()
                    out = self.base.recover()
                    item = out['items'][0]
                    self.assertFalse(out['ok'], out)
                    self.assertEqual((item['status'], item['code']), ('held', want_code), item)
                    self.assertEqual(item['label'], 'analyst pod/topic')
                    self.assertFalse(self.words('terminal', 'close'))
                    self.assertFalse(self.words('terminal', 'create'))
                    self.assertFalse(self.words('terminal', 'send'))
                    self.assertFalse(self.desk.uses())

    def test_4_two_concurrent_passes_at_the_same_second_start_only_once(self):
        for route in (GEMINI_ROUTE, CODEX_ROUTE):
            with self.subTest(agent=route['agent']):
                self.setUp()
                self.set_seat(route)
                sleep_as_orca_said(self.desk, 'term_lab')
                entered = threading.Event()
                release = threading.Event()
                real_create = self.create

                def slow_create(words):
                    entered.set()
                    release.wait(timeout=5)
                    return real_create(words)

                self.desk.before[('terminal', 'create')] = slow_create
                results = [None, None]
                t1 = threading.Thread(target=lambda: results.__setitem__(0, self.base.recover()))
                t1.start()
                self.assertTrue(entered.wait(timeout=5))
                results[1] = self.base.recover()
                release.set()
                t1.join(timeout=5)
                self.assertEqual(len(self.words('terminal', 'create')), 1)
                self.assertFresh(results[0]['items'][0])
                self.assertEqual((results[1]['items'][0]['status'], results[1]['items'][0]['waiting']), ('held', True))

    def test_5_start_failure_after_close_stays_owed_and_next_pass_starts_it(self):
        for route in (GEMINI_ROUTE, CODEX_ROUTE):
            with self.subTest(agent=route['agent']):
                self.setUp()
                self.set_seat(route)
                sleep_as_orca_said(self.desk, 'term_lab')
                self.desk.before[('terminal', 'create')] = lambda _: self.desk.refuse('terminal_create_failed')
                first = self.base.recover()
                item = first['items'][0]
                self.assertFalse(first['ok'])
                self.assertEqual((item['status'], list(self.desk.panes)), ('held', []), item)
                self.assertTrue(item['code'] and item['message'])
                self.desk.before[('terminal', 'create')] = self.create
                second = self.base.recover()
                self.assertTrue(second['ok'], second)
                self.assertFresh(second['items'][0])

    def test_6_closed_plan_or_objective_is_skipped_untouched(self):
        for route in (GEMINI_ROUTE, CODEX_ROUTE):
            for kind in ('objective', 'plan'):
                with self.subTest(agent=route['agent'], kind=kind):
                    self.setUp()
                    self.set_seat(route)
                    sleep_as_orca_said(self.desk, 'term_lab')
                    if kind == 'objective':
                        with self.base.log.open('a') as log:
                            print(json.dumps(dict(kind='objective', dropped=True, n=2, at='2026-12-01T00:00:02Z')), file=log)
                    with patch.object(coord, 'analyst_plan_closed', return_value=kind == 'plan'):
                        out = self.base.recover()
                    item = out['items'][0]
                    self.assertEqual((out['ok'], item['status'], item['code']), (True, 'skipped', 'analyst_seat_closed'))
                    self.assertFalse(self.words('terminal', 'close') + self.words('terminal', 'create'))
                    self.assertEqual(json.loads(self.base.path.read_text()), self.rec)

    def test_7_claude_analyst_without_saved_conversation_never_starts_fresh(self):
        rec = dict(self.rec, projection={})
        rec.pop('provider_session', None)
        self.base.path.write_text(json.dumps(rec))
        sleep_as_orca_said(self.desk, 'term_lab')
        out = self.base.recover()
        item = out['items'][0]
        self.assertEqual((out['ok'], item['status'], item['code']), (False, 'held', 'analyst_session_unproved'))
        self.assertFalse(self.words('terminal', 'close') + self.words('terminal', 'create'))

    def test_8_root_environment_reads_owner_pod_settings_and_honors_holds(self):
        for case in ('ok', 'paused pool', 'disabled route', 'root path mismatch'):
            with self.subTest(case=case):
                self.setUp()
                self.set_seat(GEMINI_ROUTE)
                sleep_as_orca_said(self.desk, 'term_lab')
                if case == 'paused pool':
                    self.pod_cfg = _pod_config(paused=['agy-gemini'])
                elif case == 'disabled route':
                    self.pod_cfg = _pod_config(enabled=['claude/claude-opus-5-6/high'])
                elif case == 'root path mismatch':
                    self.pod_cfg = _pod_config(path='/root/.config/pod/config.yaml')
                with patch.object(os, 'geteuid', return_value=0), \
                        patch.dict(os.environ, {'HOME': '/root'}), \
                        patch.object(coord, '_run_pod', side_effect=AssertionError('must not read root pod config')):
                    out = self.base.recover()
                item = out['items'][0]
                if case == 'ok':
                    self.assertTrue(out['ok'], out)
                    self.assertFresh(item)
                else:
                    want = {
                        'paused pool': ('analyst_route_unavailable', 'paused or drained'),
                        'disabled route': ('analyst_route_unavailable', 'not enabled'),
                        'root path mismatch': ('pod_config_path_mismatch', 'Pod settings'),
                    }[case]
                    self.assertFalse(out['ok'])
                    self.assertEqual((item['status'], item['code']), ('held', want[0]), item)
                    self.assertIn(want[1], item['message'])
                    self.assertFalse(self.words('terminal', 'close') + self.words('terminal', 'create'))

    def test_8b_codex_analyst_replay_holds_when_codex_paused_and_recovers_when_unpaused(self):
        for paused_codex in (True, False):
            with self.subTest(paused_codex=paused_codex):
                self.setUp()
                self.set_seat(CODEX_ROUTE)
                sleep_as_orca_said(self.desk, 'term_lab')
                self.pod_cfg = _pod_config(paused=['codex'] if paused_codex else [])
                before_record = self.base.path.read_text()
                before_log = self.base.log.read_text()
                before_run = json.loads(json.dumps(self.desk.runs['run_lab']))
                with patch.object(os, 'geteuid', return_value=0), \
                        patch.dict(os.environ, {'HOME': '/root'}), \
                        patch.object(coord, '_run_pod', side_effect=AssertionError('must not read root pod config')):
                    out = self.base.recover()
                item = out['items'][0]
                if paused_codex:
                    self.assertFalse(out['ok'])
                    self.assertEqual((item['status'], item['code']), ('held', 'analyst_route_unavailable'), item)
                    self.assertIn('codex', item['message'].lower())
                    self.assertIn('paused', item['message'].lower())
                    self.assertFalse(self.words('terminal', 'close') + self.words('terminal', 'create'))
                    self.assertFalse(self.prompts)
                    self.assertEqual(self.base.path.read_text(), before_record)
                    self.assertEqual(self.base.log.read_text(), before_log)
                    self.assertEqual(self.desk.runs['run_lab'], before_run)
                    self.assertEqual(json.loads(self.base.path.read_text())['objective'], self.rec['objective'])
                else:
                    self.assertTrue(out['ok'], out)
                    self.assertFresh(item)
                    receipts = list(self.base.path.parent.glob('*.analyst'))
                    self.assertEqual(len(receipts), 1)
                    rec_after = json.loads(receipts[0].read_text())
                    self.assertEqual(rec_after['route']['agent'], 'codex')
                    self.assertEqual((rec_after['run'], rec_after['objective']), (self.rec['run'], self.rec['objective']))

    def test_9_prove_agy_analyst_process_checks_binary_argv_scope_and_ancestry(self):
        self.set_seat(GEMINI_ROUTE)
        pane = self.desk.panes['term_lab']
        self.rec = dict(self.rec, process=self.process, boot_id=RT1)
        # Survives Orca restart under KillMode=process even when reparented to PID 1, as long as cgroup matches.
        self._write_live_agy_proc(self.process['pid'], self.process['start_ticks'], pane, GEMINI_ROUTE, ppid=1)
        process, argv, fenced = coord._analyst_provider(self.desk, RT1, self.rec, pane, proc=self.base.proc)
        self.assertEqual((process, fenced), (self.process, True))
        self.assertEqual(argv[1:], ['--model', 'gemini-4-neon-high'])
        for bad, mutate in (
            ('wrong exe', lambda: self._write_live_agy_proc(
                self.process['pid'], self.process['start_ticks'], pane, GEMINI_ROUTE, exe=self.codex_bin)),
            ('wrong model', lambda: self._write_live_agy_proc(
                self.process['pid'], self.process['start_ticks'], pane, GEMINI_ROUTE,
                argv=[str(self.agy_bin), '--model', 'gemini-4-neon-low'])),
            ('owner session env', lambda: self._write_live_agy_proc(
                self.process['pid'], self.process['start_ticks'], pane, GEMINI_ROUTE,
                extra_env=['CE_DEV_OWNER_SESSION=1'])),
            ('wrong role env', lambda: self._write_live_agy_proc(
                self.process['pid'], self.process['start_ticks'], pane, GEMINI_ROUTE,
                extra_env=['CE_BROWSER_ROLE=Director'])),
            ('missing role env', lambda: self._write_live_agy_proc(
                self.process['pid'], self.process['start_ticks'], pane, GEMINI_ROUTE,
                include_role_env=False)),
            ('outside orca cgroup', lambda: self._write_live_agy_proc(
                self.process['pid'], self.process['start_ticks'], pane, GEMINI_ROUTE,
                cgroup='/user.slice/user-1000.slice/other.service')),
        ):
            with self.subTest(bad=bad):
                mutate()
                with self.assertRaises(coord.Refused):
                    coord._analyst_provider(self.desk, RT1, self.rec, pane, proc=self.base.proc)

    def test_10_resume_live_analyst_pane_refuses_gemini_and_sessionless_codex_without_mutation(self):
        for route in (GEMINI_ROUTE, CODEX_ROUTE):
            with self.subTest(agent=route['agent']):
                self.setUp()
                self.set_seat(route, session=None)
                sleep_as_orca_said(self.desk, 'term_lab')
                before_receipt = self.base.path.read_text()
                scan = coord.scan_folder_analyst_records()
                matched = [r for r in scan['records'] if r['workspace_id'] == self.base.fp['workspace_id']]
                self.assertEqual(len(matched), 1)
                self.assertEqual((matched[0]['studied_repo'], matched[0]['task_slug'], matched[0]['route']),
                                 ('pod', 'topic', route))
                with patch.object(coord, '_validate_analysts_root_dir', return_value=pathlib.Path(ANALYST_ROOT)), \
                        patch.object(coord, 'analyst_folder_placement', return_value=self.base.fp), \
                        patch.object(coord, '_try_auto_relink_analyst',
                                     side_effect=AssertionError('must refuse before relink')):
                    with self.assertRaises(coord.Refused) as err:
                        coord._resume_live_analyst_pane(
                            'id:' + self.rec['workspace_id'], route, repo='pod', task='topic',
                            scope=self.rec.get('analyst_scope', coord.DEFAULT_ANALYST_SCOPE), native=self.desk,
                        )
                self.assertEqual(err.exception.code, 'analyst_workspace_invalid')
                self.assertFalse(self.words('terminal', 'close') + self.words('terminal', 'create')
                                 + self.words('terminal', 'send'))
                self.assertFalse(self.desk.uses())
                self.assertEqual(self.base.path.read_text(), before_receipt)

    def test_11_fresh_codex_seat_report_verifies_without_session_and_detects_stopped_codex_twin(self):
        self.set_seat(CODEX_ROUTE, session=None)
        sleep_as_orca_said(self.desk, 'term_lab')
        out = self.base.recover()
        self.assertTrue(out['ok'], out)
        self.assertFresh(out['items'][0])
        saved = json.loads(next(self.base.path.parent.glob('*.analyst')).read_text())
        self.assertIsNone(coord._analyst_record_session(saved))
        new_pane = self.desk.panes['term_new']
        self.assertEqual(coord.stopped_analyst_twins(saved, new_pane, proc=self.base.proc), [])
        seat = {'kind': 'analyst', 'status': 'BACK', 'project': 'pod', 'route': dict(CODEX_ROUTE), 'handle': 'term_new'}
        checked = ce_seat_report._check_analyst_launch(seat, saved, lambda: {}, self.desk, RT1, {'term_new': new_pane})
        self.assertEqual((checked['status'], checked.get('launch_settings')), ('BACK', 'verified'), checked)
        # A stopped codex binary in the exact same pane/cwd is caught as a twin and turns the seat DRIFTED.
        self._write_proc(
            912, 'codex', state='T', ticks='77', argv=[str(self.codex_bin), '--no-daemon'],
            env=[f"ORCA_TERMINAL_HANDLE={new_pane['handle']}",
                 f"ORCA_PANE_KEY={new_pane['tabId']}:{new_pane['leafId']}"],
            exe=self.codex_bin, cwd=new_pane['worktreePath'],
        )
        self.assertEqual(coord.stopped_analyst_twins(saved, new_pane, proc=self.base.proc),
                         [{'pid': 912, 'start_ticks': '77'}])
        drifted = ce_seat_report._check_analyst_launch(seat, saved, lambda: {}, self.desk, RT1, {'term_new': new_pane})
        self.assertEqual((drifted['status'], drifted.get('reason')), ('DRIFTED', 'codex_launch_settings_drifted'),
                         drifted)
        # Sessionless Claude still refuses stopped_analyst_twins.
        claude_no_session = dict(saved, route={'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'high'})
        with self.assertRaises(coord.Refused) as err:
            coord.stopped_analyst_twins(claude_no_session, new_pane, proc=self.base.proc)
        self.assertEqual(err.exception.code, 'analyst_session_unproved')


class OrphanedClosedTabTests(FreshAnalystDesk):
    """Orca 1.4.322 returns ok:true, orphaned:true, connected:false for an operator-closed tab."""

    def _setup_closed_reply(self, **overrides):
        old = self.rec['terminal']
        reply = _orca_14322_orphaned_closed(old['handle'], old['incarnationId'], old['worktreeId'], **overrides)
        self.desk.panes.pop(old['handle'], None)
        self.desk.before[('terminal', 'show')] = lambda words: (
            reply if words[words.index('--terminal') + 1] == old['handle'] else None)
        return reply

    def test_replace_terminal_accepts_orca_14322_orphaned_closed_tab_and_refuses_live_agent(self):
        self.desk.pane('term_hand', ANALYST_ROOT, worktreeId=self.rec['workspace_id'],
                       tabId='tab-hand', leafId='leaf-hand', incarnationId='inc-hand')
        self.desk.runs['run_lab'].update(coordinator_handle='term_lab', coordinator_pane_key='tab1:leaf1',
                                         objective=coord.ANALYST_LABEL + self.rec['topic'])
        answer = self.desk.orca

        def orca(*words, **options):
            return answer(*words, *(('--from', 'term_hand') if words[1] in ('run-current', 'run-use') else ()), **options)

        self._setup_closed_reply()
        # Dead old process + no live process holding old handle/pane/session -> accepted.
        bound = coord._take_analyst_replacement_run(self.rec, 'term_hand', adapter=Mock(orca=orca), settled=False)
        self.assertEqual(bound[0], 'run_lab')
        self.assertEqual(self.desk.held_by('term_hand')['id'], 'run_lab')

        # Still refuses when agent/process lives or tab is not orphaned+disconnected.
        for case, setup in (
            ('recorded process alive', lambda: self.alive(
                self.rec['process']['pid'], 'claude', ticks=self.rec['process']['start_ticks'])),
            ('process holds handle', lambda: (self.alive(601, 'claude') / 'environ').write_bytes(
                b'ORCA_TERMINAL_HANDLE=term_lab\0')),
            ('process holds pane key', lambda: (self.alive(602, 'claude') / 'environ').write_bytes(
                b'ORCA_PANE_KEY=tab1:leaf1\0')),
            ('unreadable process', lambda: (self.alive(603, 'claude') / 'environ').unlink()),
            ('connected true', lambda: self._setup_closed_reply(connected=True)),
            ('not orphaned', lambda: self._setup_closed_reply(orphaned=False)),
            ('writable true', lambda: self._setup_closed_reply(writable=True)),
            ('wrong incarnation', lambda: self._setup_closed_reply(incarnationId='inc-other')),
        ):
            with self.subTest(case=case):
                self.setUp()
                self.desk.pane('term_hand', ANALYST_ROOT, worktreeId=self.rec['workspace_id'],
                               tabId='tab-hand', leafId='leaf-hand', incarnationId='inc-hand')
                self.desk.runs['run_lab'].update(coordinator_handle='term_lab', coordinator_pane_key='tab1:leaf1',
                                                 objective=coord.ANALYST_LABEL + self.rec['topic'])
                self._setup_closed_reply()
                setup()
                ans = self.desk.orca
                with self.assertRaises(coord.Refused) as err:
                    coord._take_analyst_replacement_run(
                        self.rec, 'term_hand',
                        adapter=Mock(orca=lambda *w, **o: ans(
                            *w, *(('--from', 'term_hand') if w[1] in ('run-current', 'run-use') else ()), **o)),
                        settled=False,
                    )
                self.assertEqual(err.exception.code, 'analyst_workspace_invalid')
                self.assertFalse(self.desk.uses())

    def test_relaunch_prove_analyst_recovery_pane_accepts_orca_14322_orphaned_closed_tab_and_refuses_live_agent(self):
        receiver = self.desk.pane('term_hand', ANALYST_ROOT, worktreeId=self.rec['workspace_id'],
                                  tabId='tab-hand', leafId='leaf-hand', incarnationId='inc-hand',
                                  ptyId='pty-hand', agentIdentity='shell')
        scope = {'analysts_root': ANALYST_ROOT}
        session_proc = {'pid': 123, 'start_ticks': '11'}
        kernel = ({'cwd': ANALYST_ROOT}, {}, {'session': session_proc})
        self._setup_closed_reply()

        def fake_identity(pid, *, proc=None, live=True):
            if pid == 123:
                return session_proc
            return _REAL_IDENTITY(pid, proc=self.base.proc if proc is None else proc, live=live)

        with patch.object(coord, '_single_startup_pane', return_value=True), \
                patch.object(coord, '_startup_pty_root', return_value=123), \
                patch.object(coord, '_coordinator_kernel_state', return_value=kernel), \
                patch.object(coord, 'identity', side_effect=fake_identity), \
                patch.object(coord, 'analyst_pane_matches', return_value=True), \
                patch('ce_orca_proc.in_orca_service_group', return_value=True), \
                patch('ce_orca_proc._service', return_value={
                    'ActiveState': 'active', 'MainPID': '55', 'ControlGroup': ORCA_CGROUP,
                }):
            self.assertEqual(
                coord._prove_analyst_recovery_pane(self.rec, receiver, scope, adapter=self.desk),
                (RT1, kernel[2]),
            )
            for case, setup in (
                ('recorded process alive', lambda: self.alive(
                    self.rec['process']['pid'], 'claude', ticks=self.rec['process']['start_ticks'])),
                ('process holds handle', lambda: (self.alive(611, 'claude') / 'environ').write_bytes(
                    b'ORCA_TERMINAL_HANDLE=term_lab\0')),
                ('process holds pane key', lambda: (self.alive(612, 'claude') / 'environ').write_bytes(
                    b'ORCA_PANE_KEY=tab1:leaf1\0')),
                ('unreadable process', lambda: (self.alive(613, 'claude') / 'environ').unlink()),
                ('connected true', lambda: self._setup_closed_reply(connected=True)),
                ('not orphaned', lambda: self._setup_closed_reply(orphaned=False)),
                ('wrong incarnation', lambda: self._setup_closed_reply(incarnationId='inc-other')),
            ):
                with self.subTest(case=case):
                    # Clean fake proc entries except Orca PID 4000 and witness os.getpid()
                    keep = {'4000', str(os.getpid())}
                    for entry in list(self.base.proc.iterdir()):
                        if entry.name not in keep:
                            shutil.rmtree(entry)
                    self._setup_closed_reply()
                    setup()
                    with self.assertRaisesRegex(coord.Refused, 'analyst_workspace_invalid'):
                        coord._prove_analyst_recovery_pane(self.rec, receiver, scope, adapter=self.desk)

    def test_settled_relaunch_accepts_orca_14322_orphaned_closed_settlement_shell_and_refuses_live_holder(self):
        self.desk.pane('term_hand', ANALYST_ROOT, worktreeId=self.rec['workspace_id'],
                       tabId='tab-hand', leafId='leaf-hand', incarnationId='inc-hand')
        self.desk.runs['run_lab'].update(
            coordinator_handle='term_settle', coordinator_pane_key='tab-s:leaf-s',
            objective=coord.ANALYST_LABEL + self.rec['topic'],
        )
        old = self.rec['terminal']
        old_reply = _orca_14322_orphaned_closed(old['handle'], old['incarnationId'], old['worktreeId'])
        settle_reply = _orca_14322_orphaned_closed('term_settle', 'inc-settle', old['worktreeId'],
                                                   agentIdentity='shell')
        self.desk.panes.pop(old['handle'], None)

        def show_closed(words):
            handle = words[words.index('--terminal') + 1]
            if handle == old['handle']:
                return old_reply
            if handle == 'term_settle':
                return settle_reply
            return None

        self.desk.before[('terminal', 'show')] = show_closed
        answer = self.desk.orca

        def orca(*words, **options):
            return answer(*words, *(('--from', 'term_hand') if words[1] in ('run-current', 'run-use') else ()), **options)

        # Compatibility check (a1.1): _recorded_process_state works when identity() is patched with proc=kw.
        with patch.object(coord, 'identity', side_effect=lambda pid, **kw: _REAL_IDENTITY(pid, proc=self.base.proc, **kw)):
            bound = coord._take_analyst_replacement_run(self.rec, 'term_hand', adapter=Mock(orca=orca), settled=True)
        self.assertEqual(bound[0], 'run_lab')
        self.assertEqual(self.desk.held_by('term_hand')['id'], 'run_lab')

        # Still refuses if a live process still holds the settlement shell's handle or pane key.
        for case, env_bytes in (
            ('settlement handle live', b'ORCA_TERMINAL_HANDLE=term_settle\0'),
            ('settlement pane live', b'ORCA_PANE_KEY=tab-s:leaf-s\0'),
        ):
            with self.subTest(case=case):
                self.setUp()
                self.desk.pane('term_hand', ANALYST_ROOT, worktreeId=self.rec['workspace_id'],
                               tabId='tab-hand', leafId='leaf-hand', incarnationId='inc-hand')
                self.desk.runs['run_lab'].update(
                    coordinator_handle='term_settle', coordinator_pane_key='tab-s:leaf-s',
                    objective=coord.ANALYST_LABEL + self.rec['topic'],
                )
                self.desk.panes.pop(self.rec['terminal']['handle'], None)
                self.desk.before[('terminal', 'show')] = show_closed
                (self.alive(621, 'zsh') / 'environ').write_bytes(env_bytes)
                ans = self.desk.orca
                with self.assertRaises(coord.Refused) as err:
                    coord._take_analyst_replacement_run(
                        self.rec, 'term_hand',
                        adapter=Mock(orca=lambda *w, **o: ans(
                            *w, *(('--from', 'term_hand') if w[1] in ('run-current', 'run-use') else ()), **o)),
                        settled=True,
                    )
                self.assertEqual(err.exception.code, 'analyst_run_foreign')
                self.assertFalse(self.desk.uses())


if __name__ == '__main__':
    unittest.main()
