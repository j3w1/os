"""#421: Hosted unit tests for post-restart seat recovery, empty-tab cleanup, closed plans, Codex proof, and update visibility."""
import support  # noqa: F401

import json
import os
import pathlib
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'kit/lib'), str(ROOT / 'tests')]

import om_admin_store as st  # noqa: E402
import om_coordinator_launch as coord  # noqa: E402
import om_core  # noqa: E402
import om_hermes_broker as broker  # noqa: E402
import om_orca_maintenance as maint  # noqa: E402
import om_orca_restart as restart  # noqa: E402
import om_orca_resume as resume  # noqa: E402
import om_orca_status_prune as saved_panes  # noqa: E402
import om_orca_update as orca_update  # noqa: E402
import om_roles_thin as roles  # noqa: E402
from test_analysts_return_1304 import AnalystDesk  # noqa: E402
from test_seat_report import ANALYST_ROOT, RT1  # noqa: E402
from test_seats_return_1304 import asleep  # noqa: E402


def _make_proc_entry(proc_root: pathlib.Path, pid: int, *, uid: int, ppid: int, start_ticks: str,
                     comm: str, cmdline: bytes, cgroup: str, cwd: str | None = None,
                     pgrp: int | None = None, session: int | None = None):
    p = proc_root / str(pid)
    p.mkdir(parents=True, exist_ok=True)
    pgrp = pid if pgrp is None else pgrp
    session = pid if session is None else session
    fields = ['S', str(ppid), str(pgrp), str(session), '0', '-1'] + ['0'] * 13 + [start_ticks]
    (p / 'stat').write_text(f'{pid} ({comm}) ' + ' '.join(fields) + '\n')
    (p / 'comm').write_text(comm + '\n')
    (p / 'cmdline').write_bytes(cmdline)
    (p / 'cgroup').write_text(cgroup)
    (p / 'environ').write_bytes(b'')
    (p / 'fd').mkdir(exist_ok=True)
    if cwd is not None:
        (p / 'cwd').symlink_to(cwd)
    return p


class ProveTabUnusedPinsTests(unittest.TestCase):
    """c1 / c3: prove_tab_unused skips only pinned user manager / sd-pam / sshd-session; other unreadable processes still refuse."""

    def test_standing_user_manager_allow_owner_accepts_owner_and_refuses_other_uid(self):
        row = {'pid': 730, 'uid': 1055, 'parent': 1, 'start_ticks': '65'}
        with (patch('om_core.uidgid', return_value=(1055, 1055)),
              patch.object(broker.subprocess, 'run',
                           return_value=types.SimpleNamespace(returncode=0, stdout=b'730\n')),
              patch.object(roles, 'process_stat', return_value=row)):
            with patch.object(broker.os, 'geteuid', return_value=1055):
                self.assertIsNone(broker._standing_user_manager(time.monotonic() + 4))
                self.assertEqual(broker._standing_user_manager(time.monotonic() + 4, allow_owner=True),
                                 {'pid': 730, 'start_ticks': '65'})
            with patch.object(broker.os, 'geteuid', return_value=2000):
                self.assertIsNone(broker._standing_user_manager(time.monotonic() + 4, allow_owner=True))

    def test_prove_tab_unused_skips_pinned_user_manager_but_refuses_unpinned_unreadable(self):
        uid = os.getuid()
        pane = {'handle': 'term_unused', 'tabId': 'tab-1', 'leafId': 'leaf-1'}
        with tempfile.TemporaryDirectory() as tmp:
            proc = pathlib.Path(tmp)
            systemd_dir = _make_proc_entry(
                proc, 700, uid=uid, ppid=1, start_ticks='100', comm='systemd',
                cmdline=b'/usr/lib/systemd/systemd\x00--user\x00',
                cgroup=f'0::/user.slice/user-{uid}.slice/user@{uid}.service/init.scope\n',
                cwd='/',
            )
            real_readlink = os.readlink

            def deny_systemd_cwd(path):
                if pathlib.Path(path) == systemd_dir / 'cwd':
                    raise PermissionError(13, 'Permission denied')
                return real_readlink(path)

            with (patch.object(om_core, 'uidgid', return_value=(uid, os.getgid())),
                  patch.object(roles.os, 'readlink', side_effect=deny_systemd_cwd)):
                # Without pin, unreadable systemd cwd MUST refuse.
                with self.assertRaises(roles.RoleProblem) as ctx:
                    roles.prove_tab_unused(pane, None, proc=proc, user_manager=None, ssh_sessions={})
                self.assertEqual(ctx.exception.code, 'tab_process_unverified')

                # With exact pinned user_manager, systemd --user is skipped and tab is proved unused.
                roles.prove_tab_unused(
                    pane, None, proc=proc,
                    user_manager={'pid': 700, 'start_ticks': '100'}, ssh_sessions={},
                )

                # Another unreadable process MUST still refuse even when user_manager is pinned.
                other_dir = _make_proc_entry(
                    proc, 701, uid=uid, ppid=1, start_ticks='101', comm='other',
                    cmdline=b'/usr/bin/python3\x00',
                    cgroup=f'0::/user.slice/user-{uid}.slice/user@{uid}.service/app.slice\n',
                    cwd='/',
                )

                def deny_both(path):
                    if pathlib.Path(path) in (systemd_dir / 'cwd', other_dir / 'cwd'):
                        raise PermissionError(13, 'Permission denied')
                    return real_readlink(path)

                with patch.object(roles.os, 'readlink', side_effect=deny_both):
                    with self.assertRaises(roles.RoleProblem) as ctx2:
                        roles.prove_tab_unused(
                            pane, None, proc=proc,
                            user_manager={'pid': 700, 'start_ticks': '100'}, ssh_sessions={},
                        )
                    self.assertEqual(ctx2.exception.code, 'tab_process_unverified')


