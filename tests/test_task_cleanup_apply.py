"""Tests for finished-job removal core (om_task_cleanup_apply, #438 part 2 PR 1)."""
from __future__ import annotations

import support  # noqa: F401
import contextlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import om_core as c  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent


class TestTaskCleanupApply(unittest.TestCase):
    def setUp(self):
        import om_orca_status_prune as prune
        import om_task_cleanup as tc
        import om_task_cleanup_apply as tca
        import om_worktree as wt

        self.tc, self.tca, self.wt = tc, tca, wt
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)
        self.tmp = pathlib.Path(self._stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.home = self.tmp / 'home'
        self.repo_root = self.home / 'dev/demo'
        self.wt_parent = self.home / 'worktrees/demo'
        self.repo_root.mkdir(parents=True)
        self.wt_parent.mkdir(parents=True)
        self._git(self.repo_root, 'init', '-b', 'main')
        self._git(self.repo_root, 'config', 'user.name', 'Test')
        self._git(self.repo_root, 'config', 'user.email', 'test@example.invalid')
        self._git(self.repo_root, 'remote', 'add', 'origin', 'https://github.com/example-owner/demo.git')
        (self.repo_root / 'README.md').write_text('hello\n', encoding='utf-8')
        self._git(self.repo_root, 'add', 'README.md')
        self._git(self.repo_root, 'commit', '-m', 'init')

        self.runtime_id = 'rt-demo-0001'
        self.show_runtime_id: str | None = None
        self.close_runtime_id: str | None = None
        self.repo_meta: dict = {'default_branch': 'main'}
        self.open_prs: list[dict] = []
        self.prs: dict[int, dict] = {}
        self.pod_open: list[dict] = []
        self.pod_rc = 0
        self.terminals: list[dict] = []
        self.show_override: dict[str, dict] = {}
        self.close_reply_override: dict | None = None
        self.keep_tab_after_close = False
        self.topo_revs: dict[str, int] = {}
        self.saved_tabs: dict[str, tuple[str, list[str]]] = {}
        self.saved_revs: dict[str, int] = {'demo': 1}
        self.agents: list[dict] = []
        self.cwds: dict[str, list[dict]] = {}
        self.roles: dict = {'roles': {}, 'branches': {}}
        self.pres: list[dict] = []
        self.folder_procs_map: dict[str, dict] = {}
        self.closed_tabs: list[str] = []
        self.events: list[str] = []
        self.git_cmds: list[list[str]] = []
        self.gh_fail = False
        self.orca_fail = False
        self.on_after_close = None
        self.on_before_remove = None
        self.on_after_remove = None

        real_sub = subprocess.run

        def fake_run(argv, *, env=None):
            cmd = list(argv)
            if cmd[0] == 'git':
                self.git_cmds.append(cmd)
                for sub_w in ('rev-parse', 'status', 'ls-files', 'update-ref'):
                    if sub_w in cmd:
                        self.events.append(f'git:{sub_w}')
                        break
                p = real_sub(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, timeout=30.0, env=env)
                return p.returncode, p.stdout, p.stderr
            if cmd[0] == 'gh':
                if self.gh_fail:
                    return 1, '', 'gh error'
                ep = cmd[-1]
                if 'pulls?state=open' in ep:
                    return 0, json.dumps([self.open_prs]), ''
                if ep == 'repos/example-owner/demo':
                    return 0, json.dumps(self.repo_meta), ''
                num = int(ep.rsplit('/', 1)[1])
                return 0, json.dumps(self.prs[num]), ''
            if cmd[0] == 'orca-ide':
                if self.orca_fail:
                    return 1, '', 'orca error'
                meta = {'runtimeId': self.runtime_id}
                if cmd[1:3] == ['terminal', 'list']:
                    res = {'terminals': [dict(t) for t in self.terminals], 'totalCount': len(self.terminals),
                           'truncated': False, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                           'topologyRevisions': dict(self.topo_revs)}
                    return 0, json.dumps({'ok': True, 'result': res, '_meta': meta}), ''
                if cmd[1:3] == ['terminal', 'show']:
                    h = cmd[cmd.index('--terminal') + 1]
                    self.events.append(f'orca:show:{h}')
                    row = self.show_override.get(h, next((dict(t) for t in self.terminals if t['handle'] == h), None))
                    rt = self.show_runtime_id if self.show_runtime_id is not None else self.runtime_id
                    return 0, json.dumps({'ok': True, 'result': {'terminal': row}, '_meta': {'runtimeId': rt}}), ''
                if cmd[1:3] == ['terminal', 'close']:
                    h = cmd[cmd.index('--terminal') + 1]
                    self.events.append(f'orca:close:{h}')
                    self.closed_tabs.append(h)
                    tid = next((t.get('tabId') for t in self.terminals if t['handle'] == h), None)
                    if not self.keep_tab_after_close:
                        self.terminals = [t for t in self.terminals if t['handle'] != h]
                        if tid in self.saved_tabs:
                            del self.saved_tabs[tid]
                    if self.on_after_close:
                        self.on_after_close(h)
                    if self.close_reply_override is not None:
                        return 0, json.dumps(self.close_reply_override), ''
                    rt = self.close_runtime_id if self.close_runtime_id is not None else self.runtime_id
                    return 0, json.dumps({'ok': True, 'result': {'close': {'handle': h, 'closeMode': 'tab', 'ptyStopVerdict': None}}, '_meta': {'runtimeId': rt}}), ''
                if cmd[1:3] == ['agent', 'list']:
                    res = {'agents': list(self.agents), 'truncated': False, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
                    return 0, json.dumps({'ok': True, 'result': res, '_meta': meta}), ''
            if cmd[0] == c.pod_bin() or cmd[0].endswith('/pod') or cmd[0] == 'pod':
                return self.pod_rc, json.dumps({'schema': 'pod-objectives/v1', 'objectives': list(self.pod_open)}), ''
            if cmd[0] == 'sudo' and 'om_cleanup_state.py' in ' '.join(cmd):
                sub = cmd[cmd.index(next(x for x in cmd if x.endswith('om_cleanup_state.py'))) + 1:]
                if sub[0] == 'role-reservations':
                    return 0, json.dumps(self.roles), ''
                if sub[0] == 'presentation':
                    return 0, json.dumps({'records': list(self.pres)}), ''
                if sub[0] == 'terminal-cwds':
                    return 0, json.dumps({'terminals': dict(self.cwds)}), ''
                if sub[0] == 'folder-procs':
                    self.events.append('state:folder-procs')
                    return 0, json.dumps(self.folder_procs_map.get(sub[1], {'held': False, 'reason': ''})), ''
            raise AssertionError(f'Unexpected command: {cmd}')

        real_apply = wt._apply_worktree

        def wrapped_apply(cmd, project, task, parent, display, no_parent=False, *, final_check=None, quiet=False):
            if self.on_before_remove:
                self.on_before_remove(task)
            self.events.append(f'wt:remove:{task}')
            rc = real_apply(cmd, project, task, parent, display, no_parent, final_check=final_check, quiet=quiet)
            if self.on_after_remove:
                self.on_after_remove(task)
            return rc

        self._stack.enter_context(patch.object(c, 'HOME', self.home))
        self._stack.enter_context(patch.object(wt, 'HOME', self.home))
        self._stack.enter_context(patch.object(c, 'config', lambda: {'repos': {'demo': {}}}))
        self._stack.enter_context(patch.object(wt, 'config', lambda: {'repos': {'demo': {}}}))
        self._stack.enter_context(patch.object(tc, '_run', side_effect=fake_run))
        self._stack.enter_context(patch.object(wt, '_apply_worktree', side_effect=wrapped_apply))
        self._stack.enter_context(patch('om_project_contract.enforce', lambda *a, **k: None))
        self._stack.enter_context(patch.object(wt, 'assert_not_role', lambda *a, **k: None))
        self._stack.enter_context(patch.object(wt, '_run_pod_all', side_effect=lambda env=None: (
            self.pod_rc, json.dumps({'schema': 'pod-objectives/v1', 'objectives': list(self.pod_open)}))))
        self._stack.enter_context(patch.object(wt, '_run_orca_terminals', side_effect=lambda: {
            'terminals': [dict(t) for t in self.terminals], 'totalCount': len(self.terminals),
            'truncated': False, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
            'topologyRevisions': dict(self.topo_revs)}))
        self._stack.enter_context(patch.object(wt, '_run_orca_terminal_cwds', side_effect=lambda: dict(self.cwds)))
        self._stack.enter_context(patch.object(wt, '_run_orca_agents', side_effect=lambda: {
            'agents': list(self.agents), 'truncated': False,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}))
        self._stack.enter_context(patch.object(prune, 'owner_saved_panes', side_effect=lambda: {
            'tabs': dict(self.saved_tabs), 'revisions': dict(self.saved_revs), 'conversations': {}}))
        if hasattr(wt, '_release_job_holders'):
            self._stack.enter_context(patch.object(wt, '_release_job_holders', lambda *a, **k: []))
        clean_env = {k: v for k, v in os.environ.items() if k not in ('POD_STATE_HOME', 'XDG_STATE_HOME')}
        self._stack.enter_context(patch.dict(os.environ, clean_env, clear=True))

    def _git(self, d: pathlib.Path, *args: str) -> str:
        return subprocess.check_output(['git', '-C', str(d), *args], text=True, stderr=subprocess.STDOUT).strip()

    def _cleanup_job(self, name: str, dest: pathlib.Path, br: str) -> None:
        subprocess.run(['git', '-C', str(self.repo_root), 'worktree', 'unlock', str(dest)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(['git', '-C', str(self.repo_root), 'worktree', 'remove', '--force', str(dest)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if dest.is_symlink():
            dest.unlink(missing_ok=True)
        elif dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        subprocess.run(['git', '-C', str(self.repo_root), 'worktree', 'prune'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(['git', '-C', str(self.repo_root), 'branch', '-D', br],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (self.home / '.local/state/pod/objectives/example-owner-demo' / f'{name}.jsonl').unlink(missing_ok=True)

    def _write_pod_log(self, obj_id: str, dest: pathlib.Path, br: str, pr: int | None, *,
                       merged: bool = True, dropped: bool = False, delivery: str | None = None,
                       at: str = '2026-01-01T00:00:00Z', intent_pr: int | None = None,
                       intent_head: str | None = None, target: str = 'main',
                       intent_target: str | None = None) -> None:
        log_dir = self.home / '.local/state/pod/objectives/example-owner-demo'
        log_dir.mkdir(parents=True, exist_ok=True)
        first: dict = {'kind': 'objective', 'id': obj_id, 'repository': 'example-owner/demo',
                       'worktree': str(dest), 'branch': br, 'target': target, 'at': at}
        if pr is not None:
            first['pr'] = pr
        if delivery is not None:
            first['delivery'] = delivery
        rows = [first]
        if dropped:
            rows.append({'kind': 'objective', 'dropped': True, 'at': at})
        elif merged:
            intent: dict = {'kind': 'effect', 'id': 'm1', 'phase': 'intent', 'effect': 'merge', 'at': at}
            if (ipr := intent_pr if intent_pr is not None else pr) is not None:
                intent['pr'] = ipr
            if intent_head is not None:
                intent['head'] = intent_head
            if (itgt := intent_target if intent_target is not None else target) is not None:
                intent['target'] = itgt
            rows.append(intent)
            rows.append({'kind': 'effect', 'id': 'm1', 'phase': 'outcome', 'effect': 'merge',
                         'merged': True, 'merge_commit': 'b' * 40, 'at': at})
        (log_dir / f'{obj_id}.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')

    def _make_job(self, name: str, pr: int, *, with_tab: bool = True, merged: bool = True,
                  branch: str | None = None, obj_pr: int | None = ..., target: str = 'main') -> tuple[pathlib.Path, str, str]:
        br = branch or f'om/{name}'
        dest = self.wt_parent / name
        self._git(self.repo_root, 'worktree', 'add', '-b', br, str(dest), 'main')
        (dest / f'{name}.txt').write_text('change\n', encoding='utf-8')
        self._git(dest, 'add', f'{name}.txt')
        self._git(dest, 'commit', '-m', f'work {name}')
        sha = self._git(dest, 'rev-parse', 'HEAD')
        self.prs[pr] = {
            'number': pr, 'state': 'closed' if merged else 'open',
            'merged_at': '2026-01-02T00:00:00Z' if merged else None,
            'merge_commit_sha': 'b' * 40 if merged else None,
            'head': {'ref': br, 'sha': sha}, 'base': {'ref': target},
        }
        self._write_pod_log(name, dest, br, pr if obj_pr is ... else obj_pr, merged=merged,
                            intent_pr=pr, intent_head=sha, target=target, intent_target=target)
        if with_tab:
            self._add_tab(name, dest)
        return dest, br, sha

    def _add_tab(self, name: str, dest: pathlib.Path, **extra) -> dict:
        h, tid, lid, wid = f'term_{name}', f'tab-{name}', f'leaf-{name}', f'demo::{dest}'
        row = {
            'handle': h, 'executionHostId': 'local', 'connected': False, 'verdict': 'exited',
            'ptyId': None, 'incarnationId': None, 'writable': False, 'worktreeId': wid,
            'tabId': tid, 'leafId': lid, 'worktreePath': str(dest), **extra,
        }
        self.terminals.append(row)
        self.pres.append({'role': 'coordinator', 'worktree': str(dest), 'terminal': h})
        self.topo_revs[wid] = 1
        self.saved_tabs[tid] = (wid, [lid])
        return row

    def _branch_exists(self, br: str) -> bool:
        return bool(self._git(self.repo_root, 'branch', '--list', br))

    def test_happy_path_preview_apply_order_quiet_stdout_and_no_github_push(self):
        dest, br, sha = self._make_job('job-1', 10, obj_pr=None)
        previews: list[dict] = []
        logs: list[str] = []

        # Preview removes nothing
        prev = self.tca.run_cleanup(projects=['demo'], apply=False, on_preview=previews.append)
        self.assertEqual(prev['mode'], 'preview')
        self.assertEqual([w['kind'] for w in prev['projects']['demo']['would_remove']], ['tab', 'folder', 'local-branch'])
        self.assertTrue(dest.exists() and self._branch_exists(br) and len(self.terminals) == 1)
        self.assertEqual(len(previews), 1)

        # Apply removes tab -> folder -> local branch, emits zero stdout (a1.13), never pushes to GitHub
        self.events.clear()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            res = self.tca.run_cleanup(projects=['demo'], apply=True, on_log=logs.append)
        self.assertEqual(buf.getvalue(), '')
        d = res['projects']['demo']
        self.assertEqual(d['errors'], [])
        self.assertEqual(d['kept'], [])
        self.assertEqual([(r['kind'], r['name']) for r in d['removed']],
                         [('tab', 'term_job-1'), ('folder', 'job-1'), ('local-branch', br)])
        self.assertFalse(dest.exists())
        self.assertFalse(self._branch_exists(br))
        self.assertEqual(self.closed_tabs, ['term_job-1'])
        self.assertFalse(any('push' in cmd for cmd in self.git_cmds))
        i_show = self.events.index('orca:show:term_job-1')
        i_close = self.events.index('orca:close:term_job-1')
        i_rm = self.events.index('wt:remove:job-1')
        i_ref = self.events.index('git:update-ref')
        self.assertLess(i_show, i_close)
        self.assertLess(i_close, i_rm)
        self.assertLess(i_rm, i_ref)
        self.assertEqual(len(logs), 3)
        self.assertIn(sha[:12], logs[1])

    def test_five_folder_cap_left_over_and_root_apply_refused(self):
        jobs = [self._make_job(f'cap-{i}', 20 + i, with_tab=False) for i in range(7)]
        with patch('os.geteuid', return_value=0):
            with self.assertRaisesRegex(ValueError, 'never as root'):
                self.tca.run_cleanup(projects=['demo'], apply=True)
        res = self.tca.run_cleanup(projects=['demo'], apply=True)
        d = res['projects']['demo']
        self.assertEqual(d['errors'], [])
        self.assertEqual(len([r for r in d['removed'] if r['kind'] == 'folder']), 5)
        self.assertEqual(len(d['left_over']), 2)
        self.assertEqual(sum(1 for dest, _, _ in jobs if dest.exists()), 2)

    def test_cleanup_lock_busy_symlink_and_unsafe_path(self):
        lp = self.tmp / 'clean.lock'
        with self.tca.cleanup_lock(lp):
            with self.assertRaises(self.tca.CleanupBusy):
                with self.tca.cleanup_lock(lp):
                    pass
        sym = self.tmp / 'sym.lock'
        sym.symlink_to(lp)
        with self.assertRaises(self.tc.ReadError):
            with self.tca.cleanup_lock(sym):
                pass
        with self.assertRaises(self.tc.ReadError):
            with self.tca.cleanup_lock(pathlib.Path('relative/clean.lock')):
                pass
        # a1.2: body OSError / BlockingIOError / BrokenPipeError propagate unchanged (never CleanupBusy / ReadError)
        with self.assertRaises(BrokenPipeError):
            with self.tca.cleanup_lock(lp):
                raise BrokenPipeError('callback pipe closed')
        with self.assertRaises(BlockingIOError):
            with self.tca.cleanup_lock(lp):
                raise BlockingIOError('body non-blocking io')
        # Also verify on_preview callback BrokenPipeError propagates unchanged through run_cleanup
        self._make_job('pipe-job', 19, with_tab=False)
        with self.assertRaises(BrokenPipeError):
            self.tca.run_cleanup(projects=['demo'], apply=False, lock_path=lp,
                                 on_preview=lambda _p: (_ for _ in ()).throw(BrokenPipeError('stderr pipe')))

    def test_a1_1_pod_checkout_lock_symlink_halts_without_closing_later_tabs_and_a1_4_cwd_guard(self):
        # a1.1: symlinked Pod checkout lock directory is an error that halts the run before closing later tabs
        d1, br1, _ = self._make_job('a-lock-err', 150)
        d2, br2, _ = self._make_job('z-later-tab', 151)
        pod_dir = self.home / '.local/state/pod'
        pod_dir.mkdir(parents=True, exist_ok=True)
        real_locks = self.tmp / 'elsewhere-locks'
        real_locks.mkdir()
        (pod_dir / 'run-locks').symlink_to(real_locks)
        res = self.tca.run_cleanup(projects=['demo'], apply=True)
        d = res['projects']['demo']
        self.assertTrue(any('symlink' in e for e in d['errors']), msg=str(d))
        self.assertEqual(self.closed_tabs, ['term_a-lock-err'])
        self.assertNotIn('term_z-later-tab', self.closed_tabs)
        self.assertTrue(d1.exists() and self._branch_exists(br1))
        self.assertTrue(d2.exists() and self._branch_exists(br2))
        (pod_dir / 'run-locks').unlink()
        self._cleanup_job('a-lock-err', d1, br1)
        self._cleanup_job('z-later-tab', d2, br2)

        # Real Pod checkout lock contention ('holds the checkout lock') stays benign kept with 0 errors
        self.terminals.clear(); self.pres.clear(); self.saved_tabs.clear(); self.closed_tabs.clear()
        d3, br3, _ = self._make_job('contended-wt', 152, with_tab=False)
        with patch.object(self.wt, '_pod_checkout_locks',
                          side_effect=ValueError('A Pod command holds the checkout lock for this worktree; no worktree was removed.')):
            res_c = self.tca.run_cleanup(projects=['demo'], apply=True)
        dc = res_c['projects']['demo']
        self.assertEqual(dc['errors'], [])
        self.assertTrue(d3.exists() and self._branch_exists(br3))
        self.assertTrue(any('holds the checkout lock' in k['reason'] for k in dc['kept']), msg=str(dc))
        self._cleanup_job('contended-wt', d3, br3)

        # a1.4 advisory: non-empty cwd_map entry for handle without pane key blocks _close_tab
        self.terminals.clear(); self.pres.clear(); self.saved_tabs.clear(); self.closed_tabs.clear(); self.cwds.clear()
        d4, br4, _ = self._make_job('cwd-nopane', 153)
        self.cwds['term_cwd-nopane'] = [{'pane': None, 'cwd': str(self.tmp)}]
        res_p = self.tca.run_cleanup(projects=['demo'], apply=True)
        dp = res_p['projects']['demo']
        self.assertEqual(self.closed_tabs, [])
        self.assertEqual(dp['removed'], [])
        self.assertTrue(d4.exists() and self._branch_exists(br4))
        self.assertTrue(any('changed before close' in k['reason'] for k in dp['kept']), msg=str(dp))

    def test_hard_exclusions_roles_director_analysts_keep_list_and_dirty_states(self):
        for i, role_name in enumerate(('lead', 'director', 'analysts')):
            self._make_job(role_name, 300 + i, with_tab=False)
        d_res, br_res, _ = self._make_job('reserved-seat', 309, with_tab=False)
        self.roles['roles'][str(d_res)] = 'reserved lead worktree'
        d_keep, br_keep, _ = self._make_job('keep-me', 31, with_tab=False)
        d_dirty, br_dirty, _ = self._make_job('dirty-wt', 32, with_tab=False)
        (d_dirty / 'untracked.txt').write_text('keep\n', encoding='utf-8')
        d_ign, br_ign, _ = self._make_job('ign-wt', 33, with_tab=False)
        (d_ign / '.gitignore').write_text('*.secret\n', encoding='utf-8')
        self._git(d_ign, 'add', '.gitignore')
        self._git(d_ign, 'commit', '-m', 'ignore')
        self.prs[33]['head']['sha'] = self._git(d_ign, 'rev-parse', 'HEAD')
        self._write_pod_log('ign-wt', d_ign, br_ign, 33, merged=True, intent_pr=33, intent_head=self.prs[33]['head']['sha'])
        (d_ign / 'unique.secret').write_text('keep\n', encoding='utf-8')
        d_unp, br_unp, _ = self._make_job('unpushed-wt', 34, with_tab=False)
        (d_unp / 'extra.txt').write_text('local\n', encoding='utf-8')
        self._git(d_unp, 'add', 'extra.txt')
        self._git(d_unp, 'commit', '-m', 'unpushed')
        d_base, br_base, _ = self._make_job('pr-base-wt', 35, with_tab=False)
        self.open_prs.append({'number': 99, 'state': 'open', 'head': {'ref': 'om/child'}, 'base': {'ref': br_base}})
        d_proc, br_proc, _ = self._make_job('proc-wt', 36, with_tab=False)
        self.folder_procs_map[str(d_proc)] = {'held': True, 'reason': 'live process or socket in folder'}

        res = self.tca.run_cleanup(projects=['demo'], apply=True, keep={'demo/keep-me'})
        d = res['projects']['demo']
        self.assertEqual(d['removed'], [])
        for path, br in ((d_res, br_res), (d_keep, br_keep), (d_dirty, br_dirty), (d_ign, br_ign),
                         (d_unp, br_unp), (d_base, br_base), (d_proc, br_proc)):
            self.assertTrue(path.exists() and self._branch_exists(br), msg=str(path))
        for role_name in ('lead', 'director', 'analysts'):
            self.assertTrue((self.wt_parent / role_name).exists())
        self.assertIn(('worktree:keep-me', 'on keep list'), [(k['item'], k['reason']) for k in d['kept']])
        self.assertIsNotNone(self.tca._is_excluded('os', self.home / 'dev/os', self.home / 'worktrees/os/director', 'om/any'))
        self.assertIsNotNone(self.tca._is_excluded('demo', self.repo_root, self.home / 'worktrees/other/wt', 'om/any'))

    def test_a1_1_a1_2_saved_single_pane_strict_processless_and_real_agent_envelope(self):
        # Multi-pane saved layout and live agent by worktreeId keep folder with 0 errors
        d1, br1, _ = self._make_job('multi-pane', 40)
        self.saved_tabs['tab-multi-pane'] = (f'demo::{d1}', ['leaf-multi-pane', 'leaf-extra'])
        d3, br3, _ = self._make_job('agent-wt', 42, with_tab=False)
        self.agents.append({'hostId': 'local', 'kind': 'claude', 'state': 'working',
                            'worktreeId': f'demo::{d3}', 'orcaSessionId': 'sess-1'})
        res = self.tca.run_cleanup(projects=['demo'], apply=True)
        d = res['projects']['demo']
        self.assertEqual(d['errors'], [])
        self.assertEqual(d['removed'], [])
        self.assertEqual(self.closed_tabs, [])
        for path, br in ((d1, br1), (d3, br3)):
            self.assertTrue(path.exists() and self._branch_exists(br))
        # Disconnected-but-writable terminal keeps tab & folder (a1.2 strict processless)
        self.terminals.clear(); self.pres.clear(); self.saved_tabs.clear(); self.agents.clear()
        self._cleanup_job('multi-pane', d1, br1); self._cleanup_job('agent-wt', d3, br3)
        d2, br2, _ = self._make_job('writable-tab', 41, with_tab=False)
        self._add_tab('writable-tab', d2, writable=True)
        res2 = self.tca.run_cleanup(projects=['demo'], apply=True)
        self.assertEqual(res2['projects']['demo']['removed'], [])
        self.assertEqual(self.closed_tabs, [])
        self.assertTrue(d2.exists() and self._branch_exists(br2))

    def test_a1_3_terminal_show_mismatch_bad_close_reply_and_tab_still_present(self):
        for case in ('show-runtime', 'show-leaf', 'show-live', 'bad-close', 'still-present'):
            with self.subTest(case=case):
                self.terminals.clear(); self.pres.clear(); self.saved_tabs.clear(); self.closed_tabs.clear()
                self.show_override.clear(); self.show_runtime_id = None; self.close_reply_override = None
                self.keep_tab_after_close = False
                name = f'tab-{case}'
                dest, br, _ = self._make_job(name, 50)
                try:
                    h = f'term_{name}'
                    row = dict(self.terminals[0])
                    if case == 'show-runtime':
                        self.show_runtime_id = 'rt-other-9999'
                    elif case == 'show-leaf':
                        self.show_override[h] = {**row, 'leafId': 'leaf-different'}
                    elif case == 'show-live':
                        self.show_override[h] = {**row, 'connected': True, 'writable': True, 'ptyId': 'pty-1'}
                    elif case == 'bad-close':
                        self.close_reply_override = {'ok': True, 'result': {'close': {'handle': h, 'closeMode': 'pane', 'ptyStopVerdict': None}}, '_meta': {'runtimeId': self.runtime_id}}
                    elif case == 'still-present':
                        self.keep_tab_after_close = True
                    res = self.tca.run_cleanup(projects=['demo'], apply=True)
                    d = res['projects']['demo']
                    self.assertTrue(dest.exists() and self._branch_exists(br))
                    self.assertEqual([r for r in d['removed'] if r['kind'] in ('folder', 'local-branch')], [])
                    if case.startswith('show-'):
                        self.assertEqual(self.closed_tabs, [])
                        self.assertTrue(any('terminal show mismatch' in k['reason'] for k in d['kept']))
                    else:
                        self.assertTrue(d['errors'])
                finally:
                    self._cleanup_job(name, dest, br)

    def test_a1_4_late_processless_tab_caught_in_final_when_preview_saw_zero_tabs(self):
        dest, br, _ = self._make_job('zero-tab', 60, with_tab=False)
        injected = {'done': False}

        def inject_late_tab(task):
            if task == 'zero-tab' and not injected['done']:
                injected['done'] = True
                self._add_tab('zero-tab', dest)

        self.on_before_remove = inject_late_tab
        res = self.tca.run_cleanup(projects=['demo'], apply=True)
        d = res['projects']['demo']
        self.assertEqual(d['removed'], [])
        self.assertTrue(dest.exists() and self._branch_exists(br))
        self.assertTrue(any('late or unexpected Orca tab' in k['reason'] for k in d['kept']))

    def test_a1_10_final_runs_folder_procs_before_fast_local_git_checks_and_a1_16(self):
        dest, br, _ = self._make_job('order-final', 65, with_tab=False)
        self.events.clear()
        res = self.tca.run_cleanup(projects=['demo'], apply=True)
        self.assertEqual(res['projects']['demo']['errors'], [])
        self.assertFalse(dest.exists())
        self.assertFalse(self._branch_exists(br))
        after_wt = self.events[self.events.index('wt:remove:order-final'):]
        i_proc = after_wt.index('state:folder-procs')
        i_rp = after_wt.index('git:rev-parse')
        i_st = after_wt.index('git:status')
        self.assertLess(i_proc, i_rp)
        self.assertLess(i_proc, i_st)
        with self.assertRaisesRegex(ValueError, 'registered task worktree'):
            self.tc.folder_procs(str(self.repo_root))

    def test_stop_between_preview_and_step1_tab_close(self):
        cases = ('dirty', 'ignored', 'lock', 'new-commit', 'open-pod', 'open-pr', 'live-proc', 'role', 'runtime-changed')
        for idx, case in enumerate(cases):
            with self.subTest(case=case):
                self.terminals.clear(); self.pres.clear(); self.saved_tabs.clear(); self.closed_tabs.clear()
                self.open_prs.clear(); self.pod_open.clear(); self.folder_procs_map.clear()
                self.roles = {'roles': {}, 'branches': {}}; self.runtime_id = f'rt-pre-{idx}'
                name = f'pre-{case}'
                dest, br, _ = self._make_job(name, 70 + idx)
                try:
                    def mutate_after_preview(_preview):
                        if case == 'dirty':
                            (dest / 'late.txt').write_text('x\n', encoding='utf-8')
                        elif case == 'ignored':
                            (dest / '.gitignore').write_text('*.tmp\n', encoding='utf-8')
                            (dest / 'a.tmp').write_text('x\n', encoding='utf-8')
                        elif case == 'lock':
                            self._git(self.repo_root, 'worktree', 'lock', str(dest))
                        elif case == 'new-commit':
                            (dest / 'c2.txt').write_text('c2\n', encoding='utf-8')
                            self._git(dest, 'add', 'c2.txt'); self._git(dest, 'commit', '-m', 'c2')
                        elif case == 'open-pod':
                            self.pod_open.append({'objective': 'late-open', 'repository': 'example-owner/demo',
                                                  'worktree': str(dest), 'branch': br, 'run': None, 'pr': None,
                                                  'target': 'main', 'opened': '2026-01-04T00:00:00Z', 'unaccepted': []})
                        elif case == 'open-pr':
                            self.open_prs.append({'number': 500 + idx, 'state': 'open', 'head': {'ref': 'om/sub'}, 'base': {'ref': br}})
                        elif case == 'live-proc':
                            self.folder_procs_map[str(dest)] = {'held': True, 'reason': 'live process in folder'}
                        elif case == 'role':
                            self.roles['roles'][str(dest)] = 'reserved lead worktree'
                        elif case == 'runtime-changed':
                            self.runtime_id = f'rt-restarted-{idx}'

                    res = self.tca.run_cleanup(projects=['demo'], apply=True, on_preview=mutate_after_preview)
                    d = res['projects']['demo']
                    self.assertEqual(self.closed_tabs, [])
                    self.assertEqual(d['removed'], [])
                    self.assertTrue(dest.exists() and self._branch_exists(br))
                    self.assertTrue(d['kept'])
                finally:
                    self._cleanup_job(name, dest, br)

    def test_stop_between_step1_tab_close_and_step2_folder_remove(self):
        cases = ('late-tab', 'live-proc', 'open-pr', 'role', 'inode-swap', 'dirty', 'lock', 'submodule', 'hidden-flag', 'new-commit')
        for idx, case in enumerate(cases):
            with self.subTest(case=case):
                self.terminals.clear(); self.pres.clear(); self.saved_tabs.clear(); self.closed_tabs.clear()
                self.open_prs.clear(); self.folder_procs_map.clear(); self.roles = {'roles': {}, 'branches': {}}
                self.on_after_close = None; self.on_before_remove = None
                name = f'mid-{case}'
                dest, br, _ = self._make_job(name, 90 + idx)
                backup = self.tmp / f'moved-{idx}'
                try:
                    def mutate_after_close(_h):
                        if case == 'late-tab':
                            self._add_tab(f'late-{idx}', dest)
                        elif case == 'live-proc':
                            self.folder_procs_map[str(dest)] = {'held': True, 'reason': 'live process'}
                        elif case == 'open-pr':
                            self.open_prs.append({'number': 600 + idx, 'state': 'open', 'head': {'ref': br}, 'base': {'ref': 'main'}})
                        elif case == 'role':
                            self.roles['branches'][br] = 'reserved lead branch'
                        elif case == 'inode-swap':
                            dest.rename(backup)
                            dest.mkdir()
                            (dest / '.git').write_text((backup / '.git').read_text(encoding='utf-8'), encoding='utf-8')
                        elif case == 'dirty':
                            (dest / 'mid.txt').write_text('dirty\n', encoding='utf-8')
                        elif case == 'lock':
                            self._git(self.repo_root, 'worktree', 'lock', str(dest))
                        elif case == 'submodule':
                            (dest / '.gitmodules').write_text('[submodule "x"]\n', encoding='utf-8')
                        elif case == 'hidden-flag':
                            self._git(dest, 'update-index', '--assume-unchanged', f'{name}.txt')
                        elif case == 'new-commit':
                            (dest / 'm2.txt').write_text('m2\n', encoding='utf-8')
                            self._git(dest, 'add', 'm2.txt'); self._git(dest, 'commit', '-m', 'm2')

                    self.on_after_close = mutate_after_close
                    res = self.tca.run_cleanup(projects=['demo'], apply=True)
                    d = res['projects']['demo']
                    self.assertEqual(len(self.closed_tabs), 1)
                    self.assertEqual([r['kind'] for r in d['removed']], ['tab'])
                    self.assertTrue(dest.exists() and self._branch_exists(br))
                    self.assertTrue(any('tab closed, folder kept:' in k['reason'] for k in d['kept']), msg=str(d))
                finally:
                    self.on_after_close = None
                    if backup.exists():
                        shutil.rmtree(backup, ignore_errors=True)
                    self._cleanup_job(name, dest, br)

    def test_a1_14_folder_remove_errors_disposition_quiet_stdout_and_partial_report(self):
        # Verify real wt.execute(..., quiet=True) suppresses Git error output on stdout (a1.13)
        qbuf = io.StringIO()
        with contextlib.redirect_stdout(qbuf):
            with self.assertRaises(subprocess.CalledProcessError):
                self.wt.execute(['git', '-C', str(self.repo_root), 'worktree', 'remove', str(self.wt_parent / 'absent')], quiet=True)
        self.assertEqual(qbuf.getvalue(), '')

        for err_kind in ('called-process', 'timeout', 'os-gone'):
            with self.subTest(err_kind=err_kind):
                self.terminals.clear(); self.pres.clear(); self.saved_tabs.clear(); self.closed_tabs.clear()
                self.on_after_close = None; self.on_before_remove = None
                ok_name, bad_name = f'a-ok-{err_kind}', f'z-bad-{err_kind}'
                d_ok, br_ok, _ = self._make_job(ok_name, 110)
                d_bad, br_bad, _ = self._make_job(bad_name, 111)
                real_exec = self.wt.execute
                try:
                    def fail_second(cmd, *, quiet=False):
                        if str(d_bad) in cmd:
                            if err_kind == 'called-process':
                                raise subprocess.CalledProcessError(1, cmd, output='fatal: simulated git error\n')
                            if err_kind == 'timeout':
                                raise subprocess.TimeoutExpired(cmd, 30.0)
                            if err_kind == 'os-gone':
                                self._git(self.repo_root, 'worktree', 'remove', '--force', str(d_bad))
                                raise OSError('I/O failure')
                        return real_exec(cmd, quiet=quiet)

                    buf = io.StringIO()
                    with patch.object(self.wt, 'execute', side_effect=fail_second), contextlib.redirect_stdout(buf):
                        res = self.tca.run_cleanup(projects=['demo'], apply=True)
                    self.assertEqual(buf.getvalue(), '')
                    d = res['projects']['demo']
                    self.assertFalse(d_ok.exists())
                    self.assertFalse(self._branch_exists(br_ok))
                    self.assertIn(('folder', ok_name), [(r['kind'], r['name']) for r in d['removed']])
                    self.assertTrue(self._branch_exists(br_bad))
                    self.assertNotIn(('local-branch', br_bad), [(r['kind'], r['name']) for r in d['removed']])
                    self.assertTrue(d['errors'])
                    if err_kind == 'os-gone':
                        self.assertTrue(any('folder state unknown after error' in e for e in d['errors']), msg=str(d))
                    else:
                        self.assertTrue(d_bad.exists())
                        self.assertTrue(any('tab closed, folder kept (error)' in e for e in d['errors']), msg=str(d))
                finally:
                    self._cleanup_job(ok_name, d_ok, br_ok)
                    self._cleanup_job(bad_name, d_bad, br_bad)

    def test_stop_between_step2_folder_remove_and_step3_local_branch_delete(self):
        cases = ('moved', 'symref', 'repo-lock', 'open-pr-base', 'role-branch', 'open-pod', 'checked-out', 'gh-fail')
        for idx, case in enumerate(cases):
            with self.subTest(case=case):
                self.terminals.clear(); self.pres.clear(); self.saved_tabs.clear(); self.closed_tabs.clear()
                self.open_prs.clear(); self.pod_open.clear(); self.roles = {'roles': {}, 'branches': {}}
                self.gh_fail = False; self.on_after_remove = None
                name = f'post-{case}'
                dest, br, _ = self._make_job(name, 130 + idx, with_tab=False)
                co_dir = self.tmp / f'co-{idx}'
                try:
                    def mutate_after_remove(task):
                        if task != name:
                            return
                        if case == 'moved':
                            self._git(self.repo_root, 'update-ref', f'refs/heads/{br}', self._git(self.repo_root, 'rev-parse', 'main'))
                        elif case == 'symref':
                            self._git(self.repo_root, 'symbolic-ref', f'refs/heads/{br}', 'refs/heads/main')
                        elif case == 'repo-lock':
                            (self.repo_root / '.git/packed-refs.lock').write_text('lock\n', encoding='utf-8')
                        elif case == 'open-pr-base':
                            self.open_prs.append({'number': 700 + idx, 'state': 'open', 'head': {'ref': 'om/sub'}, 'base': {'ref': br}})
                        elif case == 'role-branch':
                            self.roles['branches'][br] = 'reserved lead branch'
                        elif case == 'open-pod':
                            self.pod_open.append({'objective': 'late-pod', 'repository': 'example-owner/demo',
                                                  'worktree': str(self.wt_parent / 'other'), 'branch': 'om/other',
                                                  'run': None, 'pr': None, 'target': br,
                                                  'opened': '2026-01-04T00:00:00Z', 'unaccepted': []})
                        elif case == 'checked-out':
                            self._git(self.repo_root, 'worktree', 'add', str(co_dir), br)
                        elif case == 'gh-fail':
                            self.gh_fail = True

                    self.on_after_remove = mutate_after_remove
                    res = self.tca.run_cleanup(projects=['demo'], apply=True)
                    d = res['projects']['demo']
                    self.assertFalse(dest.exists())
                    self.assertIn(('folder', name), [(r['kind'], r['name']) for r in d['removed']])
                    self.assertNotIn(('local-branch', br), [(r['kind'], r['name']) for r in d['removed']])
                    self.assertTrue(self._branch_exists(br), msg=case)
                    if case == 'gh-fail':
                        self.assertTrue(d['errors'])
                    else:
                        self.assertTrue(any(k['item'] == f'branch:{br}' for k in d['kept']), msg=str(d))
                finally:
                    self.on_after_remove = None
                    (self.repo_root / '.git/packed-refs.lock').unlink(missing_ok=True)
                    if co_dir.exists():
                        subprocess.run(['git', '-C', str(self.repo_root), 'worktree', 'remove', '--force', str(co_dir)],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    if case == 'symref':
                        subprocess.run(['git', '-C', str(self.repo_root), 'symbolic-ref', '-d', f'refs/heads/{br}'],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    self._cleanup_job(name, dest, br)

    def test_pr1_size_isolation_and_no_owner_host_literals(self):
        apply_src = (ROOT / 'kit/lib/om_task_cleanup_apply.py').read_text(encoding='utf-8')
        list_src = (ROOT / 'kit/lib/om_task_cleanup.py').read_text(encoding='utf-8')
        self.assertLessEqual(len(apply_src.splitlines()), 280)
        self.assertLessEqual(len(list_src.splitlines()), 420)
        self.assertNotIn('take_apply', list_src)
        self.assertIn('no caller outside tests in PR 1', apply_src)
        for forbidden in (f'/home/{c.OWNER}', *c.WORKSTATIONS):
            self.assertNotIn(forbidden, apply_src)
            self.assertNotIn(forbidden, (ROOT / 'tests/test_task_cleanup_apply.py').read_text(encoding='utf-8'))
        for path in (ROOT / 'kit').rglob('*.py'):
            if path.name == 'om_task_cleanup_apply.py':
                continue
            self.assertNotIn('om_task_cleanup_apply', path.read_text(encoding='utf-8'), msg=str(path))


if __name__ == '__main__':
    unittest.main()
