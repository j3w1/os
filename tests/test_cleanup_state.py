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
    """#438 Part 1: read-only finished-job cleanup list and hourly preview round."""

    def setUp(self):
        import contextlib
        import json
        import os
        import subprocess
        import tempfile
        import om_orca_status_prune as prune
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

        self.repo_meta: dict = {'default_branch': 'main'}
        self.gh_refs: dict[str, str] = {}
        self.gh_compares: dict[tuple[str, str], str] = {}
        self.open_prs: list[dict] = []
        self.open_prs_raw: list | None = None
        self.prs: dict[int, dict] = {}
        self.pod_open: list[dict] = []
        self.pod_rc = 0
        self.terminals: list[dict] = []
        self.terms_extra: dict = {}
        self.topo_revs: dict[str, int] = {}
        self.saved_tabs: dict[str, tuple[str, list[str]]] = {}
        self.saved_revs: dict[str, int] = {'demo': 1}
        self.agents: list[dict] = []
        self.cwds: dict[str, list[dict]] = {}
        self.roles: dict = {'roles': {}, 'branches': {}}
        self.pres: list[dict] = []
        self.folder_procs_map: dict[str, dict] = {}
        self.git_cmds: list[list[str]] = []
        self.gh_fail = False
        self.gh_ref_errors: dict[str, tuple[int, str, str]] = {}
        self.gh_ref_override: dict[str, dict] = {}
        self.gh_compare_errors: dict[tuple[str, str], tuple[int, str, str]] = {}
        self.orca_fail = False
        self.proc_fail = False

        real_sub = subprocess.run

        def fake_run(argv, *, env=None):
            cmd = list(argv)
            if cmd[0] == 'git':
                self.git_cmds.append(cmd)
                p = real_sub(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, timeout=30.0, env=env)
                return p.returncode, p.stdout, p.stderr
            if cmd[0] == 'gh':
                if self.gh_fail:
                    return 1, '', 'gh error'
                ep = cmd[-1]
                if 'pulls?state=open' in ep:
                    payload = [self.open_prs] if self.open_prs_raw is None else self.open_prs_raw
                    return 0, json.dumps(payload), ''
                if ep == 'repos/example-owner/demo':
                    return 0, json.dumps(self.repo_meta), ''
                if '/git/ref/heads/' in ep:
                    ref_name = ep.split('/git/ref/heads/', 1)[1]
                    if ref_name in self.gh_ref_errors:
                        return self.gh_ref_errors[ref_name]
                    if ref_name in self.gh_ref_override:
                        return 0, json.dumps(self.gh_ref_override[ref_name]), ''
                    if ref_name not in self.gh_refs:
                        return 1, '{"message":"Not Found","status":"404"}', 'gh: Not Found (HTTP 404)'
                    return 0, json.dumps({'ref': f'refs/heads/{ref_name}', 'object': {'type': 'commit', 'sha': self.gh_refs[ref_name]}}), ''
                if '/compare/' in ep:
                    base_s, head_s = ep.split('/compare/', 1)[1].split('...', 1)
                    if (base_s, head_s) in self.gh_compare_errors:
                        return self.gh_compare_errors[(base_s, head_s)]
                    if (base_s, head_s) not in self.gh_compares:
                        return 1, '{"message":"Not Found","status":"404"}', 'gh: Not Found (HTTP 404)'
                    return 0, json.dumps({'status': self.gh_compares[(base_s, head_s)]}), ''
                num = int(ep.rsplit('/', 1)[1])
                return 0, json.dumps(self.prs[num]), ''
            if cmd[0] == 'orca-ide':
                if self.orca_fail:
                    return 1, '', 'orca error'
                if cmd[1:3] == ['terminal', 'list']:
                    res = {'terminals': list(self.terminals), 'totalCount': len(self.terminals),
                           'truncated': False, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                           'topologyRevisions': dict(self.topo_revs), **self.terms_extra}
                    return 0, json.dumps({'ok': True, 'result': res}), ''
                if cmd[1:3] == ['agent', 'list']:
                    res = {'agents': list(self.agents), 'truncated': False,
                           'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
                    return 0, json.dumps({'ok': True, 'result': res}), ''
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
                    if self.proc_fail:
                        return 1, '', 'proc unreadable'
                    return 0, json.dumps(self.folder_procs_map.get(sub[1], {'held': False, 'reason': ''})), ''
            raise AssertionError(f'Unexpected command: {cmd}')

        self._stack.enter_context(patch.object(c, 'HOME', self.home))
        self._stack.enter_context(patch.object(wt, 'HOME', self.home))
        self._stack.enter_context(patch.object(c, 'config', lambda: {'repos': {'demo': {}}}))
        self._stack.enter_context(patch.object(wt, 'config', lambda: {'repos': {'demo': {}}}))
        self._stack.enter_context(patch.object(tc, '_run', side_effect=fake_run))
        self.saved_panes_calls = 0
        def fake_owner_saved_panes():
            self.saved_panes_calls += 1
            return {'tabs': dict(self.saved_tabs), 'revisions': dict(self.saved_revs), 'conversations': {}}
        self._stack.enter_context(patch.object(prune, 'owner_saved_panes', side_effect=fake_owner_saved_panes))
        if hasattr(wt, '_release_job_holders'):
            self._stack.enter_context(patch.object(wt, '_release_job_holders', lambda *a, **k: []))
        clean_env = {k: v for k, v in os.environ.items() if k not in ('POD_STATE_HOME', 'XDG_STATE_HOME')}
        self._stack.enter_context(patch.dict(os.environ, clean_env, clear=True))

    def _git(self, d: pathlib.Path, *args: str) -> str:
        import subprocess
        return subprocess.check_output(['git', '-C', str(d), *args], text=True, stderr=subprocess.STDOUT).strip()

    def _make_job(self, name: str, pr: int, *, merged: bool = True, dropped: bool = False,
                  delivery: str | None = None, with_log: bool = True, with_tab: bool = True,
                  at: str = '2026-01-01T00:00:00Z', pr_sha: str | None = None, branch: str | None = None,
                  obj_pr: int | None = ..., intent_pr: int | None = ..., intent_head: str | None = ...,
                  target: str = 'main', intent_target: str | None = ..., folders: list[str] | None = None) -> tuple[pathlib.Path, str, str]:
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
            'head': {'ref': br, 'sha': pr_sha or sha}, 'base': {'ref': target},
        }
        if with_log:
            self._write_pod_log(
                name, dest, br, pr if obj_pr is ... else obj_pr, merged=merged, dropped=dropped,
                delivery=delivery, at=at, intent_pr=pr if intent_pr is ... else intent_pr,
                intent_head=sha if intent_head is ... else intent_head, target=target,
                intent_target=target if intent_target is ... else intent_target, folders=folders,
            )
        if with_tab:
            h, tid, lid, wid = f'term_{name}', f'tab-{name}', f'leaf-{name}', f'demo::{dest}'
            self.terminals.append({
                'handle': h, 'executionHostId': 'local', 'connected': False, 'verdict': 'exited',
                'ptyId': None, 'incarnationId': None, 'writable': False, 'worktreeId': wid,
                'tabId': tid, 'leafId': lid, 'worktreePath': str(dest),
            })
            self.pres.append({'role': 'coordinator', 'worktree': str(dest), 'terminal': h})
            self.topo_revs[wid] = 1
            self.saved_tabs[tid] = (wid, [lid])
        return dest, br, sha

    def _write_pod_log(self, obj_id: str, dest: pathlib.Path, branch: str, pr: int | None, *,
                       merged: bool = True, dropped: bool = False, delivery: str | None = None,
                       at: str = '2026-01-01T00:00:00Z', last_at: str | None = None,
                       repo: str = 'example-owner/demo', intent_pr: int | None = None,
                       intent_head: str | None = None, target: str = 'main',
                       intent_target: str | None = 'main', folders: list[str] | None = None) -> pathlib.Path:
        import json
        ns_dir = self.home / '.local/state/pod/objectives/example-owner-demo'
        ns_dir.mkdir(parents=True, exist_ok=True)
        p = ns_dir / f'{obj_id}.jsonl'
        first: dict = {'kind': 'objective', 'id': obj_id, 'repository': repo, 'worktree': str(dest),
                       'branch': branch, 'target': target, 'at': at}
        if pr is not None:
            first['pr'] = pr
        if delivery is not None:
            first['delivery'] = delivery
        if folders is not None:
            first['folders'] = list(folders)
        rows = [first]
        end_at = last_at or at
        if dropped:
            rows.append({'kind': 'objective', 'dropped': True, 'at': end_at})
        elif merged:
            intent: dict = {'kind': 'effect', 'id': 'm1', 'phase': 'intent', 'effect': 'merge', 'at': end_at}
            if intent_pr is not None:
                intent['pr'] = intent_pr
            if intent_head is not None:
                intent['head'] = intent_head
            if intent_target is not None:
                intent['target'] = intent_target
            rows.append(intent)
            rows.append({'kind': 'effect', 'id': 'm1', 'phase': 'outcome', 'effect': 'merge',
                         'merged': True, 'merge_commit': 'b' * 40, 'at': end_at})
        p.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
        return p

    def test_list_reports_can_go_and_cli_json_and_changes_nothing(self):
        import contextlib
        import io
        import json

        d1, br1, sha1 = self._make_job('issue-10', 10)
        # Branch-resolved merge intent: objective.pr is None, PR/head/target recorded in merge intent
        d2, br2, _ = self._make_job('issue-11', 11, obj_pr=None, with_tab=False)

        with patch.object(c, 'require_host', lambda *a, **k: None), \
                patch.object(c, 'require_owner', lambda *a, **k: None):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = self.tc.main(['demo', '--json'])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            by_f = {it['folder']: it for it in data['projects']['demo']['items']}
            self.assertEqual(by_f['issue-10']['status'], 'can_go')
            self.assertEqual(by_f['issue-10']['job'], 'issue-10')
            self.assertEqual(by_f['issue-10']['merge_commit'], 'b' * 40)
            self.assertEqual(by_f['issue-10']['commit'], sha1)
            self.assertEqual(by_f['issue-11']['status'], 'can_go')
            self.assertEqual(by_f['issue-11']['pr'], 11)

            txt_buf = io.StringIO()
            with contextlib.redirect_stdout(txt_buf):
                self.assertEqual(self.tc.main(['demo']), 0)
            self.assertIn('issue-10 job=issue-10 merge=bbbbbbbbbbbb -> finished: can go', txt_buf.getvalue())

            # apply is completely removed from Part 1 CLI
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    self.tc.main(['demo', 'apply'])

        self.assertTrue(d1.exists() and d2.exists())
        self.assertTrue(self._git(self.repo_root, 'branch', '--list', br1))
        self.assertTrue(self._git(self.repo_root, 'branch', '--list', br2))
        self.assertFalse(any(a in cmd for cmd in self.git_cmds for a in ('remove', 'update-ref', 'push')))
        self.assertTrue(all('--no-optional-locks' in cmd for cmd in self.git_cmds))

    def test_pod_claims_folders_merge_intents_creation_order_and_open_pod(self):
        # 1. Older delivered objective with newer last_at must NOT outrank newer dropped objective (opened order)
        d_ord, br_ord, sha_ord = self._make_job('order-wt', 20, with_log=False, with_tab=False)
        self._write_pod_log('order-old', d_ord, br_ord, 20, merged=True, intent_pr=20, intent_head=sha_ord,
                            at='2026-01-01T00:00:00Z', last_at='2026-01-10T00:00:00Z')
        self._write_pod_log('order-new', d_ord, br_ord, 21, dropped=True, at='2026-01-05T00:00:00Z')

        # 2. Secondary objective.folders claim on open objective blocks folder
        d_sec, _, _ = self._make_job('sec-wt', 22, with_tab=False)
        self._write_pod_log('other-open', self.wt_parent / 'other-primary', 'om/other', None, merged=False,
                            at='2026-01-06T00:00:00Z', folders=[str(d_sec)])

        # 3. Delivered objective claiming two existing worktrees via folders -> stays
        d_two_a, _, _ = self._make_job('two-a', 23, with_tab=False, folders=[str(self.wt_parent / 'two-b')])
        self._make_job('two-b', 24, with_log=False, with_tab=False)

        # 4. Conflicting merge intent PR and head -> stays
        self._make_job('bad-pr', 25, with_tab=False, obj_pr=25, intent_pr=26)
        self._make_job('bad-head', 27, with_tab=False, intent_head='a' * 40)

        # 5. Populated pod_open (pod status --all --json) blocks matching target branch
        d_open, br_open, _ = self._make_job('open-pod-wt', 28, with_tab=False)
        self.pod_open.append({
            'objective': 'stacked-open', 'repository': 'example-owner/demo',
            'worktree': str(self.wt_parent / 'elsewhere'), 'branch': 'om/child',
            'run': None, 'pr': None, 'target': br_open, 'opened': '2026-01-04T00:00:00Z', 'unaccepted': [],
        })

        # 6. Branch is base of open PR -> stays, AND unambiguous job id is still populated!
        _, br_base, _ = self._make_job('base-pr-wt', 29, with_tab=False)
        self.open_prs.append({'number': 99, 'state': 'open', 'head': {'ref': 'om/c'}, 'base': {'ref': br_base}})

        # 7. Missing intent head, missing intent target, and PR base != target -> stays (unclear)
        self._make_job('no-head', 90, with_tab=False, intent_head=None)
        self._make_job('no-target', 91, with_tab=False, target='', intent_target=None)
        self._make_job('diff-base', 92, with_tab=False)
        self.prs[92]['base']['ref'] = 'release/1'

        # 8. Open objective with interrupted pending merge intent (no outcome) holds PR #93
        d_pend, _, _ = self._make_job('pend-victim', 93, with_tab=False)
        ns_dir = self.home / '.local/state/pod/objectives/example-owner-demo'
        import json
        (ns_dir / 'pending-holder.jsonl').write_text(
            json.dumps({'kind': 'objective', 'id': 'pending-holder', 'repository': 'example-owner/demo',
                        'worktree': str(self.wt_parent / 'other-pend'), 'branch': 'om/other-pend',
                        'target': 'main', 'at': '2026-01-06T00:00:00Z'}) + '\n'
            + json.dumps({'kind': 'effect', 'id': 'm1', 'phase': 'intent', 'effect': 'merge',
                          'pr': 93, 'target': 'main', 'at': '2026-01-06T00:01:00Z'}) + '\n',
            encoding='utf-8',
        )

        res = self.tc.list_cleanup(projects=['demo'])
        by_f = {it['folder']: it for it in res['projects']['demo']['items']}
        self.assertEqual(by_f['order-wt']['status'], 'stays')
        self.assertEqual(by_f['order-wt']['job'], 'order-new')
        self.assertIn('not ended by delivery', by_f['order-wt']['reason'])
        self.assertIn('still open', by_f['sec-wt']['reason'])
        self.assertIn('another worktree also belongs to PR #23', by_f['two-a']['reason'])
        self.assertIn('not primary worktree', by_f['two-b']['reason'])
        self.assertIn('incomplete or conflicting Pod merge evidence', by_f['bad-pr']['reason'])
        self.assertIn('incomplete or conflicting Pod merge evidence', by_f['bad-head']['reason'])
        self.assertIn('incomplete or conflicting Pod merge evidence', by_f['no-head']['reason'])
        self.assertIn('incomplete or conflicting Pod merge evidence', by_f['no-target']['reason'])
        self.assertIn('differs from target', by_f['diff-base']['reason'])
        self.assertIn('open Pod objective pending-holder', by_f['pend-victim']['reason'])
        self.assertIn('open Pod objective stacked-open', by_f['open-pod-wt']['reason'])
        self.assertEqual(by_f['open-pod-wt']['job'], 'open-pod-wt')
        self.assertIn('open PR #99', by_f['base-pr-wt']['reason'])
        self.assertEqual(by_f['base-pr-wt']['job'], 'base-pr-wt')
        self.assertTrue(d_ord.exists() and d_sec.exists() and d_two_a.exists() and d_open.exists() and d_pend.exists())

        # 9. Alternate POD_STATE_HOME configured -> stays (unclear), no missed alternate secondary folders
        import os
        with patch.dict(os.environ, {'POD_STATE_HOME': str(self.tmp / 'alt-pod')}):
            res_alt = self.tc.list_cleanup(projects=['demo'])
        alt_f = {it['folder']: it for it in res_alt['projects']['demo']['items']}
        self.assertIn('alternate Pod state home', alt_f['open-pod-wt']['reason'])

        # 10. Non-int pr in merge intent fails closed cleanly via Problem (no uncaught TypeError)
        (ns_dir / 'bad-type.jsonl').write_text(
            json.dumps({'kind': 'objective', 'id': 'bad-type', 'repository': 'example-owner/demo',
                        'worktree': str(self.wt_parent / 'x'), 'branch': 'om/x', 'target': 'main',
                        'at': '2026-01-06T00:00:00Z'}) + '\n'
            + json.dumps({'kind': 'effect', 'id': 'm1', 'phase': 'intent', 'effect': 'merge',
                          'pr': ['bad'], 'at': '2026-01-06T00:01:00Z'}) + '\n',
            encoding='utf-8',
        )
        res_bad = self.tc.list_cleanup(projects=['demo'])
        self.assertTrue(res_bad['projects']['demo']['errors'])
        self.assertTrue(all(it['status'] == 'stays' for it in res_bad['projects']['demo']['items']))

    def test_default_branch_target_branch_and_github_host_validation(self):
        # Custom repo default branch 'trunk' protects task folder on 'trunk'
        self.repo_meta = {'default_branch': 'trunk'}
        self._make_job('trunk-wt', 30, with_tab=False, branch='trunk')
        # Declared Pod target branch matching folder branch stays
        self._make_job('target-wt', 31, with_tab=False, branch='om/train-1', target='om/train-1', intent_target='om/train-1')
        # Invalid or impossible calendar merged_at timestamp stays
        self._make_job('bad-ts', 32, with_tab=False)
        self.prs[32]['merged_at'] = '2026-02-30T00:00:00Z'
        res = self.tc.list_cleanup(projects=['demo'])
        by_f = {it['folder']: it for it in res['projects']['demo']['items']}
        self.assertIn('protected or default branch (trunk)', by_f['trunk-wt']['reason'])
        self.assertEqual(by_f['trunk-wt']['job'], 'trunk-wt')
        self.assertIn('declared target', by_f['target-wt']['reason'])
        self.assertIn('not merged', by_f['bad-ts']['reason'])

        # Empty --slurp [] fails closed while retaining known task folders as stays with their HEAD
        self.open_prs_raw = []
        res_empty = self.tc.list_cleanup(projects=['demo'])
        self.assertTrue(res_empty['projects']['demo']['errors'])
        self.assertEqual({it['folder'] for it in res_empty['projects']['demo']['items']}, {'trunk-wt', 'target-wt', 'bad-ts'})
        self.assertTrue(all(it['status'] == 'stays' and len(it['commit']) == 40 for it in res_empty['projects']['demo']['items']))
        self.open_prs_raw = None

        # Non-github.com origin host fails closed while retaining known task folders as stays
        self._git(self.repo_root, 'remote', 'set-url', 'origin', 'https://git.example.com/example-owner/demo.git')
        res_host = self.tc.list_cleanup(projects=['demo'])
        self.assertEqual(len(res_host['projects']['demo']['items']), 3)
        self.assertTrue(all(it['status'] == 'stays' for it in res_host['projects']['demo']['items']))
        self.assertIn('github.com', res_host['projects']['demo']['errors'][0])

    def test_git_env_isolation_backlink_cleanliness_locks_and_folder_procs(self):
        import os
        import om_retention as ret

        d_ok, _, _ = self._make_job('clean-env', 40, with_tab=False)
        d_ign, _, _ = self._make_job('ignored-wt', 41, with_tab=False)
        (self.repo_root / '.git/info/exclude').write_text('*.pyc\n__pycache__/\n', encoding='utf-8')
        (d_ign / '__pycache__').mkdir()
        (d_ign / '__pycache__/a.pyc').write_bytes(b'x')

        d_hid, _, _ = self._make_job('hidden-wt', 42, with_tab=False)
        self._git(d_hid, 'update-index', '--assume-unchanged', 'hidden-wt.txt')

        d_sub, _, _ = self._make_job('sub-wt', 43, with_tab=False)
        (d_sub / '.gitmodules').write_text('[submodule "x"]\n\tpath = x\n\turl = https://example.invalid/x.git\n', encoding='utf-8')
        self._git(d_sub, 'add', '.gitmodules')
        self._git(d_sub, 'commit', '-m', 'sub')
        sha_sub = self._git(d_sub, 'rev-parse', 'HEAD')
        self.prs[43]['head']['sha'] = sha_sub
        self._write_pod_log('sub-wt', d_sub, 'om/sub-wt', 43, merged=True, intent_pr=43, intent_head=sha_sub)

        d_lock, _, _ = self._make_job('locked-wt', 44, with_tab=False)
        self._git(self.repo_root, 'worktree', 'lock', '--reason', 'Pod job open', str(d_lock))

        d_bad_bl, br_bl, sha_bl = self._make_job('bad-backlink', 45, with_tab=False)

        # Inherited GIT_DIR / GIT_INDEX_FILE pointing elsewhere must be stripped so clean-env still passes
        with patch.dict(os.environ, {'GIT_DIR': str(self.tmp / 'bogus'), 'GIT_INDEX_FILE': str(self.tmp / 'idx')}):
            res = self.tc.list_cleanup(projects=['demo'])
        by_f = {it['folder']: it for it in res['projects']['demo']['items']}
        self.assertEqual(by_f['clean-env']['status'], 'can_go')
        self.assertIn('working tree not empty', by_f['ignored-wt']['reason'])
        self.assertIn('hidden index flag', by_f['hidden-wt']['reason'])
        self.assertIn('submodule present', by_f['sub-wt']['reason'])
        self.assertIn('Git worktree locked', by_f['locked-wt']['reason'])

        # Tampered .git backlink in admin dir is rejected by _local_check
        gd_bl = pathlib.Path((d_bad_bl / '.git').read_text(encoding='utf-8').strip().removeprefix('gitdir: '))
        (gd_bl / 'gitdir').write_text(str(d_ok / '.git') + '\n', encoding='utf-8')
        with self.assertRaisesRegex(self.tc.ReadError, 'backlink'):
            self.tc._local_check(self.repo_root, d_bad_bl, sha_bl, br_bl)

        # folder_procs constrains to registered task roots, detects open/socket path, fails closed on /proc error
        with self.assertRaisesRegex(ValueError, 'registered task worktree'):
            self.tc.folder_procs(str(self.tmp))
        with patch.object(ret, '_proc_open_paths', return_value=({str(d_ok / 'app.sock')}, True, '')):
            self.assertTrue(self.tc.folder_procs(str(d_ok))['held'])
        with patch.object(ret, '_proc_open_paths', return_value=(set(), False, 'PermissionError')):
            with self.assertRaisesRegex(ValueError, 'PermissionError'):
                self.tc.folder_procs(str(d_ok))

    def test_orca_saved_extra_pane_writable_multipane_foreign_agent_and_roles(self):
        # 1. Single terminal row, but saved_panes() has a second hidden leaf -> stays!
        self._make_job('saved-extra', 50, with_tab=True)
        wid, leaves = self.saved_tabs['tab-saved-extra']
        self.saved_tabs['tab-saved-extra'] = (wid, [*leaves, 'leaf-hidden'])

        # 2. Saved tab with NO terminal row -> stays!
        d_orphan_saved, _, _ = self._make_job('saved-only', 52, with_tab=False)
        self.saved_tabs['tab-sleeping'] = (f'demo::{d_orphan_saved}', ['leaf-s1'])

        # 3. Live Orca agent (real envelope uses worktreeId, no totalCount/hasMore) -> stays!
        d_agent, _, _ = self._make_job('live-agent', 53, with_tab=False)
        self.agents.append({'hostId': 'local', 'kind': 'terminal', 'state': 'working',
                            'orcaSessionId': 'sess-1', 'worktreeId': f'demo::{d_agent}', 'agent': 'claude'})

        # 4. Role & analysts folders skipped directly
        self._git(self.repo_root, 'worktree', 'add', '-b', 'os/demo-lead', str(self.wt_parent / 'lead'), 'main')
        self._git(self.repo_root, 'worktree', 'add', '-b', 'om/analysts-hold', str(self.wt_parent / 'analysts'), 'main')

        res = self.tc.list_cleanup(projects=['demo'])
        by_f = {it['folder']: it for it in res['projects']['demo']['items']}
        self.assertIn('saved layout', by_f['saved-extra']['reason'])
        self.assertIn('saved Orca tab', by_f['saved-only']['reason'])
        self.assertIn('live Orca', by_f['live-agent']['reason'])
        self.assertNotIn('lead', by_f)
        self.assertNotIn('analysts', by_f)

        # 5. Explicit hasMore=True pagination is still rejected
        self.terms_extra = {'hasMore': True}
        res_hm = self.tc.list_cleanup(projects=['demo'])
        self.assertTrue(res_hm['projects']['demo']['errors'])
        self.terms_extra = {}

        # 6. Writable exited handle and row missing ptyId key -> stays!
        self._make_job('writable-tab', 51, with_tab=True)
        self.terminals[-1]['writable'] = True
        self._make_job('missing-pty', 54, with_tab=True)
        del self.terminals[-1]['ptyId']
        res_w = self.tc.list_cleanup(projects=['demo'])
        by_w = {it['folder']: it for it in res_w['projects']['demo']['items']}
        self.assertIn('unverified', by_w['writable-tab']['reason'])
        self.assertIn('unverified', by_w['missing-pty']['reason'])

    def test_partial_list_on_error_hourly_0600_dry_run_size_and_docs(self):
        import json
        import os
        import stat

        self._make_job('good-wt', 60, with_tab=False)
        self._make_job('bad-pr-wt', 61, with_tab=False)
        self.prs[61] = {'number': 61, 'state': 'bogus'}  # malformed PR -> per-folder ReadError

        res = self.tc.list_cleanup(projects=['demo'])
        by_f = {it['folder']: it for it in res['projects']['demo']['items']}
        self.assertEqual(by_f['good-wt']['status'], 'can_go')
        self.assertEqual(by_f['bad-pr-wt']['status'], 'stays')
        self.assertEqual(by_f['bad-pr-wt']['job'], 'bad-pr-wt')
        self.assertEqual(by_f['bad-pr-wt']['pr'], 61)
        self.assertTrue(res['projects']['demo']['errors'])

        # Hourly round under root: uses owner_saved_panes, dry-run skips write, normal writes private 0600 JSON with can_go + 0 errors
        self.prs[61] = {'number': 61, 'state': 'closed', 'merged_at': '2026-01-02T00:00:00Z',
                        'merge_commit_sha': 'b' * 40, 'head': {'ref': 'om/bad-pr-wt', 'sha': by_f['bad-pr-wt']['commit']}, 'base': {'ref': 'main'}}
        round_file = self.tmp / 'task-cleanup-round.json'
        self.saved_panes_calls = 0
        with patch('os.geteuid', return_value=0), \
                patch.object(cs, 'role_snapshot', return_value=self.roles), \
                patch.object(cs, 'presentation_records', return_value={'records': list(self.pres)}), \
                patch.object(cs, 'terminal_cwds', return_value={'terminals': dict(self.cwds)}), \
                patch.object(self.tc, 'folder_procs', return_value={'held': False, 'reason': ''}), \
                patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())):
            self.tc.hourly_round(round_path=round_file, now=1700000000.0, write_round=False)
            self.assertFalse(round_file.exists())
            self.tc.hourly_round(round_path=round_file, now=1700000000.0, write_round=True)
        self.assertGreater(self.saved_panes_calls, 0)
        self.assertEqual(stat.S_IMODE(round_file.lstat().st_mode), 0o600)
        saved = json.loads(round_file.read_text(encoding='utf-8'))
        self.assertEqual(saved['mode'], 'list')
        self.assertEqual(saved['projects']['demo']['errors'], [])
        self.assertEqual({it['folder']: it['status'] for it in saved['projects']['demo']['items']},
                         {'good-wt': 'can_go', 'bad-pr-wt': 'can_go'})

        # Size ceiling (raised from 340 to 420 per OS lead approval), no apply, no hardcoded host/user strings, and docs updated
        root = pathlib.Path(__file__).resolve().parent.parent
        src = (root / 'kit/lib/om_task_cleanup.py').read_text(encoding='utf-8')
        self.assertLessEqual(len(src.splitlines()), 420)
        self.assertNotIn('take_apply', src)
        for forbidden in (f'/home/{c.OWNER}', *c.WORKSTATIONS):
            self.assertNotIn(forbidden, src)
        for rel in ('docs/agents/ROLES.md', 'docs/run/MAINTAIN.md', 'docs/secure/SECURITY.md', 'docs/reference/COMMANDS.md'):
            self.assertIn('tasks clean', (root / rel).read_text(encoding='utf-8'), msg=rel)

    def _age_worktree(self, dest: pathlib.Path, age_sec: float) -> pathlib.Path:
        import os
        import time
        ts = time.time() - age_sec
        gd_raw = (dest / '.git').read_text(encoding='utf-8').strip()[8:].strip()
        gd = pathlib.Path(gd_raw)
        if not gd.is_absolute():
            gd = (dest / gd).resolve()
        paths = [dest, dest / '.git', gd, *(gd / rel for rel in ('HEAD', 'index', 'logs/HEAD') if os.path.lexists(gd / rel))]
        for rdir, dirs, files in os.walk(dest):
            for name in (*dirs, *files):
                paths.append(pathlib.Path(rdir) / name)
        for p in sorted(set(paths), key=lambda x: len(x.parts), reverse=True):
            os.utime(p, (ts, ts), follow_symlinks=False)
        return gd

    def _make_no_pod_wt(self, name: str, *, base: str = 'main', branch: str | None = None,
                        commit: bool = True, age_sec: float = 25 * 3600) -> tuple[pathlib.Path, str, str, pathlib.Path]:
        br = branch or f'om/{name}'
        dest = self.wt_parent / name
        self._git(self.repo_root, 'worktree', 'add', '-b', br, str(dest), base)
        if commit:
            (dest / f'{name}.txt').write_text(f'{name}\n', encoding='utf-8')
            self._git(dest, 'add', f'{name}.txt')
            self._git(dest, 'commit', '-m', f'release work {name}')
        sha = self._git(dest, 'rev-parse', 'HEAD')
        gd = self._age_worktree(dest, age_sec)
        return dest, br, sha, gd

    def test_no_pod_objective_fast_forward_reflog_24h_and_live_github_target(self):
        import os

        # 1. Fast-forward own commit contained in live GitHub default branch, untouched >= 24h -> can_go (two rounds in a row!)
        d_ff, br_ff, sha_ff, gd_ff = self._make_no_pod_wt('rel-ff')
        self.gh_refs['main'] = sha_ff
        self.gh_compares[(sha_ff, sha_ff)] = 'identical'

        # 2. Merge commit (non-ff) contained in live GitHub target -> can_go
        d_m, br_m, sha_m1, _ = self._make_no_pod_wt('rel-merge')
        self._git(self.repo_root, 'branch', 'side-src', 'main')
        d_side = self.tmp / 'side-src'
        self._git(self.repo_root, 'worktree', 'add', str(d_side), 'side-src')
        (d_side / 'side.txt').write_text('side\n', encoding='utf-8')
        self._git(d_side, 'add', 'side.txt')
        self._git(d_side, 'commit', '-m', 'side change')
        self._git(d_m, 'merge', '--no-ff', '--no-edit', 'side-src')
        sha_m = self._git(d_m, 'rev-parse', 'HEAD')
        self._git(self.repo_root, 'worktree', 'remove', '--force', str(d_side))
        self._age_worktree(d_m, 25 * 3600)
        self.gh_compares[(sha_ff, sha_m)] = 'behind'

        # 3. Fresh empty folder sitting on target -> stays
        d_fresh, _, sha_fresh, _ = self._make_no_pod_wt('rel-fresh', commit=False)
        self.gh_compares[(sha_ff, sha_fresh)] = 'behind'

        # 4. Fresh folder only pulled forward (reflog ends with pull, not commit) -> stays
        d_pull, br_pull, _, _ = self._make_no_pod_wt('rel-pulled', commit=False)
        self._git(d_pull, 'merge', '--ff-only', sha_ff)
        reflog_pull = self.repo_root / '.git/logs/refs/heads' / br_pull
        raw_p = reflog_pull.read_text(encoding='utf-8').splitlines()
        raw_p[-1] = raw_p[-1].split('\t', 1)[0] + '\tpull --ff-only origin main: Fast-forward'
        reflog_pull.write_text('\n'.join(raw_p) + '\n', encoding='utf-8')
        self._age_worktree(d_pull, 25 * 3600)

        # 5. Commit then reset back to target, and commit C1 -> C2 -> reset back to C1 -> both stay
        d_rst, _, _, _ = self._make_no_pod_wt('rel-reset')
        self._git(d_rst, 'reset', '--hard', 'main')
        self._age_worktree(d_rst, 25 * 3600)

        d_rst2, _, sha_rst1, _ = self._make_no_pod_wt('rel-reset2')
        (d_rst2 / 'extra.txt').write_text('c2\n', encoding='utf-8')
        self._git(d_rst2, 'add', 'extra.txt')
        self._git(d_rst2, 'commit', '-m', 'second commit')
        self._git(d_rst2, 'reset', '--hard', sha_rst1)
        self._age_worktree(d_rst2, 25 * 3600)
        self.gh_compares[(sha_ff, sha_rst1)] = 'behind'

        # 6. Unpublished commit (not on GitHub -> 404 compare) -> stays with 0 errors
        self._make_no_pod_wt('rel-unpub')

        # 7. Stale local ref: local origin/main contains commit, live GitHub main does NOT -> stays
        d_stale, _, sha_stale, _ = self._make_no_pod_wt('rel-stale')
        self._git(self.repo_root, 'update-ref', 'refs/remotes/origin/main', sha_stale)
        self.gh_compares[(sha_ff, sha_stale)] = 'ahead'

        # 8. Open PR on branch -> stays
        _, br_opr, sha_opr, _ = self._make_no_pod_wt('rel-openpr')
        self.open_prs.append({'number': 88, 'state': 'open', 'head': {'ref': br_opr}, 'base': {'ref': 'main'}})
        self.gh_compares[(sha_ff, sha_opr)] = 'behind'

        # 9. Touched 23 hours ago (< 24h) -> stays
        _, _, sha_23h, _ = self._make_no_pod_wt('rel-23h', age_sec=23 * 3600)
        self.gh_compares[(sha_ff, sha_23h)] = 'behind'

        # 10. Missing reflog, shortened/expired reflog, and symlink reflog -> all stay
        _, br_miss, sha_miss, _ = self._make_no_pod_wt('rel-noref')
        (self.repo_root / '.git/logs/refs/heads' / br_miss).unlink()
        self.gh_compares[(sha_ff, sha_miss)] = 'behind'

        _, br_exp, sha_exp, _ = self._make_no_pod_wt('rel-expired')
        exp_path = self.repo_root / '.git/logs/refs/heads' / br_exp
        exp_lines = exp_path.read_text(encoding='utf-8').splitlines()
        exp_path.write_text(exp_lines[-1] + '\n', encoding='utf-8')
        self.gh_compares[(sha_ff, sha_exp)] = 'behind'

        _, br_sym, sha_sym, _ = self._make_no_pod_wt('rel-symref')
        sym_path = self.repo_root / '.git/logs/refs/heads' / br_sym
        real_copy = self.tmp / 'reflog-copy'
        real_copy.write_text(sym_path.read_text(encoding='utf-8'), encoding='utf-8')
        sym_path.unlink()
        sym_path.symlink_to(real_copy)
        self.gh_compares[(sha_ff, sha_sym)] = 'behind'

        idx_mtime_before = (gd_ff / 'index').lstat().st_mtime
        res1 = self.tc.list_cleanup(projects=['demo'])
        self.assertEqual(res1['projects']['demo']['errors'], [])
        self.assertEqual((gd_ff / 'index').lstat().st_mtime, idx_mtime_before)
        res2 = self.tc.list_cleanup(projects=['demo'])
        self.assertEqual(res2['projects']['demo']['errors'], [])

        for res in (res1, res2):
            by_f = {it['folder']: it for it in res['projects']['demo']['items']}
            self.assertEqual(by_f['rel-ff']['status'], 'can_go')
            self.assertEqual(by_f['rel-ff']['target'], 'main')
            self.assertEqual(by_f['rel-merge']['status'], 'can_go')
            self.assertEqual(by_f['rel-merge']['target'], 'main')
            self.assertIn('rel-ff head=' + sha_ff[:12] + ' -> finished: can go (target=main)', self.tc._format_text(res))
            self.assertEqual(by_f['rel-fresh']['status'], 'stays')
            self.assertIn('branch creation commit', by_f['rel-fresh']['reason'])
            self.assertEqual(by_f['rel-pulled']['status'], 'stays')
            self.assertIn('not reached by own commit', by_f['rel-pulled']['reason'])
            self.assertEqual(by_f['rel-reset']['status'], 'stays')
            self.assertEqual(by_f['rel-reset2']['status'], 'stays')
            self.assertIn('not reached by own commit', by_f['rel-reset2']['reason'])
            self.assertEqual(by_f['rel-unpub']['status'], 'stays')
            self.assertIn('not contained in live GitHub target', by_f['rel-unpub']['reason'])
            self.assertEqual(by_f['rel-stale']['status'], 'stays')
            self.assertIn('not contained in live GitHub target', by_f['rel-stale']['reason'])
            self.assertEqual(by_f['rel-openpr']['status'], 'stays')
            self.assertIn('open PR #88', by_f['rel-openpr']['reason'])
            self.assertEqual(by_f['rel-23h']['status'], 'stays')
            self.assertIn('within 24 hours', by_f['rel-23h']['reason'])
            self.assertEqual(by_f['rel-noref']['status'], 'stays')
            self.assertIn('reflog missing', by_f['rel-noref']['reason'])
            self.assertEqual(by_f['rel-expired']['status'], 'stays')
            self.assertIn('shortened or expired', by_f['rel-expired']['reason'])
            self.assertEqual(by_f['rel-symref']['status'], 'stays')
            self.assertIn('reflog unreadable', by_f['rel-symref']['reason'])

        # PR 2a: apply caller passing meta={} now gets can_go with id, gd, tabs, target populated
        wt_rows = self.tc._worktrees(self.repo_root)
        snap = self.tc._snapshot('demo', self.repo_root, wt_rows)
        row_ff = next(r for r in wt_rows if pathlib.Path(r['worktree']) == d_ff)
        meta_apply: dict = {}
        item_apply, err_apply = self.tc._evaluate(self.repo_root, d_ff, row_ff, snap, meta=meta_apply)
        self.assertIsNone(err_apply)
        self.assertEqual(item_apply['status'], 'can_go')
        self.assertEqual(item_apply['target'], 'main')
        self.assertEqual(meta_apply['target'], 'main')
        self.assertEqual(meta_apply['tabs'], [])
        self.assertIsInstance(meta_apply['id'], tuple)
        self.assertTrue(meta_apply['gd'].is_dir())

    def test_no_pod_canonical_integration_branch_rules(self):
        # Create an integration branch 'develop' checked out in canonical checkout with origin upstream
        base_main = self._git(self.repo_root, 'rev-parse', 'main')
        self._git(self.repo_root, 'checkout', '-b', 'develop', 'main')
        self._git(self.repo_root, 'config', 'branch.develop.remote', 'origin')
        self._git(self.repo_root, 'config', 'branch.develop.merge', 'refs/heads/develop')

        d_rel, _, sha_rel, _ = self._make_no_pod_wt('rel-integ', base='develop')
        self.gh_refs['main'] = base_main
        self.gh_refs['develop'] = sha_rel
        self.gh_compares[(base_main, sha_rel)] = 'ahead'
        self.gh_compares[(sha_rel, sha_rel)] = 'identical'

        # Valid canonical integration branch proves rel-integ and names target=develop
        res_ok = self.tc.list_cleanup(projects=['demo'])
        by_f = {it['folder']: it for it in res_ok['projects']['demo']['items']}
        self.assertEqual(by_f['rel-integ']['status'], 'can_go')
        self.assertEqual(by_f['rel-integ']['target'], 'develop')
        self.assertIn('(target=develop)', self.tc._format_text(res_ok))

        # Integration branch missing on GitHub (404) -> only default branch counts -> stays
        del self.gh_refs['develop']
        res_404 = self.tc.list_cleanup(projects=['demo'])
        self.assertEqual(res_404['projects']['demo']['errors'], [])
        self.assertEqual(res_404['projects']['demo']['items'][0]['status'], 'stays')
        self.gh_refs['develop'] = sha_rel

        # Integration branch is head of open PR -> ignored, only default counts -> stays
        self.open_prs.append({'number': 91, 'state': 'open', 'head': {'ref': 'develop'}, 'base': {'ref': 'main'}})
        res_opr = self.tc.list_cleanup(projects=['demo'])
        self.assertEqual(res_opr['projects']['demo']['items'][0]['status'], 'stays')
        self.open_prs.clear()

        # Canonical checkout on a task branch (om/...) -> ignored, only default counts -> stays
        self._git(self.repo_root, 'checkout', '-b', 'om/canon-task', 'develop')
        self._git(self.repo_root, 'config', 'branch.om/canon-task.remote', 'origin')
        self._git(self.repo_root, 'config', 'branch.om/canon-task.merge', 'refs/heads/develop')
        res_task = self.tc.list_cleanup(projects=['demo'])
        self.assertEqual(res_task['projects']['demo']['items'][0]['status'], 'stays')

        # Detached canonical checkout -> ignored, only default counts -> stays
        self._git(self.repo_root, 'checkout', '--detach', 'develop')
        res_det = self.tc.list_cleanup(projects=['demo'])
        self.assertEqual(res_det['projects']['demo']['items'][0]['status'], 'stays')

        # Integration branch checked out in a task folder -> ignored, only default counts -> stays
        self._git(self.repo_root, 'checkout', 'main')
        self._git(self.repo_root, 'checkout', '-b', 'canon-alias', 'develop')
        self._git(self.repo_root, 'config', 'branch.canon-alias.remote', 'origin')
        self._git(self.repo_root, 'config', 'branch.canon-alias.merge', 'refs/heads/develop')
        self._git(self.repo_root, 'worktree', 'add', str(self.wt_parent / 'task-on-dev'), 'develop')
        res_wt = self.tc.list_cleanup(projects=['demo'])
        by_f_wt = {it['folder']: it for it in res_wt['projects']['demo']['items']}
        self.assertEqual(by_f_wt['rel-integ']['status'], 'stays')
        self.assertEqual(by_f_wt['task-on-dev']['status'], 'stays')

    def test_no_pod_pr523_advisories_partial_target_error_canonical_guards_and_non_404(self):
        # Set up canonical integration branch 'develop' + two no-Pod release folders
        self._git(self.repo_root, 'checkout', '-b', 'develop', 'main')
        self._git(self.repo_root, 'config', 'branch.develop.remote', 'origin')
        self._git(self.repo_root, 'config', 'branch.develop.merge', 'refs/heads/develop')
        _, _, sha1, _ = self._make_no_pod_wt('rel-a1', base='develop')
        _, _, sha2, _ = self._make_no_pod_wt('rel-a2', base='develop')
        self.gh_refs['main'] = sha1
        self.gh_refs['develop'] = sha2
        self.gh_compares[(sha1, sha1)] = 'identical'
        self.gh_compares[(sha1, sha2)] = 'identical'

        # a1.1 + a1.3: default_br succeeds, integ_br fails with non-404 HTTP 500 -> BOTH folders stay with errors
        self.gh_ref_errors['develop'] = (1, '{"message":"Server Error","status":"500"}', 'gh: Internal Server Error (HTTP 500)')
        res_500 = self.tc.list_cleanup(projects=['demo'])
        d500 = res_500['projects']['demo']
        self.assertEqual(len(d500['errors']), 2, msg=str(d500))
        self.assertTrue(all(it['status'] == 'stays' for it in d500['items']), msg=str(d500))
        self.gh_ref_errors.clear()

        # a1.3: direct non-404 HTTP 500 on compare call -> stays with error
        self.gh_compare_errors[(sha1, sha1)] = (1, '{"message":"Server Error","status":"500"}', 'gh: Internal Server Error (HTTP 500)')
        res_c500 = self.tc.list_cleanup(projects=['demo'])
        dc500 = res_c500['projects']['demo']
        by_c = {it['folder']: it for it in dc500['items']}
        self.assertEqual(by_c['rel-a1']['status'], 'stays')
        self.assertTrue(any('rel-a1' in e for e in dc500['errors']), msg=str(dc500))
        self.gh_compare_errors.clear()

        # a1.2: mismatched ref['ref'] returned by GitHub -> ReadError, stays with error
        self.gh_ref_override['main'] = {'ref': 'refs/heads/other', 'object': {'type': 'commit', 'sha': sha1}}
        res_badref = self.tc.list_cleanup(projects=['demo'])
        self.assertTrue(res_badref['projects']['demo']['errors'])
        self.assertTrue(all(it['status'] == 'stays' for it in res_badref['projects']['demo']['items']))
        self.gh_ref_override.clear()

        # a1.2: canonical checkout on a reserved role branch ignored as integration target
        import om_coordinator_launch as launch
        reserved_br = next(b for b in sorted(launch.RESERVED_ROLE_BRANCHES) if not b.startswith(('om/', 'os/', 'release/', 'train/')))
        self._git(self.repo_root, 'checkout', '-b', reserved_br, 'develop')
        self._git(self.repo_root, 'config', f'branch.{reserved_br}.remote', 'origin')
        self._git(self.repo_root, 'config', f'branch.{reserved_br}.merge', 'refs/heads/develop')
        wt_rows = self.tc._worktrees(self.repo_root)
        self.assertIsNone(self.tc._canonical_target(self.repo_root, 'demo', wt_rows, self.roles, 'main', {}))

        # a1.2: branch.<cur>.merge containing '..' segment rejected
        self._git(self.repo_root, 'checkout', '-b', 'canon-bad', 'develop')
        self._git(self.repo_root, 'config', 'branch.canon-bad.remote', 'origin')
        self._git(self.repo_root, 'config', 'branch.canon-bad.merge', 'refs/heads/a/../develop')
        wt_rows = self.tc._worktrees(self.repo_root)
        self.assertIsNone(self.tc._canonical_target(self.repo_root, 'demo', wt_rows, self.roles, 'main', {}))


if __name__ == '__main__':
    unittest.main()