class AnalystEmptyTabCleanupTests(AnalystDesk):
    """c1: refused Analyst try closes its own created empty tab; OS-created leftover does not hold as role_tab_unproved."""

    def test_refused_try_closes_created_empty_tab_and_leaves_no_orphan(self):
        self.desk.panes.clear()
        seen_cmd = []

        def failing_create(words):
            seen_cmd.append(words[words.index('--command') + 1])
            # Real same-runtime exited tab: connected=False with non-null incarnationId and ptyId (not asleep()).
            pane = self.desk.pane('term_empty', ANALYST_ROOT, worktreeId=self.rec['workspace_id'],
                                  tabId='tab-empty', leafId='leaf-empty', incarnationId='inc-empty',
                                  ptyId='pty-empty', agentIdentity=None, connected=False)
            return self.desk.reply(terminal=pane)

        self.desk.before[('terminal', 'create')] = failing_create
        with (patch.object(roles, 'prove_tab_unused') as prove_unused,
              patch.object(roles, '_wait_seat_ready')):
            res = coord.relink_restored_analysts(
                native=self.desk, status_root=self.base.path.parent.parent, proc=self.base.proc,
                effect_check=lambda: None,
            )
        self.assertTrue(seen_cmd and seen_cmd[0].startswith('exec '), seen_cmd)
        self.assertEqual(len(res['items']), 1)
        self.assertEqual(res['items'][0]['code'], 'analyst_attempt_pending')
        self.assertNotIn('term_empty', self.desk.panes)
        self.assertIn('term_empty', res['items'][0].get('closed_restored_tabs', []))
        self.assertFalse(self.attempt.exists())
        prove_unused.assert_called()

    def test_failed_terminal_close_keeps_attempt_and_does_not_record_close(self):
        self.desk.panes.clear()

        def failing_create(words):
            pane = self.desk.pane('term_empty', ANALYST_ROOT, worktreeId=self.rec['workspace_id'],
                                  tabId='tab-empty', leafId='leaf-empty', incarnationId='inc-empty',
                                  ptyId='pty-empty', agentIdentity=None, connected=False)
            return self.desk.reply(terminal=pane)

        self.desk.before[('terminal', 'create')] = failing_create
        self.desk.before[('terminal', 'close')] = lambda _words: self.desk.refuse('orca_timeout')
        with (patch.object(roles, 'prove_tab_unused'),
              patch.object(roles, '_wait_seat_ready')):
            res = coord.relink_restored_analysts(
                native=self.desk, status_root=self.base.path.parent.parent, proc=self.base.proc,
                effect_check=lambda: None,
            )
        self.assertEqual(res['items'][0]['code'], 'analyst_attempt_pending')
        self.assertIn('term_empty', self.desk.panes)
        self.assertNotIn('term_empty', res['items'][0].get('closed_restored_tabs', []))
        self.assertTrue(self.attempt.exists())

    def test_operator_close_row_after_terminal_close_counts_as_closed(self):
        self.desk.panes.clear()

        def failing_create(words):
            pane = self.desk.pane('term_empty', ANALYST_ROOT, worktreeId=self.rec['workspace_id'],
                                  tabId='tab-empty', leafId='leaf-empty', incarnationId='inc-empty',
                                  ptyId='pty-empty', agentIdentity=None, connected=False)
            return self.desk.reply(terminal=pane)

        closed_handles = set()

        def close_to_operator_row(words):
            h = words[words.index('--terminal') + 1]
            self.desk.panes.pop(h, None)
            closed_handles.add(h)
            return self.desk.reply(close={})

        def show_with_operator_row(words):
            h = words[words.index('--terminal') + 1]
            if h in closed_handles:
                return self.desk.reply(terminal={
                    'handle': h, 'incarnationId': 'inc-empty', 'orphaned': True,
                    'connected': False, 'writable': False, 'executionHostId': 'local',
                    'exitCause': {'kind': 'operator_close'},
                })
            pane = self.desk.panes.get(h)
            return self.desk.reply(terminal=pane) if pane is not None else self.desk.refuse('terminal_handle_stale')

        self.desk.before[('terminal', 'create')] = failing_create
        self.desk.before[('terminal', 'close')] = close_to_operator_row
        self.desk.before[('terminal', 'show')] = show_with_operator_row
        with (patch.object(roles, 'prove_tab_unused'),
              patch.object(roles, '_wait_seat_ready')):
            res = coord.relink_restored_analysts(
                native=self.desk, status_root=self.base.path.parent.parent, proc=self.base.proc,
                effect_check=lambda: None,
            )
        self.assertEqual(res['items'][0]['code'], 'analyst_attempt_pending')
        self.assertIn('term_empty', res['items'][0].get('closed_restored_tabs', []))
        self.assertFalse(self.attempt.exists())

    def test_recorded_os_created_empty_tab_closed_on_next_pass_while_unknown_tab_still_holds(self):
        self.desk.panes.clear()
        pane = self.desk.pane('term_prevempty', ANALYST_ROOT, worktreeId=self.rec['workspace_id'],
                              tabId='tab-prev', leafId='leaf-prev', incarnationId='inc-prev',
                              ptyId='pty-prev', agentIdentity=None, title='Analyst │ opus/high')
        asleep(pane)
        attempt_doc = {
            'kind': 'fence_in_place', 'stage': 'launching', 'ticket': 'a' * 32,
            'prior': st.digest(self.rec), 'terminal': None,
            'created_terminal': {'handle': 'term_prevempty', 'tabId': 'tab-prev', 'leafId': 'leaf-prev'},
            'runtime': self.desk.runtime, 'boot_id': RT1, 'former': [],
        }
        self.attempt.write_text(json.dumps(attempt_doc))
        self.attempt.chmod(0o600)
        with (patch.object(coord, '_launcher_alive', return_value=False),
              patch.object(roles, 'prove_tab_unused'),
              patch.object(roles, '_wait_seat_ready')):
            res = coord.relink_restored_analysts(
                native=self.desk, status_root=self.base.path.parent.parent, proc=self.base.proc,
                effect_check=lambda: None,
            )
        self.assertEqual(res['items'][0]['status'], 'back', res['items'][0])
        self.assertIn('term_prevempty', res['items'][0].get('closed_restored_tabs', []))
        self.assertNotIn('term_prevempty', self.desk.panes)

    def test_unknown_empty_tab_with_analyst_title_still_holds_as_role_tab_unproved(self):
        self.desk.panes.clear()
        self.desk.pane('term_stranger', ANALYST_ROOT, worktreeId=self.rec['workspace_id'],
                       tabId='tab-stranger', leafId='leaf-stranger', incarnationId='inc-stranger',
                       ptyId='pty-stranger', agentIdentity=None, connected=False,
                       title='Analyst │ opus/high')
        with patch.object(roles, 'prove_tab_unused'):
            res = coord.relink_restored_analysts(
                native=self.desk, status_root=self.base.path.parent.parent, proc=self.base.proc,
                effect_check=lambda: None,
            )
        self.assertEqual(res['items'][0]['status'], 'held')
        self.assertEqual(res['items'][0]['code'], 'role_tab_unproved')
        self.assertIn('term_stranger', self.desk.panes)


