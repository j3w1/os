"""Regression tests for 5.0.1: role reservations, dotted project names, Orca worktree metadata; no advisor (#1289)."""
from __future__ import annotations

import support  # noqa: F401
import pathlib
import unittest
from unittest.mock import patch

import om_cleanup_state as cs  # noqa: E402
import om_core as c  # noqa: E402
import om_orca_names as names  # noqa: E402
import om_roles_thin as rt  # noqa: E402


class FakeRecords:
    def __init__(self, rows):
        self._rows = rows

    def reserved(self):
        return [row for row in self._rows if row.get('state') != 'retired']

    def rows(self):
        return list(self._rows)


class RoleReservationTests(unittest.TestCase):
    """5.0.0 called .items() on the list RoleRecords.reserved() returns, so every `tasks remove` refused."""

    def reservations(self, rows, project='os'):
        with patch.object(rt, 'RoleRecords', lambda *a, **k: FakeRecords(rows)), \
                patch.object(c, 'config', lambda: {'repos': {'os': {}, 'project.example.com': {}}}):
            return cs.role_reservations(project)

    def test_reserved_role_worktrees_of_the_project_are_kept(self):
        home = c.HOME / 'worktrees'
        rows = [
            {'role': 'director', 'project': 'os', 'worktree': str(home / 'os/director'), 'state': 'running'},
            {'role': 'lead', 'project': 'os', 'worktree': str(home / 'os/lead'), 'state': 'parked'},
            {'role': 'lead', 'project': 'project.example.com', 'worktree': str(home / 'project.example.com/lead'), 'state': 'running'},
            {'role': 'lead', 'project': 'os', 'worktree': str(home / 'os/old'), 'state': 'retired'},
        ]
        self.assertEqual(self.reservations(rows), {
            str(home / 'os/director'): 'reserved director worktree',
            str(home / 'os/lead'): 'reserved lead worktree',
        })
        self.assertEqual(list(self.reservations(rows, 'project.example.com')), [str(home / 'project.example.com/lead')])

    def test_a_record_without_a_worktree_refuses_instead_of_reading_as_empty(self):
        with self.assertRaises(ValueError):
            self.reservations([{'role': 'lead', 'project': 'os', 'state': 'running'}])

    def test_an_unregistered_project_refuses(self):
        with self.assertRaises(ValueError):
            self.reservations([], 'unknown-repo')


class DottedProjectTests(unittest.TestCase):
    def test_a_dotted_repository_has_a_status_path(self):
        path = rt.status_path('project.example.com', 'a' * 32)
        self.assertEqual(path.parent.parent.name, 'project.example.com')

    def test_traversal_is_still_refused(self):
        for bad in ('..', 'a/..', '../x', '.hidden/..'):
            with self.assertRaises(rt.RecordError):
                rt.status_path(bad, 'a' * 32)


class OrcaWorktreeMetadataTests(unittest.TestCase):
    """5.0.0 passed --name/--parent/--clear-parent, which `orca worktree set` refuses."""

    def call(self, *, parent_id=None, **kwargs):
        seen = []
        worktree = pathlib.Path('/w/t')

        def native(*args):
            seen.append(args)
            return {'worktree': {
                'id': 'repo::/w/t',
                'path': str(worktree),
                'hostId': 'local',
                'isMainWorktree': False,
                'parentWorktreeId': parent_id,
            }}

        names.created('os', worktree, native=native, **kwargs)
        return seen

    def test_display_name_and_parent_use_current_orca_flags(self):
        self.assertEqual(self.call(name='Task', parent='id:p', parent_id='p'), [(
            'worktree', 'set', '--worktree', 'path:/w/t', '--display-name', 'Task', '--parent-worktree', 'id:p')])

    def test_no_parent_uses_no_parent(self):
        self.assertEqual(self.call(no_parent=True), [('worktree', 'set', '--worktree', 'path:/w/t', '--no-parent')])

    def test_nothing_to_set_makes_no_call(self):
        self.assertEqual(self.call(), [])


class NoAdvisorLaunchTests(unittest.TestCase):
    def test_no_claude_role_launch_carries_an_advisor(self):
        """#1289: whatever an old record holds, no launch names an advisor."""
        import json

        import om_coordinator_launch as coord

        old_choices = ({}, {'advisor_enabled': True}, {'advisor_enabled': False},
                       {'advisor_enabled': True, 'advisor_choice': 'j3w1', 'advisor_model': 'claude-fable-5-2'})
        for role, project in (('director', 'os'), ('lead', 'os'), ('lead', 'pod'),
                              ('analyst', 'os'), ('coordinator', 'os')):
            for model, effort in (('claude-opus-5-5', 'medium'), ('claude-opus-5-6', 'high'),
                                  ('claude-opus-5-5', 'xhigh'), ('claude-sonnet-5-6', 'medium')):
                route = {'agent': 'claude', 'model': model, 'effort': effort}
                for old in old_choices:
                    with self.subTest(role=role, project=project, route=route, old=old):
                        if role in ('director', 'lead'):
                            argv = rt.provider_argv(dict(
                                old, role=role, project=project, worktree='/w/seat', branch='b', title='Seat',
                                requested_route=route, status_nonce='a' * 32, boot_id='boot-1',
                                provider_session='11111111-1111-1111-1111-111111111111'))
                        else:
                            argv = coord._claude_seat_argv(
                                'claude', role, route, project, dict(old, status_task='t', status_nonce='a' * 32),
                                '11111111-1111-1111-1111-111111111111', topic='t')
                        self.assertIn('statusLine', json.loads(argv[argv.index('--settings') + 1]))
                        self.assertNotIn('advisor', ' '.join(argv).lower())


