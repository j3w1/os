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


if __name__ == '__main__':
    unittest.main()