class FinishedAnalystPlanDeadlineTests(AnalystDesk):
    """c2: Finished Analyst plans are skipped even when recovery has hit its deadline; unreadable stays held."""

    def test_closed_analyst_plan_skipped_after_deadline_while_open_hits_time_limit(self):
        with (patch.object(coord, 'analyst_plan_closed', return_value=True),
              patch.object(coord, '_recover_analyst') as recover):
            res = coord.relink_restored_analysts(
                native=self.desk, status_root=self.base.path.parent.parent, proc=self.base.proc,
                effect_check=lambda: None, deadline=0.0,
            )
        recover.assert_not_called()
        self.assertTrue(res['ok'])
        self.assertEqual(res['items'][0]['status'], 'skipped')
        self.assertEqual(res['items'][0]['code'], 'analyst_seat_closed')

        # Unreadable / open plan is NOT skipped and stays held.
        with (patch.object(coord, 'analyst_plan_closed', return_value=False),
              patch.object(coord, '_verify_persisted_folder_objective_binding',
                           side_effect=coord.Refused('analyst_pod_open_failed'))):
            res2 = coord.relink_restored_analysts(
                native=self.desk, status_root=self.base.path.parent.parent, proc=self.base.proc,
                effect_check=lambda: None, deadline=0.0,
            )
        self.assertFalse(res2['ok'])
        self.assertEqual(res2['items'][0]['status'], 'held')
        self.assertEqual(res2['items'][0]['code'], 'recovery_time_limit')


