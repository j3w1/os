"""Regression tests for 5.0.1: role reservations, dotted project names, Orca worktree metadata; no advisor (#1289)."""
from __future__ import annotations

import support  # noqa: F401
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import om_cleanup_state as cs  # noqa: E402
import om_core as c  # noqa: E402
import om_orca_names as names  # noqa: E402
import om_roles_thin as rt  # noqa: E402
import om_settings as settings_mod  # noqa: E402
import om_task_cleanup as tc  # noqa: E402
import om_worktree as wt  # noqa: E402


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


_TC_GIT_ENV = {
    **os.environ,
    'GIT_AUTHOR_NAME': 'Test User',
    'GIT_AUTHOR_EMAIL': 'test@example.com',
    'GIT_COMMITTER_NAME': 'Test User',
    'GIT_COMMITTER_EMAIL': 'test@example.com',
}


def _tc_git(cwd: pathlib.Path, *args: str) -> str:
    proc = subprocess.run(
        ['git', '-C', str(cwd), *args],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, check=True, env=_TC_GIT_ENV,
    )
    return proc.stdout.strip()


def _tc_pod_ok(rows: list[dict] | None = None) -> tuple[int, str]:
    return 0, json.dumps({'schema': 'pod-objectives/v1', 'objectives': rows or []})


def _tc_orca_terms(rows: list[dict] | None = None, *, truncated: bool = False, total: int | None = None,
                   host_scope: dict | None = None) -> dict:
    items = list(rows or [])
    return {
        'terminals': items,
        'truncated': truncated,
        'nextCursor': None,
        'totalCount': len(items) if total is None else total,
        'hostScope': {'hostIds': ['local'], 'omittedHostIds': []} if host_scope is None else host_scope,
    }


def _tc_orca_agents(rows: list[dict] | None = None, *, truncated: bool = False) -> dict:
    items = list(rows or [])
    return {
        'agents': items,
        'truncated': truncated,
        'nextCursor': None,
        'totalCount': len(items),
        'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
    }


def _tc_ended_tab(handle: str, worktree: pathlib.Path, *, tab_id: str = 'tab-1', leaf_id: str = 'leaf-1') -> dict:
    return {
        'handle': handle, 'connected': False, 'orphaned': False, 'ptyId': None, 'incarnationId': None,
        'writable': False, 'verdict': 'exited', 'worktreePath': str(worktree), 'cwd': str(worktree),
        'tabId': tab_id, 'leafId': leaf_id, 'executionHostId': 'local',
    }


