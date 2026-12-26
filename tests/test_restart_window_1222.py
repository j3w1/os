"""Regression tests for #1222 (Batch S: restart-window fixes)."""
import contextlib
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import Mock, patch

import support  # noqa: F401  (kit/lib on the path; owner guard)
import ce_admin_store as st
import ce_core as core
import ce_orca_restart as restart
import ce_orca_resume as resume


def _sanitized_a2_terminals():
    """Sanitized shape of orca-terminals-after-A2.json: 1 connected, 6 disconnected claude, 20 disconnected None."""
    rows = [{
        'handle': 'term_a2-director', 'connected': True, 'orphaned': False, 'executionHostId': 'local',
        'agentIdentity': 'claude', 'ptyId': 'ws-dir::/home/j3w1/worktrees/os/director@@serve-a2',
        'tabId': 'tab-dir', 'leafId': 'leaf-dir',
        'worktreeId': 'ws-dir::/home/j3w1/worktrees/os/director',
        'worktreePath': '/home/j3w1/worktrees/os/director',
    }]
    for i, name in enumerate(('os', 'pod', 'site-a', 'site-b', 'site-c', 'site-d'), start=1):
        rows.append({
            'handle': f'term_a2-lead-{i}', 'connected': False, 'orphaned': False, 'executionHostId': 'local',
            'agentIdentity': 'claude', 'ptyId': None, 'tabId': f'tab-lead-{i}', 'leafId': f'leaf-lead-{i}',
            'worktreeId': f'ws-{name}::/home/j3w1/worktrees/{name}/lead',
            'worktreePath': f'/home/j3w1/worktrees/{name}/lead',
        })
    for i in range(1, 21):
        rows.append({
            'handle': f'term_a2-lazy-{i}', 'connected': False, 'orphaned': False, 'executionHostId': 'local',
            'agentIdentity': None, 'ptyId': None, 'tabId': f'tab-lazy-{i}', 'leafId': f'leaf-lazy-{i}',
            'worktreeId': f'ws-lazy-{i}', 'worktreePath': f'/home/j3w1/worktrees/os/issue-{i}',
        })
    return rows


def _sanitized_a3_terminals():
    """Sanitized shape of orca-terminals-after-A3.json: 1 connected claude, 11 disconn claude, 1 codex, 2 agy, 1 None."""
    rows = [{
        'handle': 'term_a3-director', 'connected': True, 'orphaned': False, 'executionHostId': 'local',
        'agentIdentity': 'claude', 'ptyId': 'ws-dir::/home/j3w1/worktrees/os/director@@serve-a3',
        'tabId': 'tab-dir', 'leafId': 'leaf-dir',
        'worktreeId': 'ws-dir::/home/j3w1/worktrees/os/director',
        'worktreePath': '/home/j3w1/worktrees/os/director',
    }]
    for i in range(1, 12):
        rows.append({
            'handle': f'term_a3-claude-{i}', 'connected': False, 'orphaned': False, 'executionHostId': 'local',
            'agentIdentity': 'claude', 'ptyId': None, 'tabId': f'tab-c-{i}', 'leafId': f'leaf-c-{i}',
            'worktreeId': f'ws-c-{i}', 'worktreePath': f'/home/j3w1/worktrees/os/seat-{i}',
        })
    rows.append({
        'handle': 'term_a3-codex-1', 'connected': False, 'orphaned': False, 'executionHostId': 'local',
        'agentIdentity': 'codex', 'ptyId': None, 'tabId': 'tab-x-1', 'leafId': 'leaf-x-1',
        'worktreeId': 'ws-x-1', 'worktreePath': '/home/j3w1/worktrees/os/codex-1',
    })
    for i in (1, 2):
        rows.append({
            'handle': f'term_a3-agy-{i}', 'connected': False, 'orphaned': False, 'executionHostId': 'local',
            'agentIdentity': 'antigravity', 'ptyId': None, 'tabId': f'tab-a-{i}', 'leafId': f'leaf-a-{i}',
            'worktreeId': f'ws-a-{i}', 'worktreePath': f'/home/j3w1/worktrees/os/agy-{i}',
        })
    rows.append({
        'handle': 'term_a3-shell-1', 'connected': False, 'orphaned': False, 'executionHostId': 'local',
        'agentIdentity': None, 'ptyId': None, 'tabId': 'tab-s-1', 'leafId': 'leaf-s-1',
        'worktreeId': 'ws-s-1', 'worktreePath': '/home/j3w1/worktrees/os/shell-1',
    })
    return rows