class TerminalCwdTests(unittest.TestCase):
    """#1193: root reader extracts local Orca pane process cwds for owner processes."""

    def _add_proc(self, proc: pathlib.Path, pid: int, *, ppid: int = 1, sid: int = 100,
                  tty_nr: int = 0, env: bytes = b'', cwd: str = '/tmp'):
        p = proc / str(pid)
        p.mkdir()
        (p / 'stat').write_text(f'{pid} (sh) S {ppid} {pid} {sid} {tty_nr} 0\n', encoding='utf-8')
        (p / 'environ').write_bytes(env)
        (p / 'cwd').symlink_to(cwd)

    def test_terminal_cwds_reads_owner_orca_processes_and_includes_env_cleared_children(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            proc = pathlib.Path(tmp)
            # Pane shell in task-a
            self._add_proc(
                proc, 101, ppid=1, sid=101, tty_nr=34817,
                env=b'PATH=/usr/bin\0ORCA_TERMINAL_HANDLE=term_a\0ORCA_PANE_KEY=tab1:leaf1\0',
                cwd='/home/j3w1/worktrees/demo/task-a',
            )
            # Foreground child that cleared its environment (env -i) and cd'd into task-target
            self._add_proc(
                proc, 102, ppid=101, sid=101, tty_nr=34817,
                env=b'PATH=/usr/bin\0',
                cwd='/home/j3w1/worktrees/demo/task-target',
            )
            # Unrelated process outside the pane
            self._add_proc(
                proc, 200, ppid=1, sid=200, tty_nr=0,
                env=b'PATH=/usr/bin\0SHELL=/bin/zsh\0',
                cwd='/home/j3w1/worktrees/demo/task-b',
            )

            result = cs.terminal_cwds(proc=proc, owner_uid=os.getuid())
        self.assertEqual(result, {
            'terminals': {
                'term_a': [
                    {'pane': 'tab1:leaf1', 'cwd': '/home/j3w1/worktrees/demo/task-a'},
                    {'pane': 'tab1:leaf1', 'cwd': '/home/j3w1/worktrees/demo/task-target'},
                ],
            }
        })

    def test_terminal_cwds_fails_closed_on_oversized_environ(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            proc = pathlib.Path(tmp)
            self._add_proc(
                proc, 101, ppid=1, sid=101,
                env=b'A' * (cs._ENVIRON_LIMIT + 10),
                cwd='/home/j3w1/worktrees/demo/task-a',
            )
            with self.assertRaisesRegex(ValueError, 'exceeds read limit'):
                cs.terminal_cwds(proc=proc, owner_uid=os.getuid())

    def test_terminal_cwds_includes_non_owner_sudo_child_of_owner_pane(self):
        import os
        import tempfile

        owner_uid = os.getuid()
        with tempfile.TemporaryDirectory() as tmp:
            proc = pathlib.Path(tmp)
            # Owner pane shell in task-a
            self._add_proc(
                proc, 101, ppid=1, sid=101, tty_nr=34817,
                env=b'ORCA_TERMINAL_HANDLE=term_a\0ORCA_PANE_KEY=tab1:leaf1\0',
                cwd='/home/j3w1/worktrees/demo/task-a',
            )
            # Root sudo child of PID 101 that changed directory into task-target
            self._add_proc(
                proc, 102, ppid=101, sid=101, tty_nr=34817,
                env=b'',
                cwd='/home/j3w1/worktrees/demo/task-target',
            )
            real_stat = os.stat

            def fake_stat(path, *a, **k):
                st = real_stat(path, *a, **k)
                if str(path).endswith('/102'):
                    return type('S', (), {'st_uid': 0})()
                return st

            with patch('os.stat', side_effect=fake_stat):
                result = cs.terminal_cwds(proc=proc, owner_uid=owner_uid)
        self.assertEqual(result, {
            'terminals': {
                'term_a': [
                    {'pane': 'tab1:leaf1', 'cwd': '/home/j3w1/worktrees/demo/task-a'},
                    {'pane': 'tab1:leaf1', 'cwd': '/home/j3w1/worktrees/demo/task-target'},
                ],
            }
        })

    def test_terminal_cwds_handles_non_utf8_comm_bytes_in_stat(self):
        import os
        import tempfile

        owner_uid = os.getuid()
        with tempfile.TemporaryDirectory() as tmp:
            proc = pathlib.Path(tmp)
            self._add_proc(
                proc, 101, ppid=1, sid=101, tty_nr=34817,
                env=b'ORCA_TERMINAL_HANDLE=term_a\0ORCA_PANE_KEY=tab1:leaf1\0',
                cwd='/home/j3w1/worktrees/demo/task-a',
            )
            # Unrelated process with non-UTF-8 bytes in kernel comm field
            p_bad = proc / '202'
            p_bad.mkdir()
            (p_bad / 'stat').write_bytes(b'202 (bad\xffname) S 1 202 202 0 0\n')
            (p_bad / 'environ').write_bytes(b'')
            (p_bad / 'cwd').symlink_to('/tmp')
            result = cs.terminal_cwds(proc=proc, owner_uid=owner_uid)
        self.assertEqual(result, {
            'terminals': {
                'term_a': [{'pane': 'tab1:leaf1', 'cwd': '/home/j3w1/worktrees/demo/task-a'}],
            }
        })

    def test_terminal_cwds_ignores_unrelated_process_with_unreachable_cwd(self):
        import os
        import tempfile

        owner_uid = os.getuid()
        with tempfile.TemporaryDirectory() as tmp:
            proc = pathlib.Path(tmp)
            self._add_proc(
                proc, 101, ppid=1, sid=101, tty_nr=34817,
                env=b'ORCA_TERMINAL_HANDLE=term_a\0ORCA_PANE_KEY=tab1:leaf1\0',
                cwd='/home/j3w1/worktrees/demo/task-a',
            )
            # Unrelated mount-namespaced container/sandbox process with (unreachable) cwd
            self._add_proc(
                proc, 303, ppid=1, sid=303, tty_nr=0,
                env=b'',
                cwd='(unreachable)/app',
            )
            result = cs.terminal_cwds(proc=proc, owner_uid=owner_uid)
        self.assertEqual(result, {
            'terminals': {
                'term_a': [{'pane': 'tab1:leaf1', 'cwd': '/home/j3w1/worktrees/demo/task-a'}],
            }
        })


class SmallFinishedJobCleanupTests(unittest.TestCase):
    """#438 Part 1: small finished-job cleanup (manual owner apply, hourly preview-only)."""

    def setUp(self):
        import contextlib
        import json
        import os
        import subprocess
        import tempfile
        import om_task_cleanup as tc
        import om_worktree as wt

        self.tc, self.wt = tc, wt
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

        self.open_prs: list[dict] = []
        self.prs: dict[int, dict] = {}
        self.pod_open: list[dict] = []
        self.pod_rc = 0
        self.terminals: list[dict] = []
        self.terms_extra: dict = {}
        self.agents: list[dict] = []
        self.cwds: dict[str, list[dict]] = {}
        self.roles: dict = {'roles': {}, 'branches': {}}
        self.pres: list[dict] = []
        self.folder_procs_map: dict[str, dict] = {}
        self.closed_tabs: list[str] = []
        self.git_cmds: list[list[str]] = []
        self.gh_fail = False
        self.orca_fail = False
        self.proc_fail = False
        self.on_before_close = None
        self.on_after_close = None

        real_sub = subprocess.run
        self._real_sub = real_sub

        def fake_run(argv, *, env=None):
            cmd = list(argv)
            if cmd[0] == 'git':
                self.git_cmds.append(cmd)
                p = real_sub(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, timeout=30.0)
                return p.returncode, p.stdout, p.stderr
            if cmd[0] == 'gh':
                if self.gh_fail:
                    return 1, '', 'gh error'
                ep = cmd[-1]
                if 'pulls?state=open' in ep:
                    return 0, json.dumps([self.open_prs]), ''
                num = int(ep.rsplit('/', 1)[1])
                return 0, json.dumps(self.prs[num]), ''
            if cmd[0] == 'orca-ide':
                if self.orca_fail:
                    return 1, '', 'orca error'
                if cmd[1:3] == ['terminal', 'list']:
                    res = {'terminals': list(self.terminals), 'totalCount': len(self.terminals),
                           'hasMore': False, 'truncated': False,
                           'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                           **self.terms_extra}
                    return 0, json.dumps({'ok': True, 'result': res}), ''
                if cmd[1:3] == ['agent', 'list']:
                    res = {'agents': list(self.agents), 'totalCount': len(self.agents),
                           'hasMore': False, 'truncated': False,
                           'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
                    return 0, json.dumps({'ok': True, 'result': res}), ''
                if cmd[1:3] == ['terminal', 'close']:
                    h = cmd[cmd.index('--terminal') + 1]
                    if self.on_before_close:
                        self.on_before_close(h)
                    self.closed_tabs.append(h)
                    self.terminals = [t for t in self.terminals if t['handle'] != h]
                    if self.on_after_close:
                        self.on_after_close(h)
                    return 0, json.dumps({'ok': True, 'result': {'closed': True}}), ''
            if cmd[0] == c.pod_bin() or cmd[0].endswith('/pod') or cmd[0] == 'pod':
                return self.pod_rc, json.dumps({'objectives': list(self.pod_open)}), ''
            if cmd[0] == 'sudo' and 'om_cleanup_state.py' in ' '.join(cmd):
                sub = cmd[cmd.index(next(x for x in cmd if x.endswith('om_cleanup_state.py'))) + 1:]
                if sub[0] == 'role-reservations':
                    return 0, json.dumps(self.roles), ''
                if sub[0] == 'presentation':
                    return 0, json.dumps({'records': list(self.pres)}), ''
                if sub[0] == 'terminal-cwds':
                    return 0, json.dumps({'terminals': dict(self.cwds)}), ''
                if sub[0] == 'folder-procs':
                    if self.proc_fail:
                        return 1, '', 'proc unreadable'
                    return 0, json.dumps(self.folder_procs_map.get(sub[1], {'held': False, 'reason': ''})), ''
            raise AssertionError(f'Unexpected command: {cmd}')

        self._stack.enter_context(patch.object(c, 'HOME', self.home))
        self._stack.enter_context(patch.object(wt, 'HOME', self.home))
        self._stack.enter_context(patch.object(c, 'config', lambda: {'repos': {'demo': {}}}))
        self._stack.enter_context(patch.object(wt, 'config', lambda: {'repos': {'demo': {}}}))
        self._stack.enter_context(patch.object(tc, '_run', side_effect=fake_run))
        self._stack.enter_context(patch('om_project_contract.enforce', lambda *a, **k: None))
        self._stack.enter_context(patch.object(wt, 'assert_not_role', lambda *a, **k: None))
        self._stack.enter_context(patch.object(wt, '_run_pod_all', side_effect=lambda env=None: (
            self.pod_rc, json.dumps({'objectives': list(self.pod_open)}))))
        self._stack.enter_context(patch.object(wt, '_run_orca_terminals', side_effect=lambda: {
            'terminals': list(self.terminals), 'totalCount': len(self.terminals),
            'hasMore': False, 'truncated': False,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}, **self.terms_extra}))
        self._stack.enter_context(patch.object(wt, '_run_orca_terminal_cwds', side_effect=lambda: dict(self.cwds)))
        self._stack.enter_context(patch.object(wt, '_run_orca_agents', side_effect=lambda: {
            'agents': list(self.agents), 'totalCount': len(self.agents),
            'hasMore': False, 'truncated': False,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}))
        if hasattr(wt, '_release_job_holders'):
            self._stack.enter_context(patch.object(wt, '_release_job_holders', lambda *a, **k: []))
        self._stack.enter_context(patch.dict(os.environ, {'POD_STATE_HOME': '', 'XDG_STATE_HOME': ''}, clear=False))

    def _git(self, d: pathlib.Path, *args: str) -> str:
        import subprocess
        return subprocess.check_output(['git', '-C', str(d), *args], text=True, stderr=subprocess.STDOUT).strip()

    def _make_job(self, name: str, pr: int, *, merged: bool = True, dropped: bool = False,
                  delivery: str | None = None, with_log: bool = True, with_tab: bool = True,
                  commit_text: str = 'change', at: str = '2026-01-01T00:00:00Z',
                  pr_sha: str | None = None, branch: str | None = None) -> tuple[pathlib.Path, str, str]:
        import json
        br = branch or f'om/{name}'
        dest = self.wt_parent / name
        self._git(self.repo_root, 'worktree', 'add', '-b', br, str(dest), 'main')
        (dest / f'{name}.txt').write_text(commit_text + '\n', encoding='utf-8')
        self._git(dest, 'add', f'{name}.txt')
        self._git(dest, 'commit', '-m', f'work {name}')
        sha = self._git(dest, 'rev-parse', 'HEAD')
        self.prs[pr] = {
            'number': pr,
            'state': 'closed' if merged else 'open',
            'merged_at': '2026-01-02T00:00:00Z' if merged else None,
            'head': {'ref': br, 'sha': pr_sha or sha},
            'base': {'ref': 'main'},
        }
        if with_log:
            self._write_pod_log(name, dest, br, pr, merged=merged, dropped=dropped, delivery=delivery, at=at)
        if with_tab:
            h = f'term_{name}'
            self.terminals.append({
                'handle': h, 'executionHostId': 'local', 'connected': False, 'verdict': 'exited',
                'ptyId': None, 'incarnationId': None, 'writable': False,
                'tabId': f'tab-{name}', 'leafId': f'leaf-{name}', 'worktreePath': str(dest), 'cwd': str(dest),
            })
            self.pres.append({'role': 'coordinator', 'worktree': str(dest), 'terminal': h})
        return dest, br, sha

    def _write_pod_log(self, obj_id: str, dest: pathlib.Path, branch: str, pr: int | None, *,
                       merged: bool = True, dropped: bool = False, delivery: str | None = None,
                       at: str = '2026-01-01T00:00:00Z', repo: str = 'example-owner/demo') -> pathlib.Path:
        import json
        ns_dir = self.home / '.local/state/pod/objectives/example-owner-demo'
        ns_dir.mkdir(parents=True, exist_ok=True)
        p = ns_dir / f'{obj_id}.jsonl'
        first = {'kind': 'objective', 'id': obj_id, 'repository': repo, 'worktree': str(dest),
                 'branch': branch, 'target': 'main', 'at': at}
        if pr is not None:
            first['pr'] = pr
        if delivery is not None:
            first['delivery'] = delivery
        rows = [first]
        if dropped:
            rows.append({'kind': 'objective', 'dropped': True, 'at': at})
        elif merged:
            rows.append({'kind': 'effect', 'id': 'e1', 'effect': 'merge', 'at': at})
            rows.append({'kind': 'effect', 'id': 'e1', 'phase': 'outcome', 'merged': True, 'at': at})
        p.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
        return p

    def test_apply_clears_delivered_merged_clean_job_tab_folder_and_branch(self):
        dest, br, sha = self._make_job('issue-10', 10)
        # Issue staying open does not matter: PR #10 is merged and matches folder HEAD.
        prev = self.tc.run_cleanup(projects=['demo'], apply=False)
        self.assertEqual(prev['mode'], 'preview')
        self.assertEqual([r['kind'] for r in prev['projects']['demo']['would_remove']],
                         ['tab', 'folder', 'local-branch'])
        self.assertTrue(dest.exists())

        res = self.tc.run_cleanup(projects=['demo'], apply=True)
        rep = res['projects']['demo']
        self.assertEqual(rep['errors'], [])
        self.assertEqual(rep['kept'], [])
        self.assertEqual([(r['kind'], r['name']) for r in rep['removed']],
                         [('tab', 'term_issue-10'), ('folder', 'issue-10'), ('local-branch', br)])
        self.assertEqual(self.closed_tabs, ['term_issue-10'])
        self.assertFalse(dest.exists())
        branches = self._git(self.repo_root, 'branch', '--list', br)
        self.assertEqual(branches, '')
        self.assertFalse(any('push' in cmd for cmd in self.git_cmds))
        self.assertEqual(rep['removed'][1]['commit'], sha)

    def test_left_alone_cases_ineligible_jobs_and_roles(self):
        # 1. No Pod log, dropped Pod objective, delivery='none', and delivered-then-dropped folder
        d_nolog, _, _ = self._make_job('no-log', 20, with_log=False, with_tab=False)
        d_drop, _, _ = self._make_job('dropped-job', 21, dropped=True, with_tab=False)
        d_none, _, _ = self._make_job('nodeliv-job', 22, merged=False, delivery='none', with_tab=False)
        self.prs[22]['state'], self.prs[22]['merged_at'] = 'closed', '2026-01-02T00:00:00Z'
        d_reused, br_reused, _ = self._make_job('reused-job', 23, with_tab=False, at='2026-01-01T00:00:00Z')
        self._write_pod_log('reused-job-2', d_reused, br_reused, 24, dropped=True, at='2026-01-03T00:00:00Z')
        # 2. Branch is base of another open PR
        d_base, br_base, _ = self._make_job('stacked-base', 25, with_tab=False)
        self.open_prs.append({'number': 99, 'state': 'open', 'head': {'ref': 'om/child'}, 'base': {'ref': br_base}})
        # 3. Unmerged PR & PR head SHA mismatch
        d_unmerged, _, _ = self._make_job('unmerged-pr', 26, merged=True, with_tab=False)
        self.prs[26]['merged_at'] = None
        d_mismatch, _, _ = self._make_job('sha-mismatch', 27, pr_sha='a' * 40, with_tab=False)
        # 4. Role & analysts folders skipped silently
        self._git(self.repo_root, 'worktree', 'add', '-b', 'os/demo-lead', str(self.wt_parent / 'lead'), 'main')
        self._git(self.repo_root, 'worktree', 'add', '-b', 'om/analysts-hold', str(self.wt_parent / 'analysts'), 'main')

        res = self.tc.run_cleanup(projects=['demo'], apply=True)
        rep = res['projects']['demo']
        self.assertEqual(rep['removed'], [])
        kept = {k['item']: k['reason'] for k in rep['kept']}
        for item in ('worktree:no-log', 'worktree:dropped-job', 'worktree:nodeliv-job', 'worktree:reused-job'):
            self.assertIn('not ended by delivery', kept[item])
        self.assertIn('open PR #99', kept['worktree:stacked-base'])
        self.assertIn('not merged', kept['worktree:unmerged-pr'])
        self.assertIn('head differs', kept['worktree:sha-mismatch'])
        self.assertNotIn('worktree:lead', kept)
        self.assertNotIn('worktree:analysts', kept)
        for d in (d_nolog, d_drop, d_none, d_reused, d_base, d_unmerged, d_mismatch):
            self.assertTrue(d.exists())

    def test_two_folders_for_one_job_left_alone(self):
        d1, _, _ = self._make_job('job-a', 30, with_tab=False)
        d2, br2, _ = self._make_job('job-b', 31, with_log=False, with_tab=False)
        self._write_pod_log('job-b', d2, br2, 30, merged=True)
        res = self.tc.run_cleanup(projects=['demo'], apply=True)
        kept = {k['item']: k['reason'] for k in res['projects']['demo']['kept']}
        self.assertIn('another worktree also belongs to PR #30', kept['worktree:job-a'])
        self.assertTrue(d1.exists() and d2.exists())

    def test_dirty_ignored_hidden_submodule_locks_and_procs_left_alone(self):
        d_dirty, _, _ = self._make_job('dirty-wt', 40, with_tab=False)
        (d_dirty / 'dirty-wt.txt').write_text('modified\n', encoding='utf-8')

        d_ign, _, _ = self._make_job('ignored-wt', 41, with_tab=False)
        (self.repo_root / '.git/info/exclude').write_text('*.pyc\n__pycache__/\n', encoding='utf-8')
        (d_ign / '__pycache__').mkdir()
        (d_ign / '__pycache__/a.pyc').write_bytes(b'x')

        d_hidden, _, _ = self._make_job('hidden-wt', 42, with_tab=False)
        self._git(d_hidden, 'update-index', '--assume-unchanged', 'hidden-wt.txt')

        d_sub, _, _ = self._make_job('sub-wt', 43, with_tab=False)
        (d_sub / '.gitmodules').write_text('[submodule "x"]\n\tpath = x\n\turl = https://example.invalid/x.git\n', encoding='utf-8')
        self._git(d_sub, 'add', '.gitmodules')
        self._git(d_sub, 'commit', '-m', 'sub')
        self.prs[43]['head']['sha'] = self._git(d_sub, 'rev-parse', 'HEAD')

        d_lock, _, _ = self._make_job('locked-wt', 44, with_tab=False)
        self._git(self.repo_root, 'worktree', 'lock', '--reason', 'Pod job open', str(d_lock))

        d_rebase, _, _ = self._make_job('rebase-wt', 45, with_tab=False)
        gd = pathlib.Path((d_rebase / '.git').read_text(encoding='utf-8').strip().removeprefix('gitdir: '))
        (gd / 'rebase-merge').mkdir()

        d_proc, _, _ = self._make_job('proc-wt', 46, with_tab=False)
        self.folder_procs_map[str(d_proc)] = {'held': True, 'reason': 'Unix socket in folder'}

        res = self.tc.run_cleanup(projects=['demo'], apply=True)
        rep = res['projects']['demo']
        self.assertEqual(rep['removed'], [])
        kept = {k['item']: k['reason'] for k in rep['kept']}
        self.assertIn('working tree not empty', kept['worktree:dirty-wt'])
        self.assertIn('working tree not empty', kept['worktree:ignored-wt'])
        self.assertIn('hidden index flag', kept['worktree:hidden-wt'])
        self.assertIn('submodule present', kept['worktree:sub-wt'])
        self.assertIn('Git worktree locked', kept['worktree:locked-wt'])
        self.assertIn('rebase-merge', kept['worktree:rebase-wt'])
        self.assertIn('Unix socket in folder', kept['worktree:proc-wt'])

    def test_tabs_live_multipane_unverified_foreign_agent_and_late_left_alone(self):
        # Resting live tab
        d_live, _, _ = self._make_job('live-tab', 50, with_tab=True)
        self.terminals[-1]['connected'] = True
        self.cwds['term_live-tab'] = [{'pane': 'tab-live-tab:leaf-live-tab', 'cwd': str(d_live)}]
        # Multi-pane tab (2 panes sharing tabId) -> left alone with its folder
        d_multi, _, _ = self._make_job('multi-pane', 51, with_tab=True)
        self.terminals.append({
            'handle': 'term_multi-pane-2', 'executionHostId': 'local', 'connected': False, 'verdict': 'exited',
            'ptyId': None, 'incarnationId': None, 'writable': False,
            'tabId': 'tab-multi-pane', 'leafId': 'leaf-m2', 'worktreePath': str(d_multi), 'cwd': str(d_multi),
        })
        self.pres.append({'role': 'coordinator', 'worktree': str(d_multi), 'terminal': 'term_multi-pane-2'})
        # Unverified exited shell (not in presentation, no launch receipt)
        d_unver, _, _ = self._make_job('unver-tab', 52, with_tab=False)
        self.terminals.append({
            'handle': 'term_unver', 'executionHostId': 'local', 'connected': False, 'verdict': 'exited',
            'ptyId': None, 'incarnationId': None, 'writable': False,
            'tabId': 'tab-unver', 'leafId': 'leaf-u', 'worktreePath': str(d_unver), 'cwd': str(d_unver),
        })
        # Foreign shell cwd into folder
        d_foreign, _, _ = self._make_job('foreign-cwd', 53, with_tab=False)
        self.terminals.append({
            'handle': 'term_foreign', 'executionHostId': 'local', 'connected': True, 'verdict': None,
            'ptyId': 'pty-f', 'incarnationId': 'inc-f', 'writable': True,
            'tabId': 'tab-f', 'leafId': 'leaf-f', 'worktreePath': str(self.repo_root), 'cwd': str(d_foreign),
        })
        self.cwds['term_foreign'] = [{'pane': 'tab-f:leaf-f', 'cwd': str(d_foreign)}]
        # Live Orca agent
        d_agent, _, _ = self._make_job('live-agent', 54, with_tab=False)
        self.agents.append({'hostId': 'local', 'kind': 'terminal', 'state': 'working',
                            'orcaSessionId': 'sess-1', 'worktreePath': str(d_agent), 'agent': 'claude'})

        res = self.tc.run_cleanup(projects=['demo'], apply=True)
        rep = res['projects']['demo']
        self.assertEqual(rep['removed'], [])
        kept = {k['item']: k['reason'] for k in rep['kept']}
        self.assertIn('live or foreign', kept['worktree:live-tab'])
        self.assertIn('multi-pane Orca tab', kept['worktree:multi-pane'])
        self.assertIn('unverified', kept['worktree:unver-tab'])
        self.assertIn('live or foreign', kept['worktree:foreign-cwd'])
        self.assertIn('live Orca', kept['worktree:live-agent'])
        self.assertEqual(self.closed_tabs, [])

    def test_late_tab_and_change_after_preview_and_tab_closed_then_folder_kept(self):
        # Case 1: Late tab appears between preview and apply -> both tab and folder left alone
        d_late, _, _ = self._make_job('late-tab', 60, with_tab=False)
        def inject_late(_preview):
            self.terminals.append({
                'handle': 'term_late', 'executionHostId': 'local', 'connected': False, 'verdict': 'exited',
                'ptyId': None, 'incarnationId': None, 'writable': False,
                'tabId': 'tab-late', 'leafId': 'leaf-late', 'worktreePath': str(d_late), 'cwd': str(d_late),
            })
            self.pres.append({'role': 'coordinator', 'worktree': str(d_late), 'terminal': 'term_late'})
        r_late = self.tc.run_cleanup(projects=['demo'], apply=True, on_preview=inject_late)
        self.assertEqual(r_late['projects']['demo']['removed'], [])
        self.assertIn('appeared after preview', r_late['projects']['demo']['kept'][0]['reason'])
        self.assertTrue(d_late.exists())
        self.terminals.clear()
        self.pres.clear()

        # Case 2: Tab closed, then folder becomes dirty before removal -> reported, no repair, branch kept
        d_split, br_split, _ = self._make_job('split-edge', 61, with_tab=True)
        self.on_after_close = lambda _h: (d_split / 'new-untracked.txt').write_text('oops\n', encoding='utf-8')
        r_split = self.tc.run_cleanup(projects=['demo'], apply=True)
        rep = r_split['projects']['demo']
        self.assertEqual([(r['kind'], r['name']) for r in rep['removed']], [('tab', 'term_split-edge')])
        kept = {k['item']: k['reason'] for k in rep['kept']}
        self.assertIn('tab closed, folder kept:', kept['worktree:split-edge'])
        self.assertTrue(d_split.exists())
        self.assertNotEqual(self._git(self.repo_root, 'branch', '--list', br_split), '')

    def test_failed_reads_remove_nothing_and_five_folder_cap_stops_cleanly(self):
        d1, _, _ = self._make_job('ok-1', 70, with_tab=False)
        for flag in ('gh_fail', 'orca_fail', 'proc_fail'):
            setattr(self, flag, True)
            res = self.tc.run_cleanup(projects=['demo'], apply=True)
            setattr(self, flag, False)
            self.assertEqual(res['projects']['demo']['removed'], [], msg=flag)
            self.assertTrue(res['projects']['demo']['errors'], msg=flag)
            self.assertTrue(d1.exists(), msg=flag)

        # Truncated Orca paging fails closed
        self.terms_extra = {'hasMore': True}
        res_trunc = self.tc.run_cleanup(projects=['demo'], apply=True)
        self.terms_extra = {}
        self.assertEqual(res_trunc['projects']['demo']['removed'], [])
        self.assertTrue(res_trunc['projects']['demo']['errors'])

        # 6 eligible folders -> removes 5, stops, lists 1 in left_over
        extras = [self._make_job(f'ok-{i}', 70 + i, with_tab=False)[0] for i in range(2, 7)]
        res_cap = self.tc.run_cleanup(projects=['demo'], apply=True)
        rep = res_cap['projects']['demo']
        removed_folders = [r['name'] for r in rep['removed'] if r['kind'] == 'folder']
        self.assertEqual(len(removed_folders), 5)
        self.assertEqual(len(rep['left_over']), 1)
        remaining_path = self.wt_parent / rep['left_over'][0]
        self.assertTrue(remaining_path.exists())
        self.assertEqual(sum(1 for p in [d1, *extras] if p.exists()), 1)

    def test_owner_only_apply_hourly_0600_round_dry_run_lock_and_folder_procs_socket(self):
        import json
        import os
        import socket
        import stat
        import om_retention as ret

        d1, _, _ = self._make_job('hourly-job', 80, with_tab=False)
        # Apply as root is refused
        with patch('os.geteuid', return_value=0):
            with self.assertRaisesRegex(ValueError, 'never as root'):
                self.tc.run_cleanup(projects=['demo'], apply=True)
            # Hourly round runs preview-only even as root and writes private 0600 round file
            round_file = self.tmp / 'task-cleanup-round.json'
            with patch.object(cs, 'role_snapshot', return_value=self.roles), \
                    patch.object(cs, 'presentation_records', return_value={'records': list(self.pres)}), \
                    patch.object(cs, 'terminal_cwds', return_value={'terminals': dict(self.cwds)}), \
                    patch.object(cs, 'folder_procs', return_value={'held': False, 'reason': ''}), \
                    patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())):
                self.tc.hourly_round(round_path=round_file, now=1700000000.0, write_round=False)
                self.assertFalse(round_file.exists())
                rep = self.tc.hourly_round(round_path=round_file, now=1700000000.0, write_round=True)
            self.assertEqual(rep['mode'], 'preview')
            self.assertEqual(rep['projects']['demo']['removed'], [])
            self.assertTrue(d1.exists())
            self.assertEqual(stat.S_IMODE(round_file.lstat().st_mode), 0o600)
            saved = json.loads(round_file.read_text(encoding='utf-8'))
            self.assertEqual(saved['mode'], 'preview')
            self.assertEqual(len(saved['projects']['demo']['would_remove']), 2)

        # Manual apply without PROJECT refuses
        with patch.object(c, 'require_host', lambda *a, **k: None), \
                patch.object(c, 'require_owner', lambda *a, **k: None):
            with self.assertRaisesRegex(ValueError, 'requires a registered PROJECT'):
                self.tc.main(['apply'])

        # Lock contention raises CleanupBusy
        lock_file = self.tmp / 'clean.lock'
        with self.tc.cleanup_lock(lock_file):
            with self.assertRaises(self.tc.CleanupBusy):
                with self.tc.cleanup_lock(lock_file):
                    pass

        # Real Unix socket detected by cs.folder_procs, and /proc failure fails closed
        sock_dir = self.tmp / 'sock-wt'
        sock_dir.mkdir()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(sock_dir / 's.sock'))
            with patch.object(ret, '_proc_open_paths', return_value=(set(), True, '')):
                self.assertTrue(cs.folder_procs(str(sock_dir))['held'])
            with patch.object(ret, '_proc_open_paths', return_value=(set(), False, 'PermissionError')):
                with self.assertRaisesRegex(ValueError, 'PermissionError'):
                    cs.folder_procs(str(sock_dir))
        finally:
            sock.close()

    def test_module_size_hygiene_and_docs_match_small_scope(self):
        root = pathlib.Path(__file__).resolve().parent.parent
        src = (root / 'kit/lib/om_task_cleanup.py').read_text(encoding='utf-8')
        self.assertLessEqual(len(src.splitlines()), 450)
        for forbidden in (f'/home/{c.OWNER}', *c.WORKSTATIONS):
            self.assertNotIn(forbidden, src)
        for rel in ('docs/agents/ROLES.md', 'docs/run/MAINTAIN.md', 'docs/secure/SECURITY.md', 'docs/reference/COMMANDS.md'):
            self.assertIn('tasks clean', (root / rel).read_text(encoding='utf-8'), msg=rel)
        self.assertIn('task-cleanup-round.json', (root / 'docs/run/MAINTAIN.md').read_text(encoding='utf-8'))
        self.assertIn('folder-procs', (root / 'docs/secure/SECURITY.md').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