class FinishedJobCleanupTests(unittest.TestCase):
    """Real temporary Git canonical clone + bare origin repo under an isolated HOME (#438)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name) / 'home'
        self.bare = pathlib.Path(self.tmp.name) / 'origin.git'
        self.root = self.home / 'dev' / 'demo'
        self.wt_parent = self.home / 'worktrees' / 'demo'
        self.home.mkdir(parents=True)
        self.wt_parent.mkdir(parents=True)
        self.bare.mkdir(parents=True)

        _tc_git(self.bare, 'init', '--bare', '-b', 'main')
        self.root.mkdir(parents=True)
        _tc_git(self.root, 'init', '-b', 'main')
        _tc_git(self.root, 'remote', 'add', 'origin', 'https://github.com/alex/demo.git')
        _tc_git(self.root, 'config', f'url.{self.bare}.insteadOf', 'https://github.com/alex/demo.git')
        (self.root / 'README.md').write_text('hello\n', encoding='utf-8')
        (self.root / '.gitignore').write_text(
            '__pycache__/\n*.pyc\n.astro/\n.cache/\ndist/\n.claude/\n.orca/\n', encoding='utf-8'
        )
        _tc_git(self.root, 'add', 'README.md', '.gitignore')
        _tc_git(self.root, 'commit', '-m', 'init')
        _tc_git(self.root, 'push', '-u', 'origin', 'main')
        _tc_git(self.root, 'remote', 'set-head', 'origin', 'main')

        self.cfg = {'repos': ['demo'], 'writable_profiles': []}
        for p in (
            patch.object(c, 'HOME', self.home),
            patch.object(wt, 'HOME', self.home),
            patch.object(c, 'config', return_value=self.cfg),
            patch.object(wt, 'config', return_value=self.cfg),
            patch.object(wt, '_release_job_holders', return_value=[]),
        ):
            p.start()
            self.addCleanup(p.stop)
        import om_coordinator_launch as launch
        self.analysts = launch.analysts_root()
        self.analysts.mkdir(parents=True, exist_ok=True)

        self.events: list[tuple[str, str]] = []
        self.open_prs: list[dict] = []
        self.pr_details: dict[int, dict] = {}
        self.open_issues: list[dict] = []
        self.issue_comments: dict[int, list[dict]] = {}
        self.pod_reply: tuple[int, str] = _tc_pod_ok()
        self.terminals_list: list[dict] = []
        self.agents_list: list[dict] = []
        self.cwd_map: dict[str, list[dict]] = {}
        self.folder_pids: dict[str, list[int]] = {}
        self.roles_snap: dict[str, dict] = {'roles': {}, 'branches': {}, 'lineage_roots': []}

    def add_task(self, task: str, branch: str, filename: str, content: str, *, push: bool = True) -> tuple[pathlib.Path, str]:
        dest = self.wt_parent / task
        _tc_git(self.root, 'worktree', 'add', '-b', branch, str(dest), 'main')
        (dest / filename).write_text(content, encoding='utf-8')
        _tc_git(dest, 'add', filename)
        _tc_git(dest, 'commit', '-m', f'add {filename}')
        sha = _tc_git(dest, 'rev-parse', 'HEAD')
        if push:
            _tc_git(dest, 'push', '-u', 'origin', branch)
        return dest, sha

    def make_runner(self, *, gh_api=None, read_pod=None, read_orca_terminals=None, read_orca_agents=None,
                    run_owner=None, read_folder_procs=None, clock=None) -> tc.Runner:
        def default_gh(endpoint: str, *, paginate: bool = False):
            if endpoint.startswith('repos/alex/demo/pulls?state=open'):
                return list(self.open_prs)
            if endpoint.startswith('repos/alex/demo/pulls/'):
                return self.pr_details[int(endpoint.rsplit('/', 1)[1])]
            if endpoint.startswith('repos/alex/demo/issues?state=open'):
                return list(self.open_issues)
            if '/issues/' in endpoint and '/comments' in endpoint:
                return list(self.issue_comments.get(int(endpoint.split('/issues/')[1].split('/')[0]), ()))
            raise tc.ReadError(f'Unexpected GitHub endpoint: {endpoint}')

        def close_tab(handle: str):
            self.events.append(('tab', handle))
            self.terminals_list = [r for r in self.terminals_list if r.get('handle') != handle]

        def remove_wt(root: pathlib.Path, dest: pathlib.Path):
            self.events.append(('folder', dest.name))
            tc._remove_worktree_locked(root, dest)

        def wrapped_owner(argv: list[str], *, timeout: int = 30, env=None):
            if run_owner is not None:
                return run_owner(argv, timeout=timeout, env=env)
            if 'update-ref' in argv and '-d' in argv:
                self.events.append(('local-branch', argv[-2]))
            elif 'push' in argv and any(a.startswith(':refs/heads/') for a in argv):
                ref = next(a for a in argv if a.startswith(':refs/heads/'))
                self.events.append(('github-branch', ref[1:]))
            return tc._run_owner(argv, timeout=timeout, env=env)

        return tc.Runner(
            run_owner=wrapped_owner,
            read_roles=lambda repo: self.roles_snap,
            read_terminal_cwds=lambda: dict(self.cwd_map),
            read_folder_procs=(lambda d: list(self.folder_pids.get(str(d), ()))) if read_folder_procs is None else read_folder_procs,
            read_pod=(lambda env: self.pod_reply) if read_pod is None else read_pod,
            read_orca_terminals=(lambda: _tc_orca_terms(self.terminals_list)) if read_orca_terminals is None else read_orca_terminals,
            read_orca_agents=(lambda: _tc_orca_agents(self.agents_list)) if read_orca_agents is None else read_orca_agents,
            close_orca_tab=close_tab,
            remove_worktree=remove_wt,
            gh_api=default_gh if gh_api is None else gh_api,
            assert_not_role=lambda repo, dest: None,
            clock=clock or (lambda: 100.0),
        )

    def _remote_branches(self) -> list[str]:
        return [l for l in _tc_git(self.bare, 'for-each-ref', '--format=%(refname:short)', 'refs/heads').splitlines() if l]

    def _local_branches(self) -> list[str]:
        return [l for l in _tc_git(self.root, 'for-each-ref', '--format=%(refname:short)', 'refs/heads').splitlines() if l]

    def test_direct_merge_removes_tab_folder_local_and_remote_in_order(self):
        dest, sha = self.add_task('task-direct', 'om/task-direct', 'a.txt', 'one\n')
        _tc_git(self.root, 'merge', '--ff-only', 'om/task-direct')
        _tc_git(self.root, 'push', 'origin', 'main')
        self.terminals_list.append(_tc_ended_tab('term_direct', dest))

        report = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner())
        pdata = report['projects']['demo']
        self.assertEqual(pdata['errors'], [])
        self.assertFalse(dest.exists())
        self.assertNotIn('om/task-direct', self._local_branches())
        self.assertNotIn('om/task-direct', self._remote_branches())
        self.assertEqual(self.events, [
            ('tab', 'term_direct'),
            ('folder', 'task-direct'),
            ('local-branch', 'refs/heads/om/task-direct'),
            ('github-branch', 'refs/heads/om/task-direct'),
        ])
        self.assertEqual(len(pdata['logs']), 4)
        for line in pdata['logs']:
            self.assertIn(sha, line)

    def test_squashed_tree_removes_all_four_steps(self):
        dest, sha = self.add_task('task-squash', 'om/task-squash', 'sq.txt', 'squashed\n')
        (self.root / 'sq.txt').write_text('squashed\n', encoding='utf-8')
        _tc_git(self.root, 'add', 'sq.txt')
        _tc_git(self.root, 'commit', '-m', 'squash sq')
        _tc_git(self.root, 'push', 'origin', 'main')
        self.terminals_list.append(_tc_ended_tab('term_sq', dest))

        report = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner())
        pdata = report['projects']['demo']
        self.assertEqual(pdata['errors'], [])
        self.assertFalse(dest.exists())
        self.assertNotIn('om/task-squash', self._local_branches())
        self.assertNotIn('om/task-squash', self._remote_branches())
        self.assertEqual([e[0] for e in self.events], ['tab', 'folder', 'local-branch', 'github-branch'])
        self.assertTrue(all(sha in line and 'squashed-tree' in line for line in pdata['logs']))

    def test_squashed_merged_pr_ref_removes_even_after_main_diverges(self):
        dest, sha = self.add_task('task-sqpr', 'om/task-sqpr', 'shared.txt', 'v1\n')
        (self.root / 'shared.txt').write_text('v2-after-squash\n', encoding='utf-8')
        _tc_git(self.root, 'add', 'shared.txt')
        _tc_git(self.root, 'commit', '-m', 'later change on main')
        _tc_git(self.root, 'push', 'origin', 'main')
        _tc_git(self.bare, 'update-ref', 'refs/pull/17/head', sha)
        self.pr_details[17] = {
            'number': 17, 'state': 'closed', 'merged_at': '2027-01-01T12:00:00Z', 'head': {'sha': sha},
        }
        self.terminals_list.append(_tc_ended_tab('term_sqpr', dest))

        report = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner())
        pdata = report['projects']['demo']
        self.assertEqual(pdata['errors'], [])
        self.assertFalse(dest.exists())
        self.assertNotIn('om/task-sqpr', self._local_branches())
        self.assertNotIn('om/task-sqpr', self._remote_branches())
        self.assertTrue(all('merged-pr#17' in line for line in pdata['logs']))

    def test_closed_without_merge_removes_when_unblocked_and_keeps_when_waited_on(self):
        dest, sha = self.add_task('task-closed', 'om/task-closed', 'c.txt', 'closed\n')
        _tc_git(self.bare, 'update-ref', 'refs/pull/22/head', sha)
        self.pr_details[22] = {'number': 22, 'state': 'closed', 'merged_at': None, 'head': {'sha': sha}}
        self.terminals_list.append(_tc_ended_tab('term_closed', dest))

        self.open_issues = [{'number': 90, 'body': 'Waits on: om/task-closed', 'labels': []}]
        r_wait = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner())
        self.assertTrue(dest.exists())
        self.assertIn('open issue #90', r_wait['projects']['demo']['kept'][0]['reason'])

        self.open_issues = []
        r_go = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner())
        self.assertEqual(r_go['projects']['demo']['errors'], [])
        self.assertFalse(dest.exists())
        self.assertNotIn('om/task-closed', self._local_branches())
        self.assertNotIn('om/task-closed', self._remote_branches())
        self.assertEqual([e[0] for e in self.events], ['tab', 'folder', 'local-branch', 'github-branch'])
        self.assertTrue(all('closed-pr#22' in line for line in r_go['projects']['demo']['logs']))

    def test_branch_used_as_base_of_open_pr_stays(self):
        dest, _ = self.add_task('task-base', 'om/task-base', 'b.txt', 'base\n')
        _tc_git(self.root, 'merge', '--ff-only', 'om/task-base')
        _tc_git(self.root, 'push', 'origin', 'main')
        self.open_prs = [{
            'number': 88, 'state': 'open',
            'head': {'ref': 'om/stacked-child'},
            'base': {'ref': 'om/task-base'},
        }]

        report = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner())
        self.assertTrue(dest.exists())
        self.assertIn('om/task-base', self._local_branches())
        self.assertIn('om/task-base', self._remote_branches())
        self.assertIn('open PR #88 uses branch as base', report['projects']['demo']['kept'][0]['reason'])

    def test_real_world_holds_two_folders_resting_tab_and_open_job_after_merged_pr(self):
        # 1. One open job holding TWO folders: primary in pod status, secondary only via Git lock "Pod job open".
        d_main, _ = self.add_task('issue-357', 'om/issue-357', 'p1.txt', 'p1\n')
        d_second, _ = self.add_task('issue-357-c5', 'om/issue-357-c5', 'p2.txt', 'p2\n')
        _tc_git(self.root, 'merge', 'om/issue-357')
        _tc_git(self.root, 'merge', 'om/issue-357-c5')
        _tc_git(self.root, 'push', 'origin', 'main')
        _tc_git(self.root, 'worktree', 'lock', '--reason', 'Pod job open', str(d_second))

        # 2. Merged PR whose coordinator still rests in a connected live tab.
        d_rest, _ = self.add_task('resting-coord', 'om/resting-coord', 'rc.txt', 'rc\n')
        _tc_git(self.root, 'merge', 'om/resting-coord')
        _tc_git(self.root, 'push', 'origin', 'main')
        self.terminals_list.append({
            'handle': 'term_resting', 'connected': True, 'orphaned': False, 'ptyId': 'pty-1',
            'incarnationId': 'inc-1', 'writable': True, 'verdict': None,
            'worktreePath': str(d_rest), 'cwd': str(d_rest), 'tabId': 'tab-r', 'leafId': 'leaf-r',
            'executionHostId': 'local', 'agentIdentity': 'antigravity',
        })

        # 3. Open Pod objective whose part-1 PR is already merged on main (issue stays open for part 2).
        self.pod_reply = _tc_pod_ok([{
            'objective': 'issue-357', 'repository': 'alex/demo', 'worktree': str(d_main),
            'branch': 'om/issue-357', 'run': 'run_357', 'pr': 427, 'target': 'main',
            'opened': '2027-01-01T00:00:00Z', 'unaccepted': [],
        }])

        report = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner())
        kept = {row['item']: row['reason'] for row in report['projects']['demo']['kept']}
        self.assertTrue(d_main.exists())
        self.assertTrue(d_second.exists())
        self.assertTrue(d_rest.exists())
        self.assertIn('open Pod objective issue-357', kept['worktree:issue-357'])
        self.assertIn('Pod job open', kept['worktree:issue-357-c5'])
        self.assertIn('live Orca terminal term_resting', kept['worktree:resting-coord'])

    def test_race_folder_turns_dirty_between_look_and_removal_stays(self):
        dest, _ = self.add_task('race-dirty', 'om/race-dirty', 'r1.txt', 'ok\n')
        _tc_git(self.root, 'merge', '--ff-only', 'om/race-dirty')
        _tc_git(self.root, 'push', 'origin', 'main')
        calls = {'n': 0}

        def racy_owner(argv, *, timeout=30, env=None):
            res = tc._run_owner(argv, timeout=timeout, env=env)
            if 'status' in argv and str(dest) in argv:
                calls['n'] += 1
                if calls['n'] == 1:
                    (dest / 'unsaved.txt').write_text('oops\n', encoding='utf-8')
            return res

        report = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner(run_owner=racy_owner))
        self.assertTrue(dest.exists())
        self.assertIn('dirty: unsaved.txt', report['projects']['demo']['kept'][0]['reason'])

    def test_race_folder_gets_lock_between_look_and_removal_stays(self):
        dest, _ = self.add_task('race-lock', 'om/race-lock', 'r2.txt', 'ok\n')
        _tc_git(self.root, 'merge', '--ff-only', 'om/race-lock')
        _tc_git(self.root, 'push', 'origin', 'main')
        calls = {'n': 0}

        def racy_owner(argv, *, timeout=30, env=None):
            res = tc._run_owner(argv, timeout=timeout, env=env)
            if 'status' in argv and str(dest) in argv:
                calls['n'] += 1
                if calls['n'] == 1:
                    _tc_git(self.root, 'worktree', 'lock', '--reason', 'Pod job open', str(dest))
            return res

        report = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner(run_owner=racy_owner))
        self.assertTrue(dest.exists())
        self.assertIn('Pod job open', report['projects']['demo']['kept'][0]['reason'])

    def test_race_folder_gets_new_commit_between_look_and_removal_stays(self):
        dest, _ = self.add_task('race-commit', 'om/race-commit', 'r3.txt', 'ok\n')
        _tc_git(self.root, 'merge', '--ff-only', 'om/race-commit')
        _tc_git(self.root, 'push', 'origin', 'main')
        calls = {'n': 0}

        def racy_owner(argv, *, timeout=30, env=None):
            res = tc._run_owner(argv, timeout=timeout, env=env)
            if 'status' in argv and str(dest) in argv:
                calls['n'] += 1
                if calls['n'] == 1:
                    (dest / 'new.txt').write_text('fresh\n', encoding='utf-8')
                    _tc_git(dest, 'add', 'new.txt')
                    _tc_git(dest, 'commit', '-m', 'new commit after look')
            return res

        report = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner(run_owner=racy_owner))
        self.assertTrue(dest.exists())
        self.assertIn('new commit appeared', report['projects']['demo']['kept'][0]['reason'])

    def test_race_folder_gets_live_agent_between_look_and_removal_stays(self):
        dest, _ = self.add_task('race-agent', 'om/race-agent', 'r4.txt', 'ok\n')
        _tc_git(self.root, 'merge', '--ff-only', 'om/race-agent')
        _tc_git(self.root, 'push', 'origin', 'main')
        calls = {'n': 0}

        def racy_agents():
            calls['n'] += 1
            if calls['n'] == 1:
                return _tc_orca_agents([])
            return _tc_orca_agents([{
                'hostId': 'local', 'kind': 'terminal', 'state': 'working',
                'orcaSessionId': 'sess-live', 'worktreePath': str(dest), 'agent': 'claude',
            }])

        report = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner(read_orca_agents=racy_agents))
        self.assertTrue(dest.exists())
        self.assertIn('live Orca terminal agent', report['projects']['demo']['kept'][0]['reason'])

    def test_race_folder_gets_live_process_between_look_and_removal_stays(self):
        dest, _ = self.add_task('race-proc', 'om/race-proc', 'r5.txt', 'ok\n')
        _tc_git(self.root, 'merge', '--ff-only', 'om/race-proc')
        _tc_git(self.root, 'push', 'origin', 'main')
        calls = {'n': 0}

        def racy_procs(d: pathlib.Path):
            calls['n'] += 1
            return [] if calls['n'] == 1 else [4242]

        report = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner(read_folder_procs=racy_procs))
        self.assertTrue(dest.exists())
        self.assertIn('live process in folder (pid 4242)', report['projects']['demo']['kept'][0]['reason'])

    def test_role_folders_and_analysts_folder_are_never_touched(self):
        lead_dir, _ = self.add_task('lead', 'os/demo-lead', 'l.txt', 'lead\n')
        dir_dir, _ = self.add_task('director', 'os/director', 'd.txt', 'dir\n')
        ana_dir, _ = self.add_task('analysts', 'om/analysts', 'an.txt', 'ana\n')
        for br in ('os/demo-lead', 'os/director', 'om/analysts'):
            _tc_git(self.root, 'merge', br)
        _tc_git(self.root, 'push', 'origin', 'main')
        self.roles_snap = {
            'roles': {str(lead_dir): 'reserved lead worktree', str(dir_dir): 'reserved director worktree'},
            'branches': {'os/demo-lead': 'reserved lead worktree', 'os/director': 'reserved director worktree'},
            'lineage_roots': [str(dir_dir)],
        }
        self.terminals_list.extend([
            _tc_ended_tab('term_lead', lead_dir),
            _tc_ended_tab('term_dir', dir_dir),
            _tc_ended_tab('term_ana', self.analysts),
        ])

        report = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner())
        self.assertEqual(report['projects']['demo']['removed'], [])
        self.assertEqual(self.events, [])
        self.assertTrue(lead_dir.exists())
        self.assertTrue(dir_dir.exists())
        self.assertTrue(ana_dir.exists())
        self.assertTrue(self.analysts.exists())
        self.assertIn('os/demo-lead', self._local_branches())
        self.assertIn('os/director', self._local_branches())

    def test_failed_or_incomplete_readings_remove_nothing(self):
        dest, _ = self.add_task('task-fail', 'om/task-fail', 'f.txt', 'ok\n')
        _tc_git(self.root, 'merge', '--ff-only', 'om/task-fail')
        _tc_git(self.root, 'push', 'origin', 'main')

        def bad_git(argv, *, timeout=30, env=None):
            if 'ls-remote' in argv:
                return 128, '', 'network down'
            return tc._run_owner(argv, timeout=timeout, env=env)
        r_git = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner(run_owner=bad_git))
        self.assertTrue(r_git['projects']['demo']['errors'])
        self.assertTrue(dest.exists())

        r_gh = tc.run_cleanup(projects=['demo'], apply=True,
                              runner=self.make_runner(gh_api=lambda ep, *, paginate=False: (_ for _ in ()).throw(tc.ReadError('gh down'))))
        self.assertTrue(r_gh['projects']['demo']['errors'])
        self.assertTrue(dest.exists())

        r_pod1 = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner(read_pod=lambda env: (1, '')))
        self.assertTrue(r_pod1['projects']['demo']['errors'])
        self.assertTrue(dest.exists())
        bad_pod_row = json.dumps({
            'schema': 'pod-objectives/v1',
            'objectives': [{'objective': 'broken', 'repository': 'alex--demo', 'problem': 'log_damaged'}],
        })
        r_pod2 = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner(read_pod=lambda env: (0, bad_pod_row)))
        self.assertTrue(r_pod2['projects']['demo']['errors'])
        self.assertTrue(dest.exists())

        r_orca1 = tc.run_cleanup(projects=['demo'], apply=True,
                                 runner=self.make_runner(read_orca_terminals=lambda: _tc_orca_terms([], truncated=True)))
        self.assertTrue(r_orca1['projects']['demo']['errors'])
        self.assertTrue(dest.exists())
        r_orca2 = tc.run_cleanup(projects=['demo'], apply=True,
                                 runner=self.make_runner(read_orca_agents=lambda: _tc_orca_agents([], truncated=True)))
        self.assertTrue(r_orca2['projects']['demo']['errors'])
        self.assertTrue(dest.exists())

    def test_ignored_non_cache_files_and_orca_drops_rules(self):
        keep_cases = [
            ('ig-orca-drop', '.orca/drops/photo.png', '.orca/drops/photo.png', True),
            ('ig-claude', '.claude/settings.local.json', '.claude/settings.local.json', False),
            ('ig-cache', '.cache/saved.bin', '.cache', False),
            ('ig-dist', 'dist/bundle.js', 'dist', False),
        ]
        for slug, rel, expected_name, add_drops_gitignore in keep_cases:
            dest, _ = self.add_task(slug, f'om/{slug}', f'{slug}.txt', 'ok\n')
            _tc_git(self.root, 'merge', f'om/{slug}')
            _tc_git(self.root, 'push', 'origin', 'main')
            if add_drops_gitignore:
                p = dest / '.orca/drops/.gitignore'
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text('*\n', encoding='utf-8')
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('keep me\n', encoding='utf-8')

            report = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner())
            kept = {row['item']: row['reason'] for row in report['projects']['demo']['kept']}
            self.assertTrue(dest.exists(), slug)
            self.assertIn(expected_name, kept[f'worktree:{slug}'])

        dest_ok, _ = self.add_task('ig-ok', 'om/ig-ok', 'ok.txt', 'ok\n')
        _tc_git(self.root, 'merge', 'om/ig-ok')
        _tc_git(self.root, 'push', 'origin', 'main')
        for rel in ('.orca/drops/.gitignore', '.claude/scheduled_tasks.lock', '.astro/types.d.ts', '__pycache__/a.pyc'):
            p = dest_ok / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('cache\n', encoding='utf-8')
        tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner())
        self.assertFalse(dest_ok.exists())
        self.assertNotIn('om/ig-ok', self._local_branches())

    def test_partial_failure_at_branch_finishes_on_next_round_and_other_checkout_keeps_branch(self):
        dest, _ = self.add_task('task-retry', 'om/task-retry', 'rt.txt', 'ok\n')
        _tc_git(self.root, 'merge', '--ff-only', 'om/task-retry')
        _tc_git(self.root, 'push', 'origin', 'main')

        def fail_branch(argv, *, timeout=30, env=None):
            if 'update-ref' in argv and '-d' in argv:
                return 1, '', 'simulated branch lock failure'
            return tc._run_owner(argv, timeout=timeout, env=env)

        r1 = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner(run_owner=fail_branch))
        self.assertFalse(dest.exists())
        self.assertIn('om/task-retry', self._local_branches())
        self.assertTrue(r1['projects']['demo']['errors'])

        r2 = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner())
        self.assertEqual(r2['projects']['demo']['errors'], [])
        self.assertNotIn('om/task-retry', self._local_branches())
        self.assertNotIn('om/task-retry', self._remote_branches())

        _tc_git(self.root, 'checkout', '-b', 'om/in-other-folder')
        self.addCleanup(lambda: _tc_git(self.root, 'checkout', 'main'))
        _tc_git(self.root, 'push', '-u', 'origin', 'om/in-other-folder')
        r3 = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner())
        self.assertEqual(r3['projects']['demo']['errors'], [])
        self.assertIn('om/in-other-folder', self._local_branches())

    def test_watch_names_kept_items_once_to_repo_lead_and_again_only_on_reason_change(self):
        round_file = pathlib.Path(self.tmp.name) / 'task-cleanup-round.json'
        watch = {'rows': {}, 'seen': {}}
        sent: list[dict] = []

        def save(section, key, value=None, mark=None):
            if value is None:
                prev = watch[section].pop(key, None)
                if prev and mark == key and key.startswith('task-cleanup:'):
                    for m in prev.get('task_cleanup_marks', ()):
                        watch['seen'][m] = 1000.0
            else:
                watch[section][key] = value

        def letter(run, subject, body, ref=None):
            return {'to': 'run:' + run, 'subject': subject, 'body': body, 'ref': ref or 'r'}

        def drain():
            for k in list(watch['rows']):
                sent.append(watch['rows'][k])
                save('rows', k, mark=k)

        leads = {'demo': 'run_demo_lead', 'other': 'run_other_lead'}

        round_file.write_text(json.dumps({
            'at': 1000.0, 'mode': 'preview',
            'projects': {'demo': {'kept': [{'item': 'worktree:wip', 'reason': 'dirty: foo.py'}], 'errors': []}},
        }), encoding='utf-8')
        tc.watch_notify(watch, save, letter, set(), 1010.0, leads.get, round_path=round_file)
        drain()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['to'], 'run:run_demo_lead')
        self.assertIn('worktree:wip: dirty: foo.py', sent[0]['body'])

        round_file.write_text(json.dumps({
            'at': 4600.0, 'mode': 'preview',
            'projects': {'demo': {'kept': [{'item': 'worktree:wip', 'reason': 'dirty: foo.py'}], 'errors': []}},
        }), encoding='utf-8')
        tc.watch_notify(watch, save, letter, set(), 4610.0, leads.get, round_path=round_file)
        drain()
        self.assertEqual(len(sent), 1)

        round_file.write_text(json.dumps({
            'at': 8200.0, 'mode': 'preview',
            'projects': {'demo': {'kept': [{'item': 'worktree:wip', 'reason': 'unmerged commit 1234567890ab'}], 'errors': []}},
        }), encoding='utf-8')
        tc.watch_notify(watch, save, letter, set(), 8210.0, leads.get, round_path=round_file)
        drain()
        self.assertEqual(len(sent), 2)
        self.assertIn('unmerged commit 1234567890ab', sent[1]['body'])

    def test_preview_is_default_and_setting_switches_hourly_removal_on(self):
        dest, _ = self.add_task('task-setting', 'om/task-setting', 's.txt', 'ok\n')
        _tc_git(self.root, 'merge', '--ff-only', 'om/task-setting')
        _tc_git(self.root, 'push', 'origin', 'main')

        ex_path = pathlib.Path(self.tmp.name) / 'settings.toml'
        ex_text = settings_mod.render_example()
        ex_path.write_text(ex_text, encoding='utf-8')
        self.assertFalse(tc.cleanup_enabled(ex_path))

        old_path = pathlib.Path(self.tmp.name) / 'settings-old.toml'
        old_path.write_text(ex_text.split('\n[cleanup]\n', 1)[0] + '\n', encoding='utf-8')
        self.assertFalse(tc.cleanup_enabled(old_path))

        round_file = pathlib.Path(self.tmp.name) / 'round.json'
        lock_file = pathlib.Path(self.tmp.name) / 'cleanup.lock'

        r_prev = tc.hourly_round(runner=self.make_runner(), settings_path=ex_path,
                                 round_path=round_file, lock_path=lock_file, now=2000.0)
        self.assertEqual(r_prev['mode'], 'preview')
        self.assertTrue(dest.exists())
        self.assertTrue(r_prev['projects']['demo']['would_remove'])

        ex_path.write_text(ex_text.replace(
            '[cleanup]\n# Remove surely finished task tabs, folders and branches in the hourly run. Preview only when false. [bool: true or false]\nenabled = false',
            '[cleanup]\n# Remove surely finished task tabs, folders and branches in the hourly run. Preview only when false. [bool: true or false]\nenabled = true',
        ), encoding='utf-8')
        self.assertTrue(tc.cleanup_enabled(ex_path))
        r_apply = tc.hourly_round(runner=self.make_runner(), settings_path=ex_path,
                                  round_path=round_file, lock_path=lock_file, now=5600.0)
        self.assertEqual(r_apply['mode'], 'apply')
        self.assertFalse(dest.exists())

    def test_lock_limits_and_manual_apply_requires_project(self):
        d1, _ = self.add_task('cap-1', 'om/cap-1', 'c1.txt', '1\n')
        d2, _ = self.add_task('cap-2', 'om/cap-2', 'c2.txt', '2\n')
        _tc_git(self.root, 'merge', 'om/cap-1')
        _tc_git(self.root, 'merge', 'om/cap-2')
        _tc_git(self.root, 'push', 'origin', 'main')

        lock_file = pathlib.Path(self.tmp.name) / 'shared.lock'
        with tc.cleanup_lock(lock_file):
            with self.assertRaises(tc.CleanupBusy):
                tc.run_cleanup(projects=['demo'], apply=False, runner=self.make_runner(), lock_path=lock_file)

        r_cap = tc.run_cleanup(projects=['demo'], apply=True, runner=self.make_runner(), max_folders=1, lock_path=lock_file)
        self.assertEqual(len([x for x in r_cap['projects']['demo']['removed'] if x['kind'] == 'folder']), 1)
        self.assertEqual(int(d1.exists()) + int(d2.exists()), 1)

        with patch.object(c, 'require_host'), patch.object(c, 'require_owner'):
            with self.assertRaisesRegex(ValueError, 'requires a registered PROJECT'):
                tc.main(['apply'])

    def test_folder_procs_detects_live_and_skips_zombie(self):
        fake_proc = pathlib.Path(self.tmp.name) / 'proc'
        target = self.wt_parent / 'live-wt'
        target.mkdir(parents=True)

        live_pid = os.getpid() + 10000
        zomb_pid = live_pid + 1
        p1 = fake_proc / str(live_pid)
        (p1 / 'fd').mkdir(parents=True)
        (p1 / 'stat').write_text(f'{live_pid} (bash) S 1 1 1 0 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n', encoding='utf-8')
        os.symlink(str(target), p1 / 'cwd')
        os.symlink('/', p1 / 'root')
        os.symlink('/usr/bin/bash', p1 / 'exe')

        p2 = fake_proc / str(zomb_pid)
        (p2 / 'fd').mkdir(parents=True)
        (p2 / 'stat').write_text(f'{zomb_pid} (bash) Z 1 1 1 0 0 0 0 0 0 0 0 0 0 0 20 0 1 0 101\n', encoding='utf-8')
        os.symlink(str(target), p2 / 'cwd')

        res = cs.folder_procs(str(target), proc=fake_proc)
        self.assertEqual(res['pids'], [live_pid])

    def test_no_hardcoded_machine_or_person_path_in_cleanup_module(self):
        src = pathlib.Path(tc.__file__).read_text(encoding='utf-8')
        real_home = os.path.expanduser('~')
        for forbidden in (real_home, c.OWNER, c.DEV_HOST, *c.WORKSTATIONS):
            if forbidden and len(forbidden) > 2:
                self.assertNotIn(forbidden, src)


if __name__ == '__main__':
    unittest.main()
