"""#1371: Running Android phone container processes under ce-dev-phone.service do not block role/update/restart /proc scans. Mocked: synthetic /proc."""
import os
import pathlib
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'kit/lib'), str(ROOT / 'tests')]

import support  # noqa: E402,F401  (the suite's guard comes before any kit module)
import ce_admin_fam_pod as fam_pod  # noqa: E402
import ce_coordinator_launch as coord  # noqa: E402
import ce_core as c  # noqa: E402
import ce_roles_thin as roles  # noqa: E402

PHONE_CGROUP = '0::/system.slice/ce-dev-phone.service/libpod-payload-abc123/uid_1000/pid_42\n'
HOST_NS = 'pid:[4026531836]'
PHONE_NS = 'pid:[4026539999]'
SESSION_UUID = '11111111-2222-4333-8444-555555555555'


def _stat_line(pid, comm='android.system', *, state='S', ppid=1, pgrp=10, session=10, tty=0, tpgid=10, ticks='42'):
    fields = [state, str(ppid), str(pgrp), str(session), str(tty), str(tpgid),
              *(['0'] * 11), '1', '0', str(ticks), *(['0'] * 30)]
    return f'{pid} ({comm}) ' + ' '.join(fields) + '\n'


def _write_fake_proc(proc_root, pid, *, comm='android.system', state='S', ppid=1, pgrp=10, session=10,
                     tty=0, tpgid=10, ticks='42', cgroup=PHONE_CGROUP, nspid=None, name_line=None,
                     cmdline=b'android.system.suspend-service\0', cwd='/', exe=None, env=b'PATH=/bin\0',
                     ns_pid=None, create_fd=True):
    p = proc_root / str(pid)
    p.mkdir(parents=True, exist_ok=True)
    (p / 'stat').write_text(_stat_line(pid, comm, state=state, ppid=ppid, pgrp=pgrp, session=session,
                                       tty=tty, tpgid=tpgid, ticks=ticks))
    if cgroup is not None:
        if isinstance(cgroup, bytes):
            (p / 'cgroup').write_bytes(cgroup)
        else:
            (p / 'cgroup').write_text(cgroup)
    if nspid is not None:
        head = name_line if name_line is not None else f'Name:\t{comm}\n'
        body = head + f'NSpid:\t{nspid}\n' if nspid != '' else head
        if isinstance(body, bytes):
            (p / 'status').write_bytes(body)
        else:
            (p / 'status').write_text(body)
    if cmdline is not None:
        (p / 'cmdline').write_bytes(cmdline)
    if cwd is not None:
        link = p / 'cwd'
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to(cwd)
    if exe is not None:
        link = p / 'exe'
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to(exe)
    if env is not None:
        (p / 'environ').write_bytes(env)
    if ns_pid is not None:
        (p / 'ns').mkdir(exist_ok=True)
        link = p / 'ns/pid'
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to(ns_pid)
    if create_fd:
        (p / 'fd').mkdir(exist_ok=True)
    return p


class PhoneContainerProofTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.proc = self.root / 'proc'
        self.proc.mkdir()
        (self.proc / 'self/ns').mkdir(parents=True)
        (self.proc / 'self/ns/pid').symlink_to(HOST_NS)
        self.uid = os.getuid()
        self.enterContext(patch.object(c, 'uidgid', return_value=(self.uid, os.getgid())))

    def test_c1_accepts_proved_phone_container_process_nonroot_and_root_and_exiting(self):
        # Non-root case: ns/pid raises PermissionError (as on real Linux); cgroup + kernel NSpid prove container.
        p = _write_fake_proc(self.proc, 500, nspid='500\t42', ns_pid=PHONE_NS)
        real_readlink = os.readlink

        def deny_ns(target):
            if pathlib.Path(target) == p / 'ns/pid':
                raise PermissionError(13, 'Permission denied', str(target))
            return real_readlink(target)

        with patch.object(os, 'readlink', side_effect=deny_ns):
            self.assertTrue(roles.is_phone_container_process(p, budget=fam_pod.LauncherScan()))

        # Root case: ns/pid is readable and differs from /proc/self/ns/pid.
        self.assertTrue(roles.is_phone_container_process(p, budget=fam_pod.LauncherScan()))

        # UTF-8 process Name in /proc/<pid>/status must not break NSpid parsing.
        p_utf8 = _write_fake_proc(self.proc, 501, nspid='501\t9', name_line='Name:\t安卓进程\n', ns_pid=PHONE_NS)
        self.assertTrue(roles.is_phone_container_process(p_utf8, budget=fam_pod.LauncherScan()))

        # Exiting (Z) phone container process with allow_exiting=True.
        p_dead = _write_fake_proc(self.proc, 502, state='Z', nspid='502\t12', ns_pid=PHONE_NS)
        self.assertFalse(roles.is_phone_container_process(p_dead, budget=fam_pod.LauncherScan(), allow_exiting=False))
        self.assertTrue(roles.is_phone_container_process(p_dead, budget=fam_pod.LauncherScan(), allow_exiting=True))

    def test_c2_refuses_outside_lookalike_same_namespace_and_malformed_inputs(self):
        bad_cgroups = (
            '0::/user.slice/user-1000.slice/session-1.scope\n',
            '0::/system.slice/other.service/libpod-payload-1\n',
            '0::/ce.slice/ce-other.slice/ce-other-session.service/libpod-payload-1\n',
            '0::/system.slice/ce-dev-phone.service\n',
            '0::/system.slice/ce-dev-phone.service/\n',
            '0::/system.slice/ce-dev-phone.service.evil/libpod-payload-1\n',
            '0::/system.slice/ce-dev-phone.service-2/libpod-payload-1\n',
            '0::/user.slice/user-1000.slice/ce-dev-phone.service/libpod-payload-1\n',
            '0::/system.slice/ce-dev-phone.service/../other.service/child\n',
            '0::/system.slice/ce-dev-phone.service/./child\n',
            '0::/system.slice/ce-dev-phone.service//child\n',
            '0::/system.slice/ce-dev-phone.service/bad name\n',
            '1:name=systemd:/system.slice/ce-dev-phone.service/child\n',
            '0::/system.slice/ce-dev-phone.service/child\n1::/other\n',
            b'0::/system.slice/ce-dev-phone.service/child\0extra\n',
            '0::/system.slice/ce-dev-phone.service/' + ('a' * 1100) + '\n',
        )
        for idx, cg in enumerate(bad_cgroups, start=600):
            with self.subTest(cgroup=cg):
                p = _write_fake_proc(self.proc, idx, cgroup=cg, nspid=f'{idx}\t1', ns_pid=PHONE_NS)
                self.assertFalse(roles.is_phone_container_process(p, budget=fam_pod.LauncherScan()))

        # Host PID namespace (single NSpid entry) or bad NSpid lines must refuse even in the right cgroup.
        for idx, status_text in enumerate((
            'Name:\tconmon\nNSpid:\t700\n',
            'Name:\tconmon\n',
            'Name:\tconmon\nNSpid:\t702\t1\nNSpid:\t702\t1\n',
            'Name:\tconmon\nNSpid:\t999\t1\n',
            'Name:\tconmon\nNSpid:\t704\t0\n',
            'Name:\tconmon\nNSpid:\t705\t\u0661\n',
        ), start=700):
            with self.subTest(status=status_text):
                p = _write_fake_proc(self.proc, idx, cgroup=PHONE_CGROUP, nspid=None, ns_pid=PHONE_NS)
                (p / 'status').write_text(status_text)
                self.assertFalse(roles.is_phone_container_process(p, budget=fam_pod.LauncherScan()))

        # Readable ns/pid matching host ns/pid refuses even if NSpid had 2 entries.
        p_same_ns = _write_fake_proc(self.proc, 750, cgroup=PHONE_CGROUP, nspid='750\t1', ns_pid=HOST_NS)
        self.assertFalse(roles.is_phone_container_process(p_same_ns, budget=fam_pod.LauncherScan()))

        # Missing ns/pid when /proc/self/ns/pid exists refuses.
        p_missing_ns = _write_fake_proc(self.proc, 751, cgroup=PHONE_CGROUP, nspid='751\t1', ns_pid=None)
        self.assertFalse(roles.is_phone_container_process(p_missing_ns, budget=fam_pod.LauncherScan()))

    def test_c2_refuses_toctou_mutations_and_propagates_budget_exhaustion(self):
        # 1. Process start_ticks changes before final stat recheck.
        p = _write_fake_proc(self.proc, 800, cgroup=PHONE_CGROUP, nspid='800\t5', ns_pid=PHONE_NS)
        row = roles.process_stat(800, proc=self.proc)
        real_stat = roles.process_stat

        def mutated_stat(pid, **kw):
            res = real_stat(pid, **kw)
            return dict(res, start_ticks='999') if pid == 800 else res

        with patch.object(roles, 'process_stat', side_effect=mutated_stat):
            self.assertFalse(roles.is_phone_container_process(p, row, budget=fam_pod.LauncherScan()))

        # 2. Cgroup changes between first and second read.
        calls = {'cg': 0}
        real_read_text = roles._read_bounded_proc_text

        def flip_cgroup(target, limit, **kw):
            if pathlib.Path(target) == p / 'cgroup':
                calls['cg'] += 1
                if calls['cg'] == 2:
                    return '0::/user.slice/user-1000.slice/session-1.scope\n'
            return real_read_text(target, limit, **kw)

        with patch.object(roles, '_read_bounded_proc_text', side_effect=flip_cgroup):
            self.assertFalse(roles.is_phone_container_process(p, row, budget=fam_pod.LauncherScan()))

        # 3. NSpid changes between first and second status read.
        calls['st'] = 0

        def flip_status(target, limit, **kw):
            if pathlib.Path(target) == p / 'status':
                calls['st'] += 1
                if calls['st'] == 2:
                    return 'Name:\tsh\nNSpid:\t800\n'
            return real_read_text(target, limit, **kw)

        with patch.object(roles, '_read_bounded_proc_text', side_effect=flip_status):
            self.assertFalse(roles.is_phone_container_process(p, row, budget=fam_pod.LauncherScan()))

        # 4. ns/pid changes between first and second read.
        ns_calls = {'n': 0}
        real_readlink = os.readlink

        def flip_ns(target):
            if pathlib.Path(target) == p / 'ns/pid':
                ns_calls['n'] += 1
                return PHONE_NS if ns_calls['n'] == 1 else HOST_NS
            return real_readlink(target)

        with patch.object(os, 'readlink', side_effect=flip_ns):
            self.assertFalse(roles.is_phone_container_process(p, row, budget=fam_pod.LauncherScan()))

        # 5. uid changes before final stat recheck.
        with patch.object(roles, 'process_stat', side_effect=lambda pid, **kw: (
                dict(real_stat(pid, **kw), uid=self.uid + 1) if pid == 800 else real_stat(pid, **kw))):
            self.assertFalse(roles.is_phone_container_process(p, row, budget=fam_pod.LauncherScan()))

        # 6. Budget exhaustion (RoleProblem) must propagate, never be swallowed as False.
        expired = fam_pod.LauncherScan(seconds=0.0, clock=lambda: 100.0)
        with self.assertRaises(roles.RoleProblem):
            roles.is_phone_container_process(p, row, budget=expired)


class AllReadersPhoneExclusionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.proc = self.root / 'proc'
        self.proc.mkdir()
        (self.proc / 'self/ns').mkdir(parents=True)
        (self.proc / 'self/ns/pid').symlink_to(HOST_NS)
        self.worktree = self.root / 'wt'
        self.worktree.mkdir()
        self.uid = os.getuid()
        self.enterContext(patch.object(c, 'uidgid', return_value=(self.uid, os.getgid())))

    def _deny_for(self, blocked_paths):
        real_readlink = os.readlink
        blocked = {pathlib.Path(p) for p in blocked_paths}

        def guarded_readlink(target):
            if pathlib.Path(target) in blocked:
                raise PermissionError(13, 'Permission denied', str(target))
            return real_readlink(target)

        return guarded_readlink

    def test_scan_owner_processes_skips_proved_phone_and_refuses_unproved_unreadable(self):
        # Proved Android phone process (uid=owner, cwd & ns/pid PermissionError) is excluded cleanly.
        phone = _write_fake_proc(self.proc, 900, cgroup=PHONE_CGROUP, nspid='900\t17', ns_pid=PHONE_NS)
        with patch.object(os, 'readlink', side_effect=self._deny_for((phone / 'cwd', phone / 'ns/pid'))):
            for mode in (
                {'worktree': str(self.worktree), 'handle': None},        # standing_role_process (lead/Director)
                {'worktree': str(self.worktree), 'handle': 'term_1'},    # prove_tab_unused (Analyst/restart)
                {'worktree': None, 'handle': None},                      # _prove_session_absent (update/restart)
            ):
                with self.subTest(mode=mode):
                    entries = roles._scan_owner_processes(
                        proc=self.proc, budget=fam_pod.LauncherScan(), session=SESSION_UUID,
                        session_identities=set(), **mode,
                    )
                    self.assertEqual(entries, [])

        # Exiting (Z) phone container process with unreadable threads is skipped too.
        phone_z = _write_fake_proc(self.proc, 901, state='Z', cgroup=PHONE_CGROUP, nspid='901\t18', ns_pid=PHONE_NS)
        with patch.object(os, 'readlink', side_effect=self._deny_for((phone / 'cwd', phone / 'ns/pid', phone_z / 'ns/pid'))), \
                patch.object(roles, '_dead_owner_process_ok', side_effect=PermissionError(13, 'denied')):
            entries = roles._scan_owner_processes(
                proc=self.proc, budget=fam_pod.LauncherScan(), session=SESSION_UUID,
                session_identities=set(), worktree=str(self.worktree),
            )
            self.assertEqual(entries, [])
        (phone_z / 'stat').unlink()
        (phone_z / 'cgroup').unlink()
        (phone_z / 'status').unlink()
        (phone_z / 'cmdline').unlink()
        (phone_z / 'cwd').unlink()
        (phone_z / 'environ').unlink()
        (phone_z / 'ns/pid').unlink()
        (phone_z / 'ns').rmdir()
        (phone_z / 'fd').rmdir()
        phone_z.rmdir()

        # Recorded seat PID is never excluded by the phone helper even if its cgroup/NSpid were forged.
        with patch.object(os, 'readlink', side_effect=self._deny_for((phone / 'cwd', phone / 'ns/pid'))), \
                self.assertRaises(roles.RecordError) as err:
            roles._scan_owner_processes(
                proc=self.proc, budget=fam_pod.LauncherScan(), session=SESSION_UUID,
                session_identities=set(), worktree=str(self.worktree), recorded_pid=900,
            )
        self.assertIn('field=cwd cause=permission_denied', err.exception.census)

        # Unreadable process outside unit, lookalike cgroup, or host PID namespace STILL REFUSES.
        for label, pid, cg, nspid in (
            ('outside unit', 910, '0::/user.slice/user-1000.slice/session-1.scope\n', '910\t1'),
            ('lookalike cgroup', 911, '0::/system.slice/ce-dev-phone.service.evil/child\n', '911\t1'),
            ('same pid ns', 912, PHONE_CGROUP, '912'),
        ):
            with self.subTest(case=label):
                proc_dir = self.root / f'proc_{pid}'
                proc_dir.mkdir()
                (proc_dir / 'self/ns').mkdir(parents=True)
                (proc_dir / 'self/ns/pid').symlink_to(HOST_NS)
                bad = _write_fake_proc(proc_dir, pid, cgroup=cg, nspid=nspid, ns_pid=PHONE_NS)
                with patch.object(os, 'readlink', side_effect=self._deny_for((bad / 'cwd', bad / 'ns/pid'))), \
                        self.assertRaises(roles.RecordError) as err:
                    roles._scan_owner_processes(
                        proc=proc_dir, budget=fam_pod.LauncherScan(), session=SESSION_UUID,
                        session_identities=set(), worktree=str(self.worktree),
                    )
                self.assertIn('field=cwd cause=permission_denied', err.exception.census)

    def test_c3_reopened_provider_and_idle_shell_skip_phone_and_refuse_unproved(self):
        zsh_bin = self.root / 'zsh'
        zsh_bin.touch()
        codex_bin = self.root / 'codex'
        codex_bin.touch()
        pane = {
            'handle': 'term_1', 'tabId': 'tab1', 'leafId': 'leaf1',
            'worktreePath': str(self.worktree), 'agentIdentity': 'codex',
        }
        _write_fake_proc(self.proc, 4000, comm='orca', cgroup='0::/user.slice/user-1000.slice/orca.service\n', nspid='4000')
        # Valid foreground zsh shell in Orca's tree + unreadable foreground phone process.
        _write_fake_proc(
            self.proc, 4010, comm='zsh', ppid=4000, pgrp=4010, session=4010, tty=34816, tpgid=4010,
            cgroup='0::/user.slice/user-1000.slice/orca.service\n', nspid='4010',
            cwd=str(self.worktree), exe=str(zsh_bin),
            env=b'ORCA_TERMINAL_HANDLE=term_1\0ORCA_PANE_KEY=tab1:leaf1\0',
        )
        phone = _write_fake_proc(
            self.proc, 4020, pgrp=4020, session=4020, tty=34816, tpgid=4020,
            cgroup=PHONE_CGROUP, nspid='4020\t3', ns_pid=PHONE_NS,
        )
        with patch.object(roles, 'orca_service_group_before', return_value=(4000, '/user.slice/user-1000.slice/orca.service')), \
                patch.object(os, 'readlink', side_effect=self._deny_for((phone / 'cwd', phone / 'ns/pid'))):
            shell = roles._prove_idle_shell_process(pane, proc=self.proc)
            self.assertEqual(shell['pid'], 4010)

        # Lookalike unreadable foreground process STILL refuses _prove_idle_shell_process.
        bad = _write_fake_proc(
            self.proc, 4021, pgrp=4021, session=4021, tty=34816, tpgid=4021,
            cgroup='0::/system.slice/ce-dev-phone.service.evil/child\n', nspid='4021\t3', ns_pid=PHONE_NS,
        )
        with patch.object(roles, 'orca_service_group_before', return_value=(4000, '/user.slice/user-1000.slice/orca.service')), \
                patch.object(os, 'readlink', side_effect=self._deny_for((phone / 'cwd', phone / 'ns/pid', bad / 'cwd', bad / 'ns/pid'))), \
                self.assertRaises(roles.RoleProblem) as err:
            roles._prove_idle_shell_process(pane, proc=self.proc)
        self.assertEqual(err.exception.code, 'shell_not_idle')

        # Same check for _reopened_provider (codex).
        (bad / 'cwd').unlink()
        for child in list(bad.rglob('*')):
            if child.is_file() or child.is_symlink():
                child.unlink()
        for child in sorted(bad.rglob('*'), reverse=True):
            child.rmdir()
        bad.rmdir()
        _write_fake_proc(
            self.proc, 4010, comm='codex', ppid=4000, pgrp=4010, session=4010, tty=34816, tpgid=4010,
            cgroup='0::/user.slice/user-1000.slice/orca.service\n', nspid='4010',
            cmdline=b'codex\0--no-daemon\0', cwd=str(self.worktree), exe=str(codex_bin),
            env=b'ORCA_TERMINAL_HANDLE=term_1\0ORCA_PANE_KEY=tab1:leaf1\0CE_BROWSER_SCOPE=none\0',
        )
        with patch.object(roles, 'orca_service_group_before', return_value=(4000, '/user.slice/user-1000.slice/orca.service')), \
                patch.object(roles, 'agent_executable', return_value=str(codex_bin)), \
                patch.object(coord, 'codex_runtime_paths', return_value=(codex_bin, codex_bin)), \
                patch.object(os, 'readlink', side_effect=self._deny_for((phone / 'cwd', phone / 'ns/pid'))):
            prov, argv = roles._reopened_provider(pane, role='analyst', proc=self.proc)
            self.assertEqual((prov['pid'], argv), (4010, ['codex', '--no-daemon']))

        # Lookalike unreadable foreground process STILL refuses _reopened_provider.
        bad2 = _write_fake_proc(
            self.proc, 4022, pgrp=4022, session=4022, tty=34816, tpgid=4022,
            cgroup='0::/system.slice/ce-dev-phone.service.evil/child\n', nspid='4022\t3', ns_pid=PHONE_NS,
        )
        with patch.object(roles, 'orca_service_group_before', return_value=(4000, '/user.slice/user-1000.slice/orca.service')), \
                patch.object(roles, 'agent_executable', return_value=str(codex_bin)), \
                patch.object(coord, 'codex_runtime_paths', return_value=(codex_bin, codex_bin)), \
                patch.object(os, 'readlink', side_effect=self._deny_for((phone / 'cwd', phone / 'ns/pid', bad2 / 'cwd', bad2 / 'ns/pid'))), \
                self.assertRaises(roles.RoleProblem):
            roles._reopened_provider(pane, role='analyst', proc=self.proc)

    def test_c3_coordinator_launch_readers_skip_phone_and_refuse_unproved(self):
        # 1. _launcher_alive + _prove_coordinator_session_absent (cmdline PermissionError).
        phone = _write_fake_proc(self.proc, 5000, cgroup=PHONE_CGROUP, nspid='5000\t8', ns_pid=PHONE_NS)
        (phone / 'cmdline').chmod(0o000)
        self.addCleanup(lambda: (phone / 'cmdline').exists() and (phone / 'cmdline').chmod(0o600))
        with patch.object(os, 'readlink', side_effect=self._deny_for((phone / 'ns/pid',))):
            self.assertFalse(coord._launcher_alive('ticket-xyz', proc=self.proc))
            self.assertTrue(coord._prove_coordinator_session_absent(self.worktree, SESSION_UUID, proc=self.proc))

        # Lookalike unreadable cmdline still fails closed (alive=True, absent=False).
        bad = _write_fake_proc(
            self.proc, 5001, cgroup='0::/system.slice/ce-dev-phone.service.evil/child\n',
            nspid='5001\t8', ns_pid=PHONE_NS,
        )
        (bad / 'cmdline').chmod(0o000)
        self.addCleanup(lambda: (bad / 'cmdline').exists() and (bad / 'cmdline').chmod(0o600))
        with patch.object(os, 'readlink', side_effect=self._deny_for((phone / 'ns/pid', bad / 'ns/pid'))):
            self.assertTrue(coord._launcher_alive('ticket-xyz', proc=self.proc))
            self.assertFalse(coord._prove_coordinator_session_absent(self.worktree, SESSION_UUID, proc=self.proc))

        # 2. stopped_analyst_twins (stopped 'T' phone process with cwd PermissionError).
        proc_twins = self.root / 'proc_twins'
        proc_twins.mkdir()
        (proc_twins / 'self/ns').mkdir(parents=True)
        (proc_twins / 'self/ns/pid').symlink_to(HOST_NS)
        phone_t = _write_fake_proc(proc_twins, 5100, state='T', cgroup=PHONE_CGROUP, nspid='5100\t2', ns_pid=PHONE_NS)
        rec = {
            'workspace_id': 'ws-1', 'provider_session': SESSION_UUID,
            'route': {'agent': 'codex', 'model': 'gpt-6.3-astra', 'effort': 'high'},
            'terminal': {'worktreePath': str(self.worktree)},
        }
        pane = {'worktreePath': str(self.worktree), 'worktreeId': 'ws-1', 'handle': 'term_1', 'tabId': 't', 'leafId': 'l'}
        with patch.object(os, 'readlink', side_effect=self._deny_for((phone_t / 'cwd', phone_t / 'ns/pid'))):
            self.assertEqual(coord.stopped_analyst_twins(rec, pane, proc=proc_twins), [])

        bad_t = _write_fake_proc(
            proc_twins, 5101, state='T', cgroup='0::/user.slice/user-1000.slice/session-1.scope\n',
            nspid='5101\t2', ns_pid=PHONE_NS,
        )
        with patch.object(os, 'readlink', side_effect=self._deny_for((phone_t / 'cwd', phone_t / 'ns/pid', bad_t / 'cwd', bad_t / 'ns/pid'))), \
                self.assertRaises(PermissionError):
            coord.stopped_analyst_twins(rec, pane, proc=proc_twins)

        # 3. _analyst_resume_session (exe PermissionError).
        proc_res = self.root / 'proc_resume'
        proc_res.mkdir()
        (proc_res / 'self/ns').mkdir(parents=True)
        (proc_res / 'self/ns/pid').symlink_to(HOST_NS)
        claude_bin = self.root / 'claude'
        claude_bin.touch()
        claude_dir = self.root / 'claude_cfg'
        slug = re.sub(r'[^A-Za-z0-9]', '-', str(self.worktree))
        transcript = claude_dir / 'projects' / slug / f'{SESSION_UUID}.jsonl'
        transcript.parent.mkdir(parents=True)
        transcript.write_text('{"type":"init"}\n')
        phone_r = _write_fake_proc(proc_res, 5200, cgroup=PHONE_CGROUP, nspid='5200\t9', ns_pid=PHONE_NS)
        route = {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'high'}
        fp = {'analysts_root': str(self.worktree), 'project': 'pod', 'task': 'topic'}
        proj = coord.direct_claude_status(str(self.worktree), SESSION_UUID, project='pod', task='topic')[1]
        prior = {'provider_session': SESSION_UUID, 'route': route, 'projection': proj}
        with patch.object(coord, 'PROC', proc_res), \
                patch.object(c, 'env_values', return_value={'CLAUDE_CONFIG_DIR': str(claude_dir)}), \
                patch.object(roles, 'status_path', return_value=self.root / 'missing_status.json'), \
                patch.object(roles, 'read_status_file', side_effect=FileNotFoundError), \
                patch.object(roles, 'agent_executable', return_value=str(claude_bin)), \
                patch('ce_orca_proc.session_file'), \
                patch.object(os, 'readlink', side_effect=self._deny_for((phone_r / 'exe', phone_r / 'ns/pid'))):
            self.assertEqual(coord._analyst_resume_session(prior, fp, route), (SESSION_UUID, proj))

        bad_r = _write_fake_proc(
            proc_res, 5201, cgroup='0::/system.slice/ce-dev-phone.service.evil/child\n',
            nspid='5201\t9', ns_pid=PHONE_NS,
        )
        with patch.object(coord, 'PROC', proc_res), \
                patch.object(c, 'env_values', return_value={'CLAUDE_CONFIG_DIR': str(claude_dir)}), \
                patch.object(roles, 'status_path', return_value=self.root / 'missing_status.json'), \
                patch.object(roles, 'read_status_file', side_effect=FileNotFoundError), \
                patch.object(roles, 'agent_executable', return_value=str(claude_bin)), \
                patch('ce_orca_proc.session_file'), \
                patch.object(os, 'readlink', side_effect=self._deny_for((phone_r / 'exe', phone_r / 'ns/pid', bad_r / 'exe', bad_r / 'ns/pid'))), \
                self.assertRaises(coord.Refused) as err:
            coord._analyst_resume_session(prior, fp, route)
        self.assertEqual(err.exception.code, 'analyst_workspace_invalid')


if __name__ == '__main__':
    unittest.main()