class CodexCoordinatorSavedSessionTests(unittest.TestCase):
    """c3: Codex coordinator session lookup uses Orca saved panes + retained session file, and holds on ambiguity."""

    def test_saved_codex_sessions_requires_retained_file_and_detects_multiple(self):
        s1 = '11111111-1111-7111-8111-111111111111'
        s2 = '22222222-2222-7222-8222-222222222222'
        route = {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'high'}
        tab1 = {'tabId': 't1', 'leafId': 'l1'}
        tab2 = {'tabId': 't2', 'leafId': 'l2'}
        convs = {'t1:l1': s1, 't2:l2': s2}

        with (patch.object(saved_panes, 'owner_saved_panes', return_value={'conversations': convs}),
              patch.object(roles, '_retained_session_file', side_effect=lambda s, *_: f'/rollout/{s}.jsonl' if s == s1 else None)):
            # Only s1 has a retained session file for this worktree.
            found = coord._saved_codex_coordinator_sessions('/wt/os/issue-421', route, [tab1, tab2])
            self.assertEqual(found, {s1})

        with (patch.object(saved_panes, 'owner_saved_panes', return_value={'conversations': convs}),
              patch.object(roles, '_retained_session_file', return_value='/rollout/ok.jsonl')):
            # Two valid candidates are both returned so the caller holds as ambiguous.
            found = coord._saved_codex_coordinator_sessions('/wt/os/issue-421', route, [tab1, tab2])
            self.assertEqual(found, {s1, s2})

        # Non-codex routes return empty set.
        self.assertEqual(
            coord._saved_codex_coordinator_sessions('/wt/os/issue-421', {'agent': 'claude'}, [tab1]),
            set(),
        )