class AdoptPtyObserverTests(unittest.TestCase):
    def _build_sudo_pty_fixture(self, *, outer_exe='sudo', inner_exe='sudo', inner_uid=0, outer_uid=0,
                                outer_tty=1, outer_session=79, include_outer_in_cgroup=True):
        home = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        claude_bin = home / 'claude'
        sudo_bin = home / 'sudo'
        other_bin = home / 'other'
        for b in (claude_bin, sudo_bin, other_bin):
            b.touch()
        proc = home / 'proc'
        for pid, exe in ((79, other_bin),
                         (80, sudo_bin if outer_exe == 'sudo' else other_bin),
                         (81, sudo_bin if inner_exe == 'sudo' else other_bin),
                         (82, claude_bin)):
            p = proc / str(pid)
            p.mkdir(parents=True)
            (p / 'exe').symlink_to(exe)
            (p / 'cwd').symlink_to(home)
        candidate = proc / '82'
        (candidate / 'environ').write_bytes(b'ORCA_TERMINAL_HANDLE=term_claude\0ORCA_PANE_KEY=tab:leaf\0')
        session = 'aaaaaaaa-0000-4000-8000-000000000001'
        (candidate / 'cmdline').write_bytes(f'claude\0--resume\0{session}\0'.encode())
        sessions = home / '.claude' / 'sessions'
        sessions.mkdir(parents=True, mode=0o700)
        receipt = sessions / '82.json'
        receipt.write_text(json.dumps({
            'pid': 82, 'procStart': '164', 'cwd': str(home), 'kind': 'interactive', 'sessionId': session,
        }))
        receipt.chmod(0o600)
        owner = os.getuid()
        stats = {
            79: {'pid': 79, 'uid': owner, 'parent': 50, 'tty': 1, 'session': 79,
                 'group': 79, 'foreground': 80, 'start_ticks': '158'},
            80: {'pid': 80, 'uid': outer_uid, 'parent': 79, 'tty': outer_tty, 'session': outer_session,
                 'group': 80, 'foreground': 80, 'start_ticks': '160'},
            81: {'pid': 81, 'uid': inner_uid, 'parent': 80, 'tty': 2, 'session': 81,
                 'group': 81, 'foreground': 82, 'start_ticks': '162'},
            82: {'pid': 82, 'uid': owner, 'parent': 81, 'tty': 2, 'session': 81,
                 'group': 82, 'foreground': 82, 'start_ticks': '164'},
        }
        processes = {'79': 158, '81': 162, '82': 164}
        if include_outer_in_cgroup:
            processes['80'] = 160
        term = {
            'handle': 'term_claude', 'agentIdentity': 'claude', 'tabId': 'tab', 'leafId': 'leaf',
            'worktreePath': str(home), 'worktreeId': 'workspace', 'ptyId': 'pty-native',
            'executionHostId': 'local', 'connected': True,
        }
        return home, proc, claude_bin, sudo_bin, term, processes, stats, session

    def test_providers_observes_claude_launched_through_sudo_use_pty_chain(self):
        home, proc, claude_bin, sudo_bin, term, processes, stats, session = self._build_sudo_pty_fixture()
        with (patch('ce_roles_thin.agent_executable', return_value=str(claude_bin)),
              patch('ce_roles_thin.status_directory', side_effect=lambda p, **kw: os.open(p, os.O_RDONLY | os.O_DIRECTORY)),
              patch.object(restart, 'SUDO_BIN', sudo_bin),
              patch.object(restart.c, 'HOME', home),
              patch.object(restart.c, 'uidgid', return_value=(os.getuid(), os.getgid())),
              patch.object(restart, 'process_stat', side_effect=lambda pid, **_: stats[pid])):
            rows = restart._providers({'term_claude': term}, processes, proc=proc, pty_roots={'term_claude': 79})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['session'], session)
        self.assertEqual(rows[0]['process'], {'pid': 82, 'start_ticks': '164'})

    def test_providers_rejects_foreign_pty_without_verified_sudo_chain(self):
        cases = (
            ('inner_not_sudo', {'inner_exe': 'other'}),
            ('outer_not_sudo', {'outer_exe': 'other'}),
            ('inner_not_root', {'inner_uid': os.getuid()}),
            ('outer_wrong_tty', {'outer_tty': 9}),
            ('outer_wrong_session', {'outer_session': 999}),
            ('outer_outside_cgroup', {'include_outer_in_cgroup': False}),
        )
        for name, overrides in cases:
            with self.subTest(case=name):
                home, proc, claude_bin, sudo_bin, term, processes, stats, _ = self._build_sudo_pty_fixture(**overrides)
                with (patch('ce_roles_thin.agent_executable', return_value=str(claude_bin)),
                      patch.object(restart, 'SUDO_BIN', sudo_bin),
                      patch.object(restart.c, 'HOME', home),
                      patch.object(restart.c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                      patch.object(restart, 'process_stat', side_effect=lambda pid, **_: stats[pid])):
                    rows = restart._providers({'term_claude': term}, processes, proc=proc, pty_roots={'term_claude': 79})
                self.assertEqual(rows, [])

    def test_providers_rejects_sudo_chain_that_changes_mid_read(self):
        home, proc, claude_bin, sudo_bin, term, processes, stats, _ = self._build_sudo_pty_fixture()
        calls = {81: 0}

        def unstable_stat(pid, **kwargs):
            if pid == 81:
                calls[81] += 1
                if calls[81] > 1:
                    return dict(stats[81], start_ticks='999')
            return stats[pid]

        with (patch('ce_roles_thin.agent_executable', return_value=str(claude_bin)),
              patch('ce_roles_thin.status_directory', side_effect=lambda p, **kw: os.open(p, os.O_RDONLY | os.O_DIRECTORY)),
              patch.object(restart, 'SUDO_BIN', sudo_bin),
              patch.object(restart.c, 'HOME', home),
              patch.object(restart.c, 'uidgid', return_value=(os.getuid(), os.getgid())),
              patch.object(restart, 'process_stat', side_effect=unstable_stat)):
            rows = restart._providers({'term_claude': term}, processes, proc=proc, pty_roots={'term_claude': 79})
        self.assertEqual(rows, [])

    def test_providers_rejects_single_sudo_without_inner_sudo_on_provider_tty(self):
        """Regression for a1.1: direct child of root-tty sudo on another tty must be rejected."""
        home, proc, claude_bin, sudo_bin, term, processes, stats, _ = self._build_sudo_pty_fixture()
        stats[82]['parent'] = 80  # skip inner sudo (81)
        with (patch('ce_roles_thin.agent_executable', return_value=str(claude_bin)),
              patch('ce_roles_thin.status_directory', side_effect=lambda p, **kw: os.open(p, os.O_RDONLY | os.O_DIRECTORY)),
              patch.object(restart, 'SUDO_BIN', sudo_bin),
              patch.object(restart.c, 'HOME', home),
              patch.object(restart.c, 'uidgid', return_value=(os.getuid(), os.getgid())),
              patch.object(restart, 'process_stat', side_effect=lambda pid, **_: stats[pid])):
            rows = restart._providers({'term_claude': term}, processes, proc=proc, pty_roots={'term_claude': 79})
        self.assertEqual(rows, [])

    def test_providers_rejects_sudo_exe_inode_change_mid_read(self):
        """Regression for a1.2: sudo ancestor execing another binary mid-read must be rejected."""
        home, proc, claude_bin, sudo_bin, term, processes, stats, session = self._build_sudo_pty_fixture()
        other_bin = home / 'other'

        def mutate_exe_during_session(before, worktree):
            exe = proc / '81' / 'exe'
            exe.unlink()
            exe.symlink_to(other_bin)
            return session

        with (patch('ce_roles_thin.agent_executable', return_value=str(claude_bin)),
              patch.object(restart, '_current_claude_session', side_effect=mutate_exe_during_session),
              patch.object(restart, 'SUDO_BIN', sudo_bin),
              patch.object(restart.c, 'HOME', home),
              patch.object(restart.c, 'uidgid', return_value=(os.getuid(), os.getgid())),
              patch.object(restart, 'process_stat', side_effect=lambda pid, **_: stats[pid])):
            rows = restart._providers({'term_claude': term}, processes, proc=proc, pty_roots={'term_claude': 79})
        self.assertEqual(rows, [])


class CaptureDiagnosticsTests(unittest.TestCase):
    def test_capture_records_the_coordinators_reason_when_empty_or_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            native = Mock()

            # Case 1: nothing to seal
            diag = {}
            with patch('ce_coordinator_launch.sealed_coordinator_evidence', return_value={}):
                result = resume.capture_coordinators(native, diagnostics=diag)
            self.assertEqual(result, {})
            self.assertEqual(diag['coordinators']['status'], 'empty')
            self.assertEqual(diag['coordinators']['reason'], 'no_sealed_coordinators')

            # Case 3: exception during capture is recorded, not silently swallowed
            diag3 = {}
            with patch('ce_coordinator_launch.sealed_coordinator_evidence', side_effect=ValueError('bad coord')):
                result3 = resume.capture_coordinators(native, diagnostics=diag3)
            self.assertEqual(result3, {})
            self.assertEqual(diag3['coordinators']['status'], 'error')
            self.assertIn('ValueError', diag3['coordinators']['reason'])

            # Case 4: manifest persists capture_diagnostics
            manifests = root / 'manifests'
            intent = {
                'id': 'win-122200000001', 'operation': 'op-1', 'authorization': {'epoch': 1},
                'store_instance': 'inst-1', 'old_runtime': 'rt-1',
                'live_handles': ['term_lead-1'], 'processes': {'82': 164},
                'final_read': {'complete': True},
            }
            with (patch.object(resume, '_directory', side_effect=lambda p, **kw: os.open(p, os.O_RDONLY | os.O_DIRECTORY)),
                  patch.object(resume, '_OWNER_UID', os.getuid())):
                mid = resume.capture({'id': 'win-122200000001'}, intent, root=manifests, lead_settings={},
                                     capture_diagnostics=diag3)
                saved = resume.load(mid, root=manifests)
            self.assertEqual(saved['capture_diagnostics'], diag3)

    def test_capture_diagnostics_records_coordinator_inventory_failure(self):
        """Regression for a1.3: coordinator inventory failures are recorded explicitly."""
        import types
        import ce_coordinator_launch as cl

        with tempfile.TemporaryDirectory() as tmp:
            native = Mock()

            fake_obj = types.SimpleNamespace(
                problem=None, repository='j3w1/os', objective='issue-999',
                worktree='/home/j3w1/worktrees/os/issue-999', branch='orca/issue-999', run='run_999',
            )
            fake_guard = Mock()
            fake_guard.pod_objectives.return_value = [fake_obj]
            diag_coord = {}
            with (patch('ce_seat_report._NativeGuard', return_value=fake_guard),
                  patch('ce_admin_fam_pod.terminal_inventory_snapshot', return_value=(None, None, None))):
                found = cl.sealed_coordinator_evidence(native, diagnostics=diag_coord)
            self.assertEqual(found, {})
            self.assertEqual(diag_coord['status'], 'empty')
            self.assertEqual(diag_coord['reason'], 'inventory_unavailable')
            self.assertEqual(diag_coord['open'], 1)

            # a2.1 & a2.2: unreadable objective alone must never report no_open_objectives
            unreadable_obj = types.SimpleNamespace(
                problem='log_unreadable', repository='j3w1/other-repo', objective='issue-999',
                worktree=None, branch=None, run=None,
            )
            fake_guard.pod_objectives.return_value = [unreadable_obj]
            diag_unreadable = {}
            with patch('ce_seat_report._NativeGuard', return_value=fake_guard):
                self.assertEqual(cl.sealed_coordinator_evidence(native, diagnostics=diag_unreadable), {})
            self.assertEqual(diag_unreadable['status'], 'empty')
            self.assertEqual(diag_unreadable['reason'], 'objectives_unreadable')
            self.assertEqual(diag_unreadable['skipped'], {'j3w1/other-repo:issue-999': 'problem:log_unreadable'})

            # a2.2 & a3.1: available inventory entering per-objective loop preserves both repos sharing objective name
            fake_guard.pod_objectives.return_value = [unreadable_obj, fake_obj]
            fake_guard.terminal_frame = {'result': {'terminals': [{
                'handle': 'term_coord-999', 'connected': True, 'orphaned': False, 'executionHostId': 'local',
                'worktreePath': '/home/j3w1/worktrees/os/issue-999',
            }]}}
            diag_loop = {}
            with (patch('ce_seat_report._NativeGuard', return_value=fake_guard),
                  patch('ce_admin_fam_pod.terminal_inventory_snapshot', return_value=([], 'rt-1', None)),
                  patch('ce_seat_report._active_workers_by_handle', return_value=({'by_handle': {}}, None)),
                  patch.object(cl, '_normalize_coordinator_worktree',
                               return_value=pathlib.Path('/home/j3w1/worktrees/os/issue-999')),
                  patch.object(cl, 'reserved_role_worktree_reason', return_value=None),
                  patch('ce_seat_report._read_run', side_effect=ValueError('run_unreadable'))):
                self.assertEqual(cl.sealed_coordinator_evidence(native, diagnostics=diag_loop), {})
            self.assertEqual(diag_loop['status'], 'empty')
            self.assertEqual(diag_loop['reason'], 'no_coordinators_verified')
            self.assertEqual(diag_loop['skipped'], {
                'j3w1/other-repo:issue-999': 'problem:log_unreadable',
                'j3w1/os:issue-999': 'error:ValueError',
            })

    def test_capture_diagnostics_scope_avoids_extra_step_kwargs_and_persists_diagnostics(self):
        import ce_orca_window

        seen = {}
        diag = {'leads': {'status': 'empty', 'reason': 'no_eligible_leads'}}

        def fake_step(auth, kind, op, effect):
            seen['diag'] = ce_orca_window._CAPTURE_DIAGNOSTICS.get()
            return {'id': 'win-122200000002'}

        with (patch.object(ce_orca_window, 'step', side_effect=fake_step),
              patch.object(ce_orca_window, '_default_store', return_value=Mock()),
              patch('ce_admin_fam_pod.Native', return_value=Mock()),
              patch('ce_orca_resume.capture_coordinators', side_effect=lambda n, *, diagnostics=None: (diagnostics.update(diag) or {}) if diagnostics is not None else {})):
            out = ce_orca_window.host_update_step(
                {'kind': 'owner_drained', 'command': 'host update apply', 'owner_shell': True},
                'restart', 'eff-1',
            )
        self.assertEqual(out, {'id': 'win-122200000002'})
        self.assertEqual(seen['diag'], diag)
        self.assertIsNone(ce_orca_window._CAPTURE_DIAGNOSTICS.get())

        # Also exercise the real begin() -> ce_orca_resume.capture() handoff via capture_diagnostics_scope
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            service = {'ActiveState': 'active', 'InvocationID': 'a' * 32,
                       'ControlGroup': '/orca-serve.service', 'MainPID': '50'}
            snapshot = {
                'down': False, 'runtime': 'rt-scope', 'live_handles': ['term_lead-1'],
                'processes': {'50': 1}, 'invocation': 'a' * 32, 'control_group': '/orca-serve.service',
            }
            with (patch.object(ce_orca_window, '_service', return_value=service),
                  patch.object(ce_orca_window, '_boot_id', return_value='boot-1'),
                  patch.object(ce_orca_window, '_write_once'),
                  patch('ce_orca_resume.capture') as cap_mock,
                  ce_orca_window.capture_diagnostics_scope(diag)):
                handle = ce_orca_window.begin(
                    operation='op-1', effect='eff-1', kind='restart',
                    authorization={'epoch': 1}, root=root, snapshot=snapshot,
                )
            self.assertIsNotNone(handle)
            cap_mock.assert_called_once()
            self.assertEqual(cap_mock.call_args.kwargs.get('capture_diagnostics'), diag)


class RestartReportF1Tests(unittest.TestCase):
    def test_a2_disconnected_inventory_flags_owed_roles_and_never_says_none_observed_when_zero_checked(self):
        import ce_orca_maintenance as om
        # Disconnected inventory: 0 seats proved back; Director + os lead + pod lead are owed; parked ignored.
        summary = {
            'ok': False,
            'roles': {'ok': False, 'items': [
                {'label': 'Director', 'status': 'held', 'code': 'disconnected'},
                {'label': 'os lead', 'status': 'held', 'code': 'disconnected'},
                {'label': 'pod lead', 'status': 'held', 'code': 'disconnected'},
            ], 'errors': []},
            'analysts': {'ok': True, 'items': [], 'errors': []},
            'coordinators': {'ok': True, 'items': [], 'errors': []},
        }
        text = om.format_owner_restart_result(
            summary, action='restart', pre_stop_seats=['Director', 'os lead', 'pod lead'],
        )
        self.assertFalse(text.startswith('✅'))
        self.assertNotIn('All ', text)
        self.assertNotIn('all back', text.lower())
        self.assertIn('3 missing', text)
        self.assertIn('3 seats are missing. The dev lead is repairing them.', text)
        self.assertNotIn('not proved back', text)
        self.assertNotIn('parked-repo', text)

    def test_a3_partial_observation_counts_skipped_and_lists_only_unobserved_owed_roles(self):
        import ce_orca_maintenance as om
        # Partial inventory read: Director proved back, os lead unobserved and inventory incomplete.
        summary = {
            'ok': False,
            'roles': {'ok': True, 'items': [
                {'label': 'Director', 'status': 'back', 'code': 'resumed', 'fenced': True, 'associated': True},
            ], 'errors': []},
            'analysts': {'ok': True, 'items': [], 'errors': []},
            'coordinators': {'ok': False, 'items': [], 'errors': ['terminal_list_incomplete']},
        }
        text = om.format_owner_restart_result(
            summary, action='restart', pre_stop_seats=['Director', 'os lead'],
        )
        self.assertFalse(text.startswith('✅'))
        self.assertNotIn('All ', text)
        self.assertNotIn('all back', text.lower())
        self.assertIn('1 missing', text)
        self.assertIn('1 seat is missing. The dev lead is repairing it.', text)
        self.assertNotIn('not proved back', text)
        self.assertIn('Not every seat could be checked', text)
        self.assertNotIn('terminal_list_incomplete', text)

    def test_c1_reboot_inventory_reports_disconnected_and_unobserved_leads(self):
        import ce_orca_maintenance as om
        # Post-reboot inventory: 1 connected claude (unproved), 5 disconnected claude, 10 disconnected shells.
        summary = {
            'ok': False,
            'roles': {'ok': False, 'items': [
                {'label': 'Director', 'status': 'held', 'code': 'not_running'},
                {'label': 'repo-1 lead', 'status': 'held', 'code': 'disconnected'},
            ], 'errors': []},
            'analysts': {'ok': True, 'items': [], 'errors': []},
            'coordinators': {'ok': True, 'items': [], 'errors': []},
        }
        text = om.format_owner_restart_result(
            summary, action='reboot', pre_stop_seats=['Director', 'repo-1 lead'],
        )
        self.assertFalse(text.startswith('✅'))
        self.assertNotIn('All ', text)
        self.assertNotIn('all back', text.lower())
        self.assertIn('2 missing', text)
        self.assertIn('2 seats are missing. The dev lead is repairing them.', text)
        self.assertNotIn('not proved back', text)


class AnalystLostRunTests(unittest.TestCase):
    def test_retained_run_distinguishes_authoritative_absence_from_an_outage(self):
        import ce_roles_thin as roles

        gone = {'ok': False, 'outage': False, 'code': 'run_not_found',
                '_meta': {'runtimeId': 'rt-now'}}
        cases = (
            (gone, 'run_not_found'),
            (dict(gone, outage=True), 'rebind_native_unavailable'),
            (dict(gone, _meta={'runtimeId': 'rt-old'}), 'rebind_native_unavailable'),
            (dict(gone, code='runtime_timeout'), 'rebind_run_unverified'),
        )
        for reply, expected in cases:
            with self.subTest(reply=reply):
                adapter = Mock()
                adapter.orca.return_value = reply
                with self.assertRaises(roles.RoleProblem) as error:
                    roles.run_source_state(adapter, 'run_analyst', runtime='rt-now', worktree='/lab',
                                           former=[], generation=2)
                self.assertEqual(error.exception.code, expected)
                adapter.orca.assert_called_once_with(
                    'orchestration', 'run-show', '--id', 'run_analyst', '--environment', 'local',
                    write=False, timeout=5,
                )

    def test_boot_report_does_not_offer_session_resume_for_a_missing_run(self):
        import ce_coordinator_launch as launch
        import ce_roles_thin as roles

        record = {
            'workspace_instance_id': 'inst-analyst', 'studied_repo': 'os',
            'task_slug': 'restart-plan', 'terminal': {'handle': 'term_analyst-old'},
            'route': {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'xhigh'},
            'provider_session': '12345678-1234-4123-8123-123456789abc',
        }
        item = {'workspace_instance_id': 'inst-analyst', 'status': 'held', 'code': 'run_not_found'}
        adapter = Mock()
        adapter.call = None
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = Mock(root=root)
        store.foreign.return_value = False
        store.state.return_value = {'mode': 'normal', 'epoch': 1}
        with (patch.object(st, 'boot_id', return_value='boot-now'),
              patch.object(roles.RoleRecords, 'rows', return_value=[]),
              patch.object(resume, '_check_stage_d_fence'),
              patch.object(resume, 'reconcile_manifest_entries', return_value={'ok': True, 'updated': 0}),
              patch.object(launch, 'scan_folder_analyst_records', return_value={'ok': True, 'records': [record]}),
              patch.object(launch, 'relink_restored_analysts', return_value={'ok': False, 'items': [item]}),
              patch('ce_orca_maintenance._seat_recovery_notice', return_value={'state': 'sent'})):
            outcome = resume.resume_boot_owed(
                store, native=adapter, manifest_root=root / 'manifests',
                use_management_lock=False,
            )
        held = outcome['analysts']['items'][0]
        self.assertEqual(held['old_handle'], 'term_analyst-old')
        self.assertEqual(held['code'], 'run_not_found')
        self.assertNotIn('fallback', held)


class Piece3BootAndTimingTests(unittest.TestCase):
    def test_a5_1_ready_recovery_runs_even_when_report_delivery_or_director_run_fails(self):
        """Regression for a5.1: real run()/main() invokes recovery after readiness and returns 0 when recovery runs."""
        ready = Mock()
        service = lambda: {'ActiveState': 'active', 'InvocationID': '1' * 32,
                           'ControlGroup': '/orca-serve.service', 'MainPID': '50'}
        with (patch.object(restart, '_service', service),
              patch.object(restart, '_ready', ready),
              patch.object(restart, '_trigger_ready_recovery', return_value=False) as trigger):
            rc = restart.main()
        self.assertEqual(rc, 0)
        ready.assert_called_once_with('1' * 32)
        trigger.assert_called_once()

    def test_a5_2_unready_manifest_defers_instead_of_noop_or_already_ran(self):
        """Regression for a5.2: captured manifest before ready is persisted defers as manifest_ready_pending."""
        import ce_roles_thin as rt

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.root.mkdir(parents=True, mode=0o700)
            state_box = {'mode': 'normal', 'epoch': 1, 'boot_resume': {'boot_id': 'boot-now', 'completed': True}}
            store.foreign = lambda: False
            store.state = lambda: dict(state_box)
            manifests = root / 'admin/orca-resume'
            intent = {
                'id': 'win-122200000010', 'operation': 'op-10', 'authorization': {'epoch': 1},
                'store_instance': 'inst-1', 'old_runtime': 'rt-old',
                'live_handles': ['term_dir-old'], 'processes': {'50': 1}, 'final_read': {'complete': True},
            }
            with (patch.object(resume, '_directory', side_effect=lambda p, **kw: os.open(p, os.O_RDONLY | os.O_DIRECTORY)),
                  patch.object(resume, '_OWNER_UID', os.getuid())):
                resume.capture({'id': 'win-122200000010'}, intent, root=manifests)
                with (patch.object(st, 'boot_id', return_value='boot-now'),
                      patch.object(rt.RoleRecords, 'rows', return_value=[]),
                      patch.object(resume, '_check_boot_effect_fence', return_value=1)):
                    out = resume.resume_boot_owed(
                        store, manifest_root=manifests, use_management_lock=False,
                    )
            self.assertEqual(out['status'], 'deferred')
            self.assertEqual(out.get('reason'), 'manifest_ready_pending')

    def test_a5_3_and_a5_4_ready_manifest_bypasses_finished_receipt_and_recovers_same_boot_director(self):
        """Regression for a5.3 & a5.4: finished boot receipt + ready same-boot manifest recovers captured Director."""
        import ce_roles_thin as rt

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.root.mkdir(parents=True, mode=0o700)
            state_box = {'mode': 'normal', 'epoch': 1, 'boot_resume': {'boot_id': 'boot-now', 'completed': True}}
            store.foreign = lambda: False
            store.state = lambda: dict(state_box)
            store.update_state = lambda fn: fn(state_box)
            manifests = root / 'admin/orca-resume'
            intent = {
                'id': 'win-122200000011', 'operation': 'op-11', 'authorization': {'epoch': 1},
                'store_instance': 'inst-1', 'old_runtime': 'rt-old',
                'live_handles': ['term_dir-old'], 'processes': {'50': 1}, 'final_read': {'complete': True},
            }
            dir_row = {
                'role': 'director', 'project': 'os', 'state': 'running',
                'boot_id': 'boot-now', 'orca_runtime': 'rt-old', 'terminal': 'term_dir-old',
                'worktree': '/home/j3w1/worktrees/os/director',
            }
            recovered_calls = []

            def fake_recover(s, adapter, **kw):
                recovered_calls.append(kw)
                return {'ok': True, 'items': [{
                    'role': 'director', 'project': 'os', 'status': 'back',
                    'associated': True, 'fenced': True, 'code': 'fenced_in_place', 'handle': 'term_dir-new',
                }]}

            with (patch.object(resume, '_directory', side_effect=lambda p, **kw: os.open(p, os.O_RDONLY | os.O_DIRECTORY)),
                  patch.object(resume, '_OWNER_UID', os.getuid())):
                mid = resume.capture({'id': 'win-122200000011'}, intent, root=manifests)
                saved = resume.load(mid, root=manifests)
                saved['ready'] = 'rt-new'
                resume.save(saved, root=manifests)
                adapter = Mock()
                with (patch.object(st, 'boot_id', return_value='boot-now'),
                      patch.object(rt.RoleRecords, 'rows', return_value=[dir_row]),
                      patch.object(rt.RoleRecords, 'get', return_value=dict(dir_row, terminal='term_dir-new', orca_runtime='rt-new')),
                      patch.object(resume, '_check_boot_effect_fence', return_value=1),
                      patch.object(rt, 'recover_standing_roles', side_effect=fake_recover),
                      patch('ce_coordinator_launch.scan_folder_analyst_records', return_value={'ok': True, 'records': [], 'errors': []}),
                      patch('ce_coordinator_launch.relink_restored_analysts', return_value={'ok': True, 'items': [], 'errors': []}),
                      patch.object(resume, 'reconcile_manifest_entries', return_value={'ok': True, 'updated': 1}),
                      patch('ce_orca_maintenance._seat_recovery_notice', return_value={'state': 'sent'})):
                    out = resume.resume_boot_owed(
                        store, native=adapter, manifest_root=manifests,
                        use_management_lock=False,
                    )
            self.assertEqual(out['status'], 'completed')
            self.assertEqual(len(recovered_calls), 1)
            self.assertEqual(recovered_calls[0]['only'], ('director', 'os'))
            self.assertEqual(recovered_calls[0]['expected_runtime'], 'rt-new')
            self.assertFalse(any(s.get('reason') == 'already_current_boot' for s in out['skipped']))

    def test_a5_6_adopt_rebinds_run_via_reassociate_run_and_refuses_when_destination_holds_other_run(self):
        """Regression for a5.6: adopt reuses reassociate_run (never detaching another Run on destination)."""
        import ce_roles_thin as roles

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            wt = root / 'worktrees/os/director'
            wt.mkdir(parents=True)
            store = st.Store(root / 'admin', root / 'anchor')
            store.root.mkdir(parents=True, mode=0o700)
            records = roles.RoleRecords(store)
            session = 'aaaaaaaa-0000-4000-8000-000000000001'
            record = {
                'role': 'director', 'project': 'os', 'state': 'running', 'host': 'local',
                'worktree': str(wt), 'branch': 'orca/ce-director', 'run': 'run_retained',
                'run_generation': 1, 'status_nonce': 'a' * 32, 'terminal': 'term_old-director',
                'incarnation': 'inc-old', 'orca_runtime': 'rt-old', 'boot_id': 'boot-old',
                'provider_session': session, 'requested_provider_session': session,
                'requested_route': {'agent': 'claude', 'model': 'opus', 'effort': 'medium'},
                'effective_route': {'agent': 'claude', 'model': 'opus', 'effort': 'medium'},
                'provider_process': {'pid': 101, 'start_ticks': '10'},
                'session_observation': {'id': session}, 'runtime_history': [],
            }
            saved = [dict(record)]

            def fake_change(role, project, fn):
                row = dict(saved[0])
                fn(row)
                saved[0] = row
                return row

            run_show_calls = [0]

            def fake_orca_adopt(*words, **kw):
                if words[:2] == ('terminal', 'show'):
                    return {'ok': True, '_meta': {'runtimeId': 'rt-new'}, 'result': {'terminal': {
                        'handle': 'term_new-director', 'incarnationId': 'inc-new', 'tabId': 't1', 'leafId': 'l1',
                        'executionHostId': 'local', 'worktreePath': str(wt),
                    }}}
                run_show_calls[0] += 1
                if run_show_calls[0] > 1:
                    return {'ok': False, 'code': 'orca_unavailable'}
                return {'ok': True, '_meta': {'runtimeId': 'rt-new'}, 'result': {'run': {
                    'id': 'run_retained', 'coordinator_handle': 'term_old-director',
                    'consumer_generation': 1, 'legacy': 0,
                }}}

            adapter = Mock()
            adapter.orca.side_effect = fake_orca_adopt

            # Case 1: reassociate_run succeeds -> run_generation updated to 2 with NO redundant post-reassociate run-show
            with (patch.object(roles, '_adoption_caller',
                               return_value=({'tty': 42}, {'ORCA_TERMINAL_HANDLE': 'term_new-director', 'ORCA_PANE_KEY': 't1:l1'})),
                  patch.object(roles, 'placement', return_value={'worktree': str(wt), 'branch': 'orca/ce-director'}),
                  patch.object(roles.os, 'getcwd', return_value=str(wt)),
                  patch.object(roles.st, 'admission_lock', return_value=contextlib.nullcontext()),
                  patch.object(roles.st, 'boot_id', return_value='boot-new'),
                  patch.object(records, 'get_locked', side_effect=lambda *a, **kw: dict(saved[0])),
                  patch.object(records, 'change_locked', side_effect=fake_change),
                  patch.object(roles, 'standing_role_process',
                               return_value={'process': {'pid': 222, 'start_ticks': '550'}}),
                  patch.object(roles, 'reassociate_run', return_value=2) as reassoc):
                updated = roles._adopt_this_tab(records, adapter, 'director', 'os')
            reassoc.assert_called_once()
            self.assertEqual(run_show_calls[0], 1)
            self.assertEqual(updated['run_generation'], 2)

            # Case 2: reassociate_run refuses (e.g. destination holds another Run) -> adopt still succeeds with no run-use
            run_show_calls[0] = 0
            saved[0] = dict(record)
            with (patch.object(roles, '_adoption_caller',
                               return_value=({'tty': 42}, {'ORCA_TERMINAL_HANDLE': 'term_new-director', 'ORCA_PANE_KEY': 't1:l1'})),
                  patch.object(roles, 'placement', return_value={'worktree': str(wt), 'branch': 'orca/ce-director'}),
                  patch.object(roles.os, 'getcwd', return_value=str(wt)),
                  patch.object(roles.st, 'admission_lock', return_value=contextlib.nullcontext()),
                  patch.object(roles.st, 'boot_id', return_value='boot-new'),
                  patch.object(records, 'get_locked', side_effect=lambda *a, **kw: dict(saved[0])),
                  patch.object(records, 'change_locked', side_effect=fake_change),
                  patch.object(roles, 'standing_role_process',
                               return_value={'process': {'pid': 222, 'start_ticks': '550'}}),
                  patch.object(roles, 'reassociate_run', side_effect=roles.RoleProblem('held', 'run_conflict', 'other run'))):
                updated2 = roles._adopt_this_tab(records, adapter, 'director', 'os')
            self.assertEqual(updated2['run_generation'], 1)

    def test_a11_1_and_a11_2_ready_recovery_runs_before_delivery_and_survives_unexpected_error(self):
        """Regression for a11.1 & a11.2: recovery runs immediately after readiness; readiness failure alerts Orca down."""
        order = []
        ready = Mock(side_effect=lambda inv: order.append(('ready', inv)))
        service = lambda: {'ActiveState': 'active', 'InvocationID': '2' * 32,
                           'ControlGroup': '/orca-serve.service', 'MainPID': '50'}
        with (patch.object(restart, '_service', service),
              patch.object(restart, '_ready', ready),
              patch.object(restart, '_trigger_ready_recovery', side_effect=lambda: order.append(('recovery', None)))):
            rc = restart.main()
        self.assertEqual(rc, 0)
        self.assertEqual(order, [('ready', '2' * 32), ('recovery', None)])

        # Readiness failure notifies Orca down at once and exits 1 without calling recovery.
        order.clear()
        down = Mock()
        with (patch.object(restart, '_service', service),
              patch.object(restart, '_ready', side_effect=ValueError('not ready')),
              patch.object(restart, '_notify_orca_down', down),
              patch.object(restart, '_trigger_ready_recovery', side_effect=lambda: order.append('recovery'))):
            rc_err = restart.main()
        self.assertEqual(rc_err, 1)
        self.assertEqual(order, [])
        down.assert_called_once()

    def test_a11_3_and_a11_4_corrupt_manifest_defers_and_proof_only_does_not_skip_new_window(self):
        """Regression for a11.3 & a11.4: corrupt manifest defers; proof-only receipt does not skip new ready window."""
        import ce_roles_thin as rt

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor')
            store.root.mkdir(parents=True, mode=0o700)
            state_box = {'mode': 'normal', 'epoch': 1, 'boot_resume': {'boot_id': 'boot-now', 'completed': True}}
            store.foreign = lambda: False
            store.state = lambda: dict(state_box)
            manifests = root / 'admin/orca-resume'

            # a11.3: corrupt/unreadable manifest with finished boot receipt defers, never already_ran
            with (patch.object(st, 'boot_id', return_value='boot-now'),
                  patch.object(rt.RoleRecords, 'rows', return_value=[]),
                  patch.object(resume, '_manifests', side_effect=ValueError('corrupt manifest')),
                  patch.object(resume, '_check_boot_effect_fence', return_value=1)):
                out = resume.resume_boot_owed(
                    store, manifest_root=manifests, use_management_lock=False,
                )
            self.assertEqual(out['status'], 'deferred')
            self.assertEqual(out.get('reason'), 'manifest_unavailable')

            # a11.4 & a13.1: proof-only pending receipt carrying SAME Director + new ready held manifest does NOT skip
            state_box['boot_resume'] = {
                'boot_id': 'boot-now', 'completed': False, 'pending_full_recovery': False,
                'resumed': [], 'owed': [{'role': 'director', 'project': 'os', 'associated': False,
                                         'capture': 'win-122200000010'}],
            }
            ready_manifest = {
                'id': 'win-122200000014', 'ready': 'rt-new', 'captured_at': 10.0,
                'window': {'old_runtime': 'rt-old'},
                'entries': [{'handle': 'term_dir-old', 'state': 'held', 'kind': 'agent'}],
            }
            dir_row_14 = {
                'role': 'director', 'project': 'os', 'state': 'running',
                'boot_id': 'boot-now', 'orca_runtime': 'rt-old', 'terminal': 'term_dir-old',
                'worktree': '/home/j3w1/worktrees/os/director',
            }
            with (patch.object(st, 'boot_id', return_value='boot-now'),
                  patch.object(rt.RoleRecords, 'rows', return_value=[dir_row_14]),
                  patch.object(rt.RoleRecords, 'get', return_value=dict(dir_row_14, terminal='term_dir-new', orca_runtime='rt-new')),
                  patch.object(resume, '_manifests', return_value=[ready_manifest]),
                  patch.object(resume, '_check_boot_effect_fence', return_value=1),
                  patch.object(rt, 'recover_standing_roles', return_value={'ok': True, 'items': [{
                      'role': 'director', 'project': 'os', 'status': 'back',
                      'associated': True, 'fenced': True, 'code': 'fenced_in_place', 'handle': 'term_dir-new',
                  }]}) as recover_same,
                  patch('ce_coordinator_launch.scan_folder_analyst_records', return_value={'ok': True, 'records': [], 'errors': []}),
                  patch('ce_coordinator_launch.relink_restored_analysts', return_value={'ok': True, 'items': [], 'errors': []}),
                  patch.object(resume, 'reconcile_manifest_entries', return_value={'ok': True, 'updated': 0}),
                  patch('ce_orca_maintenance._seat_recovery_notice', return_value={'state': 'sent'})):
                store.update_state = lambda fn: fn(state_box)
                resume.resume_boot_owed(
                    store, native=Mock(), manifest_root=manifests,
                    use_management_lock=False,
                )
            recover_same.assert_called_once()

            # a15.1: shared window W carrying Director in proof-only receipt + uncarried Lead recovers Lead
            state_box['boot_resume'] = {
                'boot_id': 'boot-now', 'completed': False, 'pending_full_recovery': False,
                'resumed': [], 'owed': [{'role': 'director', 'project': 'os', 'associated': False,
                                         'capture': 'win-122200000014'}],
            }
            shared_manifest = {
                'id': 'win-122200000014', 'ready': 'rt-new', 'captured_at': 10.0,
                'window': {'old_runtime': 'rt-old'},
                'entries': [
                    {'handle': 'term_dir-old', 'state': 'held', 'kind': 'agent'},
                    {'handle': 'term_lead-old', 'state': 'held', 'kind': 'agent'},
                ],
            }
            lead_row_15 = {
                'role': 'lead', 'project': 'pod', 'state': 'running',
                'boot_id': 'boot-now', 'orca_runtime': 'rt-old', 'terminal': 'term_lead-old',
                'worktree': '/home/j3w1/worktrees/pod/lead',
            }
            recovered_shared = []

            def fake_recover_shared(s, adapter, **kw):
                recovered_shared.append(kw['only'])
                return {'ok': True, 'items': [{
                    'role': 'lead', 'project': 'pod', 'status': 'back',
                    'associated': True, 'fenced': True, 'code': 'fenced_in_place', 'handle': 'term_lead-new',
                }]}

            with (patch.object(st, 'boot_id', return_value='boot-now'),
                  patch.object(rt.RoleRecords, 'rows', return_value=[dir_row_14, lead_row_15]),
                  patch.object(rt.RoleRecords, 'get', return_value=dict(lead_row_15, terminal='term_lead-new', orca_runtime='rt-new')),
                  patch.object(resume, '_manifests', return_value=[shared_manifest]),
                  patch.object(resume, '_check_boot_effect_fence', return_value=1),
                  patch.object(rt, 'recover_standing_roles', side_effect=fake_recover_shared),
                  patch('ce_coordinator_launch.scan_folder_analyst_records', return_value={'ok': True, 'records': [], 'errors': []}),
                  patch('ce_coordinator_launch.relink_restored_analysts', return_value={'ok': True, 'items': [], 'errors': []}),
                  patch.object(resume, 'reconcile_manifest_entries', return_value={'ok': True, 'updated': 0}),
                  patch('ce_orca_maintenance._seat_recovery_notice', return_value={'state': 'sent'})):
                store.update_state = lambda fn: fn(state_box)
                resume.resume_boot_owed(
                    store, native=Mock(), manifest_root=manifests,
                    use_management_lock=False,
                )
            self.assertEqual(recovered_shared, [('director', 'os'), ('lead', 'pod')])      # Each is looked at.

            # a13.2: a captured file that cannot be read stops no seat (#1304): its own record brings it back.
            state_box.pop('boot_resume', None)
            manifest_calls = [0]

            def fail_under_lock(root_path):
                manifest_calls[0] += 1
                if manifest_calls[0] >= 2:
                    raise ValueError('corrupt under lock')
                return [ready_manifest]

            with (patch.object(st, 'boot_id', return_value='boot-now'),
                  patch.object(rt.RoleRecords, 'rows', return_value=[dir_row_14]),
                  patch.object(resume, '_manifests', side_effect=fail_under_lock),
                  patch.object(resume, '_check_boot_effect_fence', return_value=1),
                  patch('ce_coordinator_launch.scan_folder_analyst_records', return_value={'ok': True, 'records': [], 'issues': []}),
                  patch('ce_coordinator_launch.recover_restored_coordinators', return_value={'ok': True, 'items': [], 'errors': []}),
                  patch('ce_coordinator_launch.relink_restored_analysts', return_value={'ok': True, 'items': [], 'errors': []}),
                  patch.object(rt, 'recover_standing_roles', return_value={'items': []}) as recovered):
                out_lock = resume.resume_boot_owed(
                    store, native=Mock(), manifest_root=manifests,
                    use_management_lock=False,
                )
            self.assertNotEqual(out_lock['status'], 'deferred')
            self.assertEqual([call.kwargs['only'] for call in recovered.call_args_list], [('director', 'os')])

    def test_a12_1_and_a12_2_adopt_uncertain_readback_and_real_reassociate_process_exit_race(self):
        """Regression for a12.1 & a12.2: no extra run-show after reassociate, distinct uncertain warning, and post-read process exit aborts run-use."""
        import ce_roles_thin as roles

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            wt = root / 'worktrees/os/director'
            wt.mkdir(parents=True)
            store = st.Store(root / 'admin', root / 'anchor')
            store.root.mkdir(parents=True, mode=0o700)
            records = roles.RoleRecords(store)
            session = 'aaaaaaaa-0000-4000-8000-000000000001'
            record = {
                'role': 'director', 'project': 'os', 'state': 'running', 'host': 'local',
                'worktree': str(wt), 'branch': 'orca/ce-director', 'run': 'run_retained',
                'run_generation': 3, 'status_nonce': 'a' * 32, 'terminal': 'term_old-director',
                'incarnation': 'inc-old', 'orca_runtime': 'rt-old', 'boot_id': 'boot-old',
                'provider_session': session, 'requested_provider_session': session,
                'requested_route': {'agent': 'claude', 'model': 'opus', 'effort': 'medium'},
                'effective_route': {'agent': 'claude', 'model': 'opus', 'effort': 'medium'},
                'provider_process': {'pid': 101, 'start_ticks': '10'},
                'session_observation': {'id': session}, 'runtime_history': [],
            }
            saved = [dict(record)]

            def fake_change(role, project, fn):
                row = dict(saved[0])
                fn(row)
                saved[0] = row
                return row

            # a12.1: uncertain post-write readback logs warning without printing stale pre-write run-use hint
            adapter = Mock()
            adapter.orca.side_effect = lambda *words, **kw: (
                {'ok': True, '_meta': {'runtimeId': 'rt-new'}, 'result': {'terminal': {
                    'handle': 'term_new-director', 'incarnationId': 'inc-new', 'tabId': 't1', 'leafId': 'l1',
                    'executionHostId': 'local', 'worktreePath': str(wt),
                }}} if words[:2] == ('terminal', 'show') else
                {'ok': True, '_meta': {'runtimeId': 'rt-new'}, 'result': {'run': {
                    'id': 'run_retained', 'coordinator_handle': 'term_old-director',
                    'consumer_generation': 3, 'legacy': 0,
                }}}
            )
            with (patch.object(roles, '_adoption_caller',
                               return_value=({'tty': 42}, {'ORCA_TERMINAL_HANDLE': 'term_new-director', 'ORCA_PANE_KEY': 't1:l1'})),
                  patch.object(roles, 'placement', return_value={'worktree': str(wt), 'branch': 'orca/ce-director'}),
                  patch.object(roles.os, 'getcwd', return_value=str(wt)),
                  patch.object(roles.st, 'admission_lock', return_value=contextlib.nullcontext()),
                  patch.object(roles.st, 'boot_id', return_value='boot-new'),
                  patch.object(records, 'get_locked', side_effect=lambda *a, **kw: dict(saved[0])),
                  patch.object(records, 'change_locked', side_effect=fake_change),
                  patch.object(roles, 'standing_role_process',
                               return_value={'process': {'pid': 222, 'start_ticks': '550'}}),
                  patch.object(roles, 'reassociate_run',
                               side_effect=roles.RoleProblem('unknown', 'run_use_unverified', 'Run use was sent, but not read back.')),
                  self.assertLogs('ce_roles_thin', level='WARNING') as logs):
                roles._adopt_this_tab(records, adapter, 'director', 'os')
            joined = ' '.join(logs.output)
            self.assertIn('Run use was sent, but not read back.', joined)
            self.assertNotIn('orca orchestration run-use', joined)

            # a12.2: real reassociate_run aborts BEFORE run-use when provider exits during final pre-write state read
            proc_alive = [True]
            state_calls = [0]
            run_use_sent = []

            def fake_state(*a, **kw):
                state_calls[0] += 1
                if state_calls[0] == 2:
                    proc_alive[0] = False  # exits during final pre-write state() read
                return ('term_old-director', 3)

            def fake_orca_race(*words, write=False, **kw):
                if words[:2] == ('orchestration', 'run-use'):
                    run_use_sent.append(words)
                return adapter.orca.side_effect(*words, write=write, **kw)

            race_adapter = Mock()
            race_adapter.orca.side_effect = fake_orca_race
            saved[0] = dict(record)
            with (patch.object(roles, '_adoption_caller',
                               return_value=({'tty': 42}, {'ORCA_TERMINAL_HANDLE': 'term_new-director', 'ORCA_PANE_KEY': 't1:l1'})),
                  patch.object(roles, 'placement', return_value={'worktree': str(wt), 'branch': 'orca/ce-director'}),
                  patch.object(roles.os, 'getcwd', return_value=str(wt)),
                  patch.object(roles.st, 'admission_lock', return_value=contextlib.nullcontext()),
                  patch.object(roles.st, 'boot_id', return_value='boot-new'),
                  patch.object(records, 'get_locked', side_effect=lambda *a, **kw: dict(saved[0])),
                  patch.object(records, 'change_locked', side_effect=fake_change),
                  patch.object(roles, 'standing_role_process',
                               side_effect=lambda *a, **kw: {'process': {'pid': 222, 'start_ticks': '550'}} if proc_alive[0] else None),
                  patch.object(roles, 'run_seat_state', side_effect=fake_state),
                  patch.object(roles, 'run_coordinator_handles', return_value={'term_old-director'})):
                with self.assertRaisesRegex(roles.RoleProblem, 'process changed'):
                    roles._adopt_this_tab(records, race_adapter, 'director', 'os')
            self.assertEqual(run_use_sent, [])

    def test_a12_3_fence_in_place_holds_if_woken_pane_substituted_before_exit(self):
        """Regression for a12.3: if a woken lazy pane is substituted before _fence_pane, hold with zero /exit."""
        import ce_roles_thin as roles

        wt = '/home/j3w1/worktrees/os/lead'
        lazy_pane = {
            'handle': 'term_woken-1', 'connected': False, 'orphaned': False, 'executionHostId': 'local',
            'agentIdentity': 'claude', 'ptyId': None, 'incarnationId': None,
            'tabId': 'tab-1', 'leafId': 'leaf-1', 'verdict': 'exited', 'writable': False,
            'worktreeId': 'ws-1', 'worktreePath': wt,
        }
        woken_pane = dict(lazy_pane, connected=True, ptyId='pty-1', incarnationId='inc-1',
                          writable=True, verdict='running')
        substituted_pane = dict(woken_pane, handle='term_sub-2', tabId='tab-2', leafId='leaf-2',
                                ptyId='pty-2', incarnationId='inc-2')
        record = {
            'role': 'lead', 'project': 'os', 'state': 'running', 'host': 'local',
            'worktree': wt, 'branch': 'orca/ce-lead', 'run': 'run_lead', 'run_generation': 1,
            'status_nonce': 'a' * 32, 'terminal': 'term_old', 'incarnation': 'inc-old',
            'pane_key': 'tab-1:leaf-1',
            'orca_runtime': 'rt-old', 'boot_id': 'boot-old',
            'provider_session': 'aaaaaaaa-0000-4000-8000-000000000001',
            'requested_provider_session': 'aaaaaaaa-0000-4000-8000-000000000001',
            'requested_route': {'agent': 'claude', 'model': 'opus', 'effort': 'medium'},
            'effective_route': {'agent': 'claude', 'model': 'opus', 'effort': 'medium'},
        }
        adapter = Mock()
        records = Mock()
        records.store = Mock()
        with (patch.object(roles, 'settled_standing_role', return_value=True),
              patch.object(roles, 'placement', return_value={'worktree': wt, 'branch': 'orca/ce-lead'}),
              patch.object(roles, 'admitted_route', return_value=record['effective_route']),
              patch.object(roles.st, 'boot_id', return_value='boot-new'),
              patch.object(roles, '_bring_back_session', return_value=record['provider_session']),
              patch.object(roles, '_recovery_listing', return_value=({'terminals': [lazy_pane]}, 'rt-new')),
              patch.object(roles, '_RoleLaunch') as launch_cls,
              patch.object(roles, 'writes_checked', return_value=adapter),
              patch.object(roles, 'live_terminal', return_value=woken_pane),
              patch.object(roles, '_fence_pane') as fence_pane,
              patch('ce_orca_resume.check_no_restored_role_session'),       # Orca's list of agents is readable.
              patch.object(roles, '_reopened_provider', side_effect=AssertionError('unexpected provider check'))):
            for change, replacement in (
                ('layout', substituted_pane),
                ('incarnationId', dict(woken_pane, incarnationId='inc-2')),
                ('ptyId', dict(woken_pane, ptyId='pty-2')),
            ):
                with self.subTest(change=change):
                    fence_pane.return_value = replacement
                    launch_cls.return_value.guard.return_value = contextlib.nullcontext()
                    with self.assertRaisesRegex(roles.RoleProblem, 'woken role pane changed'):
                        roles.fence_in_place_standing_role(records, adapter, record, effect_check=lambda: None)
                    adapter.orca.assert_not_called()


if __name__ == '__main__':
    unittest.main()