class UpdateVisibilityAndStoppedRecoveryTests(unittest.TestCase):
    """c4: Update plainly reports running seat recovery; stopped recovery does not stay failed."""

    def test_restart_report_service_template_marks_sigterm_as_success(self):
        unit = (ROOT / 'kit/templates/om-orca-restart-report.service').read_text()
        self.assertIn('SuccessExitStatus=SIGTERM', unit)

    def test_restart_main_exits_zero_and_clears_running_on_sigterm(self):
        cleared = []

        def fake_run(on_ready=None):
            raise restart._RecoveryStopped()

        with (patch.object(restart, 'run', side_effect=fake_run),
              patch.object(restart, '_clear_running_state', side_effect=lambda: cleared.append(True))):
            rc = restart.main()
        self.assertEqual(rc, 0)
        self.assertEqual(cleared, [True])

    def test_management_lock_busy_reports_seat_recovery_running_plainly(self):
        with (patch.object(orca_update, 'lock', side_effect=om_core.LockBusy('Another operation holds /run/lock')),
              patch.object(orca_update, '_recovery_running_detail',
                           return_value='om-orca-restart-report.service: recovery running (try 1/10, 5 back, 2 owed, 1m elapsed)')):
            with self.assertRaises(om_core.LockBusy) as ctx:
                with orca_update.management():
                    pass
        self.assertIn('Seat recovery is still running', str(ctx.exception))
        self.assertIn('om-orca-restart-report.service', str(ctx.exception))

    def test_management_does_not_rewrite_inner_lock_busy(self):
        import contextlib

        with (patch.object(orca_update, 'lock', return_value=contextlib.nullcontext()),
              patch.object(orca_update, '_recovery_running_detail',
                           return_value='om-orca-restart-report.service: recovery running (try 1/10)')):
            with self.assertRaises(om_core.LockBusy) as ctx:
                with orca_update.management():
                    raise om_core.LockBusy('Another operation holds /run/other.lock')
        self.assertEqual(str(ctx.exception), 'Another operation holds /run/other.lock')


class ManualTabsAndClaudePromptReportTests(unittest.TestCase):
    """Unrecovered manual_resume tab naming and Claude summary prompt wording in recovery report."""

    def test_capture_records_title_and_worktree_and_report_names_manual_and_claude_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            m_root = pathlib.Path(tmp) / 'orca-resume'
            m_root.mkdir(mode=0o700)
            window = {'id': 'win-abcdef123456', 'digest': 'sha256:' + '0' * 64}
            intent = {
                'id': 'win-abcdef123456', 'operation': 'restart', 'old_runtime': 'rt-1',
                'live_handles': ['term_other_dir'], 'final_read': {'complete': True},
            }
            meta = {
                'term_other_dir': {
                    'title': 'Other Director │ opus/med',
                    'worktree': '/home/example/worktrees/other-repo/director',
                }
            }
            def open_dir(path, **_kw):
                return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)

            with (patch.object(resume, '_OWNER_UID', os.getuid()),
                  patch.object(resume, '_directory', side_effect=open_dir)):
                resume.capture(window, intent, root=m_root, terminal_meta=meta)
                loaded = resume.load('win-abcdef123456', root=m_root)
            entry = loaded['entries'][0]
            self.assertEqual(entry['title'], 'Other Director │ opus/med')
            self.assertEqual(entry['worktree'], '/home/example/worktrees/other-repo/director')

        summary = {
            'roles': {'items': [{
                'label': 'os lead', 'status': 'held', 'code': 'rebind_session_unavailable',
                'message': 'The provider has not confirmed its requested conversation.',
            }]},
            'analysts': {'items': []},
            'coordinators': {'items': []},
            'manual_tabs': [{
                'handle': 'term_other_dir', 'title': 'Other Director │ opus/med',
                'worktree': '/home/example/worktrees/other-repo/director',
            }],
        }
        text = maint.format_seat_recovery_report(summary)
        self.assertIn('Waits for an answer in its tab.', text)
        self.assertIn('MANUAL Other Director │ opus/med (/home/example/worktrees/other-repo/director, term_other_dir)', text)
        manual_only = maint.format_seat_recovery_report({'manual_tabs': summary['manual_tabs']})
        self.assertIn('0 managed seats; manual tabs listed below.', manual_only)


if __name__ == '__main__':
    unittest.main()
