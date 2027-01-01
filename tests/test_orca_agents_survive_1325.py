"""Mocked regression tests for #1325 Step 1 (Agents keep running through an Orca update).

All tests in this module are mocked (synthetic /proc, synthetic cgroups, synthetic systemd facts,
and synthetic Orca daemon/profile files). They do not touch the host's live Orca service.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import support

import om_admin_fam_pod as fam
import om_core
import om_orca
import om_orca_proc as op
import om_orca_update as u
import om_orca_window as w
import om_policy as pol
import om_retention as ret
import om_roles_thin as roles

CG = '/om.slice/om-workloads.slice/orca-serve.service'


def _write_proc(proc: pathlib.Path, pid: int, *, parent: int = 1, ticks: int = 100,
                cgroup: str | None = CG, fds: dict[int, pathlib.Path] | None = None,
                environ: bytes = b'', cmdline: bytes = b'') -> pathlib.Path:
    p = proc / str(pid)
    p.mkdir(parents=True, exist_ok=True)
    fields = ['S', str(parent)] + ['0'] * 17 + [str(ticks), '0']
    (p / 'stat').write_text(f'{pid} (proc-{pid}) ' + ' '.join(fields) + '\n')
    if cgroup is not None:
        (p / 'cgroup').write_text(f'0::{cgroup}\n')
    fd_dir = p / 'fd'
    fd_dir.mkdir(exist_ok=True)
    for num, target in (fds or {}).items():
        (fd_dir / str(num)).symlink_to(target)
    (p / 'environ').write_bytes(environ)
    (p / 'cmdline').write_bytes(cmdline)
    return p


class ServiceGroupHelperTests(unittest.TestCase):
    """Exact ControlGroup matching for surviving agents (fail-closed on child, outside, unreadable)."""

    def test_in_orca_service_group_exact_match_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = pathlib.Path(tmp) / 'proc'
            _write_proc(proc, 101, cgroup=CG)
            _write_proc(proc, 102, cgroup=CG + '/child')
            _write_proc(proc, 103, cgroup='/user.slice/session-1.scope')
            _write_proc(proc, 104, cgroup=CG + '2')
            _write_proc(proc, 105, cgroup=None)
            (proc / '105' / 'cgroup').write_text(f'1::{CG}\n')
            _write_proc(proc, 106, cgroup=CG)

            self.assertTrue(op.in_orca_service_group(101, CG, proc=proc))
            self.assertFalse(op.in_orca_service_group(102, CG, proc=proc), 'child cgroup must be refused')
            self.assertFalse(op.in_orca_service_group(103, CG, proc=proc), 'outside same-user cgroup must be refused')
            self.assertFalse(op.in_orca_service_group(104, CG, proc=proc), 'prefix collision must be refused')
            self.assertFalse(op.in_orca_service_group(105, CG, proc=proc), 'non-v2 hierarchy must be refused')
            self.assertFalse(op.in_orca_service_group(999, CG, proc=proc), 'missing pid must be refused')
            self.assertFalse(op.in_orca_service_group(101, '', proc=proc), 'empty cgroup must be refused')

            original = pathlib.Path.read_text

            def deny(path, *args, **kwargs):
                if path == proc / '106' / 'cgroup':
                    raise PermissionError('unreadable cgroup')
                return original(path, *args, **kwargs)

            with patch.object(pathlib.Path, 'read_text', deny):
                self.assertFalse(op.in_orca_service_group(106, CG, proc=proc), 'unreadable cgroup must be refused')

    def test_orca_service_group_requires_active_main_and_absolute_cgroup(self):
        with patch.object(op, '_service', return_value={
            'ActiveState': 'active', 'MainPID': '500', 'ControlGroup': CG, 'KillMode': 'process',
        }):
            self.assertEqual(op.orca_service_group(), (500, CG))
        seen = {}
        def cap_service(**kw):
            seen.update(kw)
            return {'ActiveState': 'active', 'MainPID': '500', 'ControlGroup': CG, 'KillMode': 'process'}
        with patch.object(op, '_service', side_effect=cap_service):
            self.assertEqual(op.orca_service_group(time.monotonic() + 2.0), (500, CG))
            self.assertEqual(seen.get('stdin'), subprocess.DEVNULL)
            self.assertTrue(0 < seen.get('timeout', 0) <= 5.0)
            self.assertIsNone(op.orca_service_group(time.monotonic() - 1.0))
        for bad in (
            {'ActiveState': 'inactive', 'MainPID': '0', 'ControlGroup': CG},
            {'ActiveState': 'active', 'MainPID': '1', 'ControlGroup': CG},
            {'ActiveState': 'active', 'MainPID': '500', 'ControlGroup': ''},
            {'ActiveState': 'active', 'MainPID': '500', 'ControlGroup': 'relative/path'},
            {},
        ):
            with self.subTest(bad=bad), patch.object(op, '_service', return_value=bad):
                self.assertIsNone(op.orca_service_group())


class OpenDatabaseHoldersTests(unittest.TestCase):
    """Step 1.1 simpler stop proof: who has profile-state.db (-wal/-shm) open?"""

    def test_harmless_leftover_is_allowed_and_db_holders_are_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            proc = base / 'proc'
            db = base / 'profile-state.db'
            wal = base / 'profile-state.db-wal'
            other = base / 'unrelated.log'
            for p in (db, wal, other):
                p.write_text('data')
            _write_proc(proc, 200, fds={3: other})
            self.assertEqual(op.open_database_holders([db, wal], proc=proc), set())

            _write_proc(proc, 201, fds={4: db}, cmdline=b'/opt/lab/orcad-server.js\0serve\0')
            self.assertEqual(op.open_database_holders([db, wal], proc=proc), {201})

            _write_proc(proc, 202, fds={5: wal})
            self.assertEqual(op.open_database_holders([db, wal], proc=proc), {201, 202})

    def test_unreadable_process_counts_as_holding_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            proc = base / 'proc'
            db = base / 'profile-state.db'
            db.write_text('data')
            _write_proc(proc, 300)
            original = os.scandir

            def deny(path, *args, **kwargs):
                if pathlib.Path(path) == proc / '300' / 'fd':
                    raise PermissionError('cannot inspect fd')
                return original(path, *args, **kwargs)

            with patch.object(os, 'scandir', deny):
                with self.assertRaises(op.Unknown):
                    op.open_database_holders([db], proc=proc)

    def test_symlink_target_is_refused_as_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            proc = base / 'proc'
            proc.mkdir()
            real = base / 'real.db'
            real.write_text('data')
            link = base / 'profile-state.db'
            link.symlink_to(real)
            with self.assertRaises(op.Unknown):
                op.open_database_holders([link], proc=proc)


class KillModeProcessStopProofTests(unittest.TestCase):
    """om_orca_window and om_orca_update stop proofs under KillMode=process vs KillMode=mixed."""

    def test_window_service_state_and_ended_allow_survivors_under_killmode_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            proc = base / 'proc'
            cg_root = base / 'cgroup'
            cg_dir = cg_root / CG.lstrip('/')
            cg_dir.mkdir(parents=True)
            # Surviving agent PID 700 stays in cgroup; old MainPID 500 is gone.
            _write_proc(proc, 700, parent=1, ticks=555, cgroup=CG)
            (cg_dir / 'cgroup.procs').write_text('700\n')
            down_facts = {'ActiveState': 'inactive', 'MainPID': '0', 'InvocationID': '',
                          'ControlGroup': CG, 'KillMode': 'process'}

            real_start = support.PROC_SEAMS['_start']
            with patch.object(w, 'CGROUP', cg_root), patch.object(w, 'PROC', proc), \
                    patch.object(op, 'PROC', proc), patch.object(w, '_service', return_value=down_facts), \
                    patch.object(w, '_start', side_effect=lambda pid: real_start(pid, proc=proc)), \
                    patch.object(op, 'database_open', return_value=False):
                self.assertEqual(w.service_state()[0], 'down')
                handle = {
                    'id': 'win-1', 'invocation': 'inv-old', 'control_group': CG,
                    'kill_mode': 'process', 'main_pid': '500', 'main_start': 100,
                    'processes': {'500': 100, '700': 555},
                }
                self.assertTrue(w.ended(handle))

                # If old MainPID 500 is still alive with the same start time, ended() is False.
                _write_proc(proc, 500, parent=1, ticks=100, cgroup=CG)
                self.assertFalse(w.ended(handle))

            # If database is still open (or unreadable -> True), both service_state and ended refuse.
            with patch.object(w, 'CGROUP', cg_root), patch.object(w, 'PROC', proc), \
                    patch.object(op, 'PROC', proc), patch.object(w, '_service', return_value=down_facts), \
                    patch.object(w, '_start', side_effect=lambda pid: real_start(pid, proc=proc)), \
                    patch.object(op, 'database_open', return_value=True):
                with self.assertRaises(ValueError):
                    w.service_state()
                self.assertFalse(w.ended({
                    'id': 'win-1', 'invocation': 'inv-old', 'control_group': CG,
                    'kill_mode': 'process', 'main_pid': '500', 'main_start': 100,
                    'processes': {'500': 100, '700': 555},
                }))

    def test_window_ended_under_killmode_process_accepts_new_invocation_with_older_survivors(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            proc = base / 'proc'
            _write_proc(proc, 700, parent=1, ticks=555, cgroup=CG)
            _write_proc(proc, 800, parent=1, ticks=900, cgroup=CG)
            up_facts = {'ActiveState': 'active', 'MainPID': '800', 'InvocationID': 'inv-new',
                        'ControlGroup': CG, 'KillMode': 'process'}
            handle = {
                'id': 'win-2', 'invocation': 'inv-old', 'control_group': CG,
                'kill_mode': 'process', 'main_pid': '500', 'main_start': 100,
                'processes': {'500': 100, '700': 555},
            }
            real_start = support.PROC_SEAMS['_start']
            with patch.object(w, 'PROC', proc), patch.object(op, 'PROC', proc), \
                    patch.object(w, '_start', side_effect=lambda pid: real_start(pid, proc=proc)), \
                    patch.object(w, '_service', return_value=up_facts):
                self.assertTrue(w.ended(handle))

    def test_update_stopped_and_reset_failed_allow_survivors_when_db_closed(self):
        states = iter([
            {'ActiveState': 'failed', 'MainPID': '0', 'InvocationID': 'x', 'ControlGroup': CG, 'KillMode': 'process'},
            {'ActiveState': 'failed', 'MainPID': '0', 'InvocationID': 'x', 'ControlGroup': CG, 'KillMode': 'process'},
            {'ActiveState': 'inactive', 'MainPID': '0', 'InvocationID': 'x', 'ControlGroup': CG, 'KillMode': 'process'},
        ])
        calls = []
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(w, 'ROOT', pathlib.Path(tmp) / 'orca-windows'), \
                patch.object(u, 'checked_command', side_effect=lambda argv, **kw: calls.append(argv)), \
                patch.object(u, 'service', side_effect=lambda: next(states)), \
                patch.object(w, 'cgroup_pids', return_value={700}), \
                patch.object(op, 'database_open', return_value=False):
            u.stop()
        self.assertEqual(calls, [['systemctl', 'stop', 'orca-serve.service'],
                                 ['systemctl', 'reset-failed', 'orca-serve.service']])

        # When database is held open (or unreadable), stopped() refuses.
        with patch.object(u, 'service', return_value={
            'ActiveState': 'inactive', 'MainPID': '0', 'InvocationID': 'x', 'ControlGroup': CG, 'KillMode': 'process',
        }), patch.object(op, 'database_open', return_value=True):
            with self.assertRaisesRegex(ValueError, 'database'):
                u.stopped()

    def test_pre_stop_refuses_foreign_db_holder_before_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = pathlib.Path(tmp) / 'proc'
            # Real Orca MainPID=500 -> server child=501; foreign leftover=900 (parent=1, even inside CG).
            _write_proc(proc, 500, parent=1, ticks=100, cgroup=CG)
            _write_proc(proc, 501, parent=500, ticks=105, cgroup=CG)
            _write_proc(proc, 900, parent=1, ticks=200, cgroup=CG, cmdline=b'/opt/lab/orcad-server.js\0serve\0')
            props = {'ActiveState': 'active', 'MainPID': '500', 'InvocationID': 'inv-1',
                     'ControlGroup': CG, 'KillMode': 'process'}

            # Only Orca's own server (501) holds DB -> allowed.
            with patch.object(op, 'open_database_holders', return_value={501}), \
                    patch.object(op, 'PROC', proc):
                u.check_pre_stop_database_holders(props)

            # Foreign process 900 holds DB -> refused before stop.
            with patch.object(op, 'open_database_holders', return_value={501, 900}), \
                    patch.object(op, 'PROC', proc):
                with self.assertRaisesRegex(ValueError, 'profile database'):
                    u.check_pre_stop_database_holders(props)

            # Unreadable /proc -> refused before stop.
            with patch.object(op, 'open_database_holders', side_effect=op.Unknown('unreadable')), \
                    patch.object(op, 'PROC', proc):
                with self.assertRaisesRegex(ValueError, 'profile database'):
                    u.check_pre_stop_database_holders(props)


class OldKillModeAndRestoreGuardTests(unittest.TestCase):
    """Old-setting detection between install & restart, plus loud non-rolling-back restore-pause check."""

    def test_running_kill_mode_detects_old_setting_between_install_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            gen_file = pathlib.Path(tmp) / 'orca-generation.json'
            facts = {'ActiveState': 'active', 'InvocationID': 'inv-old', 'MainPID': '500',
                     'ActiveEnterTimestampMonotonic': '1000000', 'KillMode': 'process'}
            # Case 1: generation file written by older OS release (no kill_mode recorded) -> old 'mixed'.
            gen_file.write_text(json.dumps({'schema_version': 1, 'generation': 'oldgen', 'invocation_id': 'inv-old'}))
            with patch.object(om_orca, 'GENERATION', gen_file), \
                    patch.object(om_orca, '_service_facts', return_value=facts):
                self.assertEqual(om_orca.running_kill_mode(), 'mixed')

            # Case 2: generation file explicitly records kill_mode='process' for this invocation -> 'process'.
            gen_file.write_text(json.dumps({'schema_version': 1, 'generation': 'newgen',
                                            'invocation_id': 'inv-old', 'kill_mode': 'process'}))
            with patch.object(om_orca, 'GENERATION', gen_file), \
                    patch.object(om_orca, '_service_facts', return_value=facts):
                self.assertEqual(om_orca.running_kill_mode(), 'process')

            # Case 3: no matching record, policy_state is PENDING_ACTIVATION -> 'mixed'.
            gen_file.unlink()
            with patch.object(om_orca, 'GENERATION', gen_file), \
                    patch.object(om_orca, '_service_facts', return_value=facts), \
                    patch.object(om_orca, 'policy_state', return_value={'state': 'PENDING_ACTIVATION'}):
                self.assertEqual(om_orca.running_kill_mode(), 'mixed')

            # Case 4: fresh boot after unit installed, policy_state CURRENT and KillMode=process -> 'process'.
            with patch.object(om_orca, 'GENERATION', gen_file), \
                    patch.object(om_orca, '_service_facts', return_value=facts), \
                    patch.object(om_orca, 'policy_state', return_value={'state': 'CURRENT'}):
                self.assertEqual(om_orca.running_kill_mode(), 'process')

    def test_post_update_restore_guard_reports_loudly_and_mails_lead_once_without_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            daemon_dir = home / '.config/orca/daemon'
            daemon_dir.mkdir(parents=True)
            prof_dir = home / '.config/orca/profiles/local-default'
            prof_dir.mkdir(parents=True)
            db = prof_dir / 'profile-state.db'
            conn = sqlite3.connect(db)
            conn.execute('CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT)')
            conn.execute('INSERT INTO kv VALUES (?, ?)', ('settings', json.dumps({'nativeChatResumeWorkOnRestart': False})))
            conn.commit()
            conn.close()

            proc = home / 'proc'
            _write_proc(proc, 4242, parent=1, ticks=9876, cgroup=CG)
            (daemon_dir / 'daemon-v75.pid').write_text(json.dumps({
                'pid': 4242, 'linuxStartTicks': '9876', 'bootId': 'boot-1',
            }))
            (daemon_dir / 'daemon-v75.automatic-work-run.json').write_text(json.dumps({
                'schemaVersion': 1, 'state': 'clean-exit', 'mode': {'kind': 'paused', 'reason': 'unclean_host_death'},
            }))

            import om_orca_status_prune as prune_mod
            real_start = support.PROC_SEAMS['_start']
            with patch.object(u, 'HOME', home), patch.object(op, 'PROC', proc), \
                    patch.object(op, '_start', side_effect=lambda pid: real_start(pid, proc=proc)), \
                    patch.object(prune_mod, 'orca_resumes_work', return_value=False), \
                    patch.object(u, 'boot_id', return_value='boot-1'), \
                    patch.object(u, 'service', return_value={'ControlGroup': CG, 'ActiveState': 'active', 'MainPID': '500', 'InvocationID': 'i', 'KillMode': 'process'}):
                ok = u.check_restore_guard()
                self.assertTrue(ok['ok'], ok)
                self.assertEqual(ok['problems'], [])

                # Enabled nativeChatResumeWorkOnRestart -> not ok.
                with patch.object(prune_mod, 'orca_resumes_work', return_value=True):
                    on = u.check_restore_guard()
                    self.assertFalse(on['ok'])
                    self.assertTrue(any('nativeChatResumeWorkOnRestart' in p for p in on['problems']), on)

                # New daemon version v76 starts unpaused (mode=normal) -> not ok, loud message.
                (daemon_dir / 'daemon-v76.pid').write_text(json.dumps({
                    'pid': 4242, 'linuxStartTicks': '9876', 'bootId': 'boot-1',
                }))
                (daemon_dir / 'daemon-v76.automatic-work-run.json').write_text(json.dumps({
                    'schemaVersion': 1, 'state': 'running', 'mode': {'kind': 'normal'},
                }))
                bad = u.check_restore_guard()
                self.assertFalse(bad['ok'])
                self.assertTrue(any('daemon-v76' in p and 'paused' in p for p in bad['problems']), bad)

                # Mailing lead sends once and does not raise on failure.
                sent = []
                with patch.object(u, '_dev_lead_run', return_value='run_16e085292d3e'), \
                        patch.object(u, '_probe_capture', side_effect=lambda argv, **kw: (sent.append(argv) or (0, ''))):
                    mailed = u.notify_restore_guard(bad, version_tag='v1.4.323')
                    self.assertTrue(mailed)
                    self.assertEqual(len(sent), 1)
                    self.assertIn('run:run_16e085292d3e', sent[0])
                    self.assertIn('--environment', sent[0])
                    self.assertIn('local', sent[0])
                    self.assertIn('handoff', sent[0])

                # dispatch() prints loudly that Orca may start agents by itself and names old KillMode when applicable.
                buf = io.StringIO()
                with patch.object(u, 'apply', return_value={
                    'action': 'updated', 'previous': 'v1.4.322', 'version': 'v1.4.323',
                    'running_kill_mode': 'mixed', 'agents_survive': False, 'restore_guard': bad,
                }), patch.object(u, 'echo', side_effect=lambda msg='': buf.write(msg + '\n')):
                    self.assertEqual(u.dispatch('update', do_apply=True), 0)
                text = buf.getvalue()
                self.assertIn('old KillMode (mixed)', text)
                self.assertIn('Orca may start agents by itself', text)

    def test_health_allows_pending_policy_only_on_pre_stop_check_and_stays_strict_after_start(self):
        """Real u.health() + real u.policy_snapshot() with a pending activation marker (old_setting lab regression)."""
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            unit_file = base / 'orca-serve.service'
            unit_file.write_text('[Service]\nKillMode=process\n')
            pending_file = base / 'orca-pending.json'
            pending_file.write_text(json.dumps({
                'schema_version': 1, 'generation': 'gen-new',
                'staged_at': '2026-12-25T00:00:00Z', 'boot_id': 'boot-1',
            }))
            rt_id = '11111111-1111-4111-8111-111111111111'
            svc = {'ActiveState': 'active', 'MainPID': '500', 'InvocationID': 'inv-1',
                   'ControlGroup': CG, 'KillMode': 'mixed'}
            runtime = {'invocation_id': 'inv-1', 'main_pid': 500}
            inst = {'version': 'v1.4.321', 'release': str(base / 'rel'), 'runtime': runtime}
            ipc = json.dumps({
                'ok': True, '_meta': {'runtimeId': rt_id},
                'result': {'runtime': {'runtimeId': rt_id, 'reachable': True, 'appVersion': '1.4.321'}},
            })
            ss_out = 'LISTEN 0 128 0.0.0.0:6768 0.0.0.0:* users:(("node",pid=500,fd=12))\n'
            orig_read_text = pathlib.Path.read_text

            def read_text_fake(self_path, *args, **kwargs):
                if str(self_path) == '/proc/500/cgroup':
                    return f'0::{CG}\n'
                return orig_read_text(self_path, *args, **kwargs)

            with patch.object(om_orca, 'PENDING', pending_file), \
                    patch.object(om_orca, 'stale_pending_marker', return_value=False), \
                    patch.object(om_orca, 'latest_ready', return_value={'runtimeId': rt_id}), \
                    patch.object(om_orca, 'status', return_value={'inspected': True, 'errors': []}), \
                    patch.object(u, 'verify_policy_files', return_value={unit_file: unit_file.read_text()}), \
                    patch.object(u, 'installed', return_value=inst), \
                    patch.object(u, 'service', return_value=svc), \
                    patch.object(u, 'runtime_identity', return_value=runtime), \
                    patch.object(u, 'as_owner', side_effect=lambda argv: argv), \
                    patch.object(pathlib.Path, 'read_text', read_text_fake), \
                    patch.object(u, '_probe_capture', side_effect=lambda argv, **kw: (
                        (0, ss_out) if argv and argv[0] == 'ss' else (0, ipc)
                    )):
                # Default pre-stop (allow_pending=False) refuses pending marker.
                with self.assertRaisesRegex(ValueError, 'Activate or resolve pending OS policy'):
                    u.health('v1.4.321', running=True)
                # Pre-stop with allow_pending=True succeeds with real policy_snapshot().
                res = u.health('v1.4.321', running=True, allow_pending=True)
                self.assertEqual(res['server'], 'PASS')
                # Post-start (running=False) ALWAYS stays strict, even if allow_pending=True is passed.
                with self.assertRaisesRegex(ValueError, 'Activate or resolve pending OS policy'):
                    u.health('v1.4.321', 'inv-0', running=False, allow_pending=True)
                with self.assertRaisesRegex(ValueError, 'Activate or resolve pending OS policy'):
                    u.health('v1.4.321', 'inv-0', running=True, allow_pending=True)

            # _no_stop_active forwards j['allow_pending'] to pre-stop health().
            rel_dir = base / 'orca/releases/v1.4.321'
            rel_dir.mkdir(parents=True)
            (base / 'orca/current').symlink_to(rel_dir)
            (base / 'orca/VERSION').write_text('v1.4.321\n')
            j = {
                'schema_version': 1, 'id': 'a' * 32, 'phase': 'update-failed', 'profiles': [],
                'previous': 'v1.4.321', 'old_invocation': 'inv-1',
                'selected': {'version': 'v1.4.322'}, 'launchers': {}, 'allow_pending': True,
            }
            seen = []
            with patch.object(u, 'ROOT', base / 'orca'), \
                    patch.object(u, 'service', return_value=svc), \
                    patch.object(u, 'launchers', return_value=[]), \
                    patch.object(u, '_stop_attempted', return_value=False), \
                    patch.object(u, 'health', side_effect=lambda *a, **kw: (seen.append((a, kw)) or {'runtime': {'invocation_id': 'inv-1'}})):
                out = u._no_stop_active(j)
            self.assertIsNotNone(out)
            self.assertEqual(seen, [(('v1.4.321',), {'running': True, 'allow_pending': True})])


class RetentionLiveEnvTests(unittest.TestCase):
    """Surviving agents keep LD_LIBRARY_PATH / APPDIR pointing at older /opt/orca/releases/vX."""

    def test_process_paths_extracts_orca_release_from_environ_and_fails_closed_on_unreadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            proc = base / 'proc'
            releases = base / 'orca/releases'
            old = releases / 'v1.4.304'
            old.mkdir(parents=True)
            p = proc / '123'
            for name in ('fd', 'ns', 'net'):
                (p / name).mkdir(parents=True, exist_ok=True)
            (p / 'stat').write_text('123 (agent) ' + ' '.join(['S'] + ['0'] * 18 + ['42']))
            (p / 'ns/net').write_text('ns')
            (p / 'maps').write_text('')
            (p / 'net/unix').write_text('Num RefCount Protocol Flags Type St Inode Path\n')
            res = base / 'bin'
            res.write_text('x')
            for name in ('cwd', 'root', 'exe'):
                (p / name).symlink_to(res)
            (p / 'environ').write_bytes(
                f'SECRET_TOKEN=never-leak\0LD_LIBRARY_PATH={old}/lib:/usr/lib\0APPDIR={old}\0'.encode()
            )
            (p / 'cmdline').write_bytes(b'/usr/bin/node\0daemon-entry.js\0')

            with patch.object(ret, 'PROC', proc), patch.object(u, 'ROOT', base / 'orca'):
                paths = ret._process_paths()
                self.assertIn(str(old), paths)
                self.assertFalse(any('never-leak' in str(item) for item in paths))

                original = pathlib.Path.read_bytes

                def deny(path, *args, **kwargs):
                    if path == p / 'environ':
                        raise PermissionError('environ denied')
                    return original(path, *args, **kwargs)

                with patch.object(pathlib.Path, 'read_bytes', deny), self.assertRaises(ValueError):
                    ret._process_paths()


class SurvivorProviderShellTests(unittest.TestCase):
    """om_admin_fam_pod.provider_shell accepts surviving agents in exact Orca cgroup; codex_process deleted."""

    def test_codex_process_is_deleted(self):
        self.assertFalse(hasattr(fam, 'codex_process'))

    def test_surviving_reparented_claude_and_codex_shells_accepted_and_non_exact_cgroups_refused(self):
        from test_admin_pod import ProviderShellFixture

        for direct in (True, False):
            with self.subTest(direct=direct), ProviderShellFixture(direct=direct) as kernel:
                # Reparent shell to PID 1 (surviving Orca update; new MainPID=999 does NOT parent it).
                kernel.main_pid = 999
                kernel.field(kernel.shell['pid'], 1, 1)
                self.assertEqual(kernel.resolve(), kernel.shell)

                # Child cgroup under Orca's service must be refused.
                (kernel.proc / str(kernel.shell['pid']) / 'cgroup').write_text(f'0::{CG}/child\n')
                self.assertIsNone(kernel.resolve())

                # Same-user process outside Orca's service must be refused.
                (kernel.proc / str(kernel.shell['pid']) / 'cgroup').write_text('0::/user.slice/session-1.scope\n')
                self.assertIsNone(kernel.resolve())

                # Unreadable cgroup file must be refused.
                (kernel.proc / str(kernel.shell['pid']) / 'cgroup').write_text(f'0::{CG}\n')
                original = pathlib.Path.read_text

                def deny(path, *args, **kwargs):
                    if path == kernel.proc / str(kernel.shell['pid']) / 'cgroup':
                        raise PermissionError('cgroup unreadable')
                    return original(path, *args, **kwargs)

                with patch.object(pathlib.Path, 'read_text', deny):
                    self.assertIsNone(kernel.resolve())


class ManifestSurvivorTests(unittest.TestCase):
    """Step 1.3: surviving agents are never written as manual_resume entries in the manifest."""

    def test_capture_skips_survivors_when_agents_survive_is_true_and_keeps_them_when_false(self):
        import om_orca_resume as resume
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(resume, '_OWNER_UID', os.getuid()), \
                patch.object(resume, '_directory', side_effect=lambda p: os.open(p, os.O_RDONLY | os.O_DIRECTORY)):
            root = pathlib.Path(tmp) / 'orca-resume'
            base_intent = {
                'id': 'win-abcdef123456',
                'operation': 'op-1',
                'effect': 'host.orca.update',
                'kind': 'restart',
                'old_runtime': 'rt-1',
                'live_handles': ['term_dir1', 'term_lead1'],
                'final_read': {'at': '2026-12-25T00:00:00Z', 'complete': True, 'reason': None},
                'invocation': 'inv-1',
                'processes': {'500': 100, '700': 200},
                'control_group': CG,
                'boot_id': 'boot-1',
            }
            win_survive = {'id': 'win-abcdef123456', 'invocation': 'inv-1', 'agents_survive': True}
            resume.capture(win_survive, dict(base_intent, agents_survive=True), root=root)
            m_survive = resume.load('win-abcdef123456', root=root)
            self.assertEqual(m_survive['entries'], [])

            win_mixed = {'id': 'win-fedcba654321', 'invocation': 'inv-2', 'agents_survive': False}
            resume.capture(win_mixed, dict(base_intent, id='win-fedcba654321', agents_survive=False), root=root)
            m_mixed = resume.load('win-fedcba654321', root=root)
            self.assertEqual([e['handle'] for e in m_mixed['entries']], ['term_dir1', 'term_lead1'])

    def test_unit_with_expected_snapshot_accepts_empty_manifest_when_agents_survive_and_still_refuses_mismatch(self):
        import om_orca_resume as resume
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(resume, '_OWNER_UID', os.getuid()), \
                patch.object(resume, '_directory', side_effect=lambda p: os.open(p, os.O_RDONLY | os.O_DIRECTORY)), \
                patch.object(w, 'ROOT', pathlib.Path(tmp) / 'orca-windows'):
            root = pathlib.Path(tmp) / 'orca-resume'
            win_root = pathlib.Path(tmp) / 'orca-windows'
            win_root.mkdir(parents=True)
            intent_path = win_root / 'win-111122223333.intent.json'
            intent_doc = {
                'id': 'win-111122223333', 'operation': 'op-1', 'effect': 'host.orca.update',
                'kind': 'restart', 'old_runtime': 'rt-1', 'live_handles': ['term_dir1', 'term_lead1'],
                'final_read': {'at': '2026-12-25T00:00:00Z', 'complete': True, 'reason': None},
                'invocation': 'inv-1', 'processes': {'500': 100}, 'control_group': CG,
                'boot_id': 'boot-1', 'agents_survive': True,
            }
            intent_path.write_text(json.dumps(intent_doc))
            handle = {'id': 'win-111122223333', 'invocation': 'inv-1', 'path': str(intent_path), 'agents_survive': True}
            resume.capture(handle, intent_doc, root=root)

            def factory():
                return handle
            factory.expected_snapshot = {
                'runtime': 'rt-1', 'invocation': 'inv-1', 'live_handles': ['term_dir1', 'term_lead1'],
            }
            up_facts = {'ActiveState': 'active', 'MainPID': '500', 'InvocationID': 'inv-1',
                        'ControlGroup': CG, 'KillMode': 'process'}
            ran = []
            with patch.object(w, '_service', return_value=up_facts), \
                    patch.object(w, '_read', return_value=intent_doc), \
                    patch.object(w, 'sealed', return_value=True), \
                    patch.object(w, 'lifecycle_check'), \
                    patch.object(w, 'stopped'), \
                    patch.object(resume, 'root_folder', return_value=root):
                out = w.unit('stop', window=factory, runner=lambda argv, **kw: ran.append(argv))
                self.assertEqual(ran, [['systemctl', 'stop', w.UNIT]])
                self.assertTrue(out['changed'])

                # When agents_survive is False, an empty manifest must still be refused against non-empty census.
                mixed_intent = dict(intent_doc, agents_survive=False)
                with patch.object(w, '_read', return_value=mixed_intent), \
                        self.assertRaisesRegex(ValueError, 'diverged'):
                    w.unit('stop', window=factory, runner=lambda argv, **kw: ran.append(argv))

                # Even when agents_survive is True, diverged intent live_handles must still be refused.
                bad_live = dict(intent_doc, live_handles=['term_other'])
                with patch.object(w, '_read', return_value=bad_live), \
                        self.assertRaisesRegex(ValueError, 'diverged'):
                    w.unit('stop', window=factory, runner=lambda argv, **kw: ran.append(argv))


class PartBServiceGroupSurvivorTests(unittest.TestCase):
    """Part B: surviving roles, Analysts, adoption callers and cross-runtime reconciliation."""

    def test_same_orca_service_group_exact_match_and_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = pathlib.Path(tmp) / 'proc'
            _write_proc(proc, 500, parent=1, ticks=900, cgroup=CG)
            _write_proc(proc, 700, parent=1, ticks=100, cgroup=CG)
            _write_proc(proc, 701, parent=1, ticks=100, cgroup=CG + '/child')
            _write_proc(proc, 702, parent=1, ticks=100, cgroup='/user.slice/session-1.scope')
            _write_proc(proc, 501, parent=1, ticks=900, cgroup='/user.slice/other.service')

            self.assertTrue(op.same_orca_service_group(700, 500, proc=proc))
            self.assertFalse(op.same_orca_service_group(701, 500, proc=proc), 'child cgroup must be refused')
            self.assertFalse(op.same_orca_service_group(702, 500, proc=proc), 'outside same-user cgroup must be refused')
            self.assertFalse(op.same_orca_service_group(700, 501, proc=proc), 'non-orca main cgroup must be refused')

    def test_provider_kernel_check_accepts_survivor_and_refuses_child_and_outside_cgroups(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = pathlib.Path(tmp) / 'proc'
            uid = os.getuid()
            def write_with_tty(pid, cg_val, tty=42):
                p = proc / str(pid)
                p.mkdir(parents=True, exist_ok=True)
                (p / 'stat').write_text(f'{pid} (claude) S 1 {pid} {pid} {tty} {pid}' + ' 0' * 13 + ' 100')
                (p / 'status').write_text(f'Uid:\t{uid}\t{uid}\t{uid}\t{uid}\n')
                if cg_val is not None:
                    (p / 'cgroup').write_text(f'0::{cg_val}\n')
            write_with_tty(500, CG, tty=0)
            write_with_tty(700, CG, tty=42)
            write_with_tty(701, CG + '/child', tty=42)
            write_with_tty(702, '/user.slice/session-1.scope', tty=42)
            write_with_tty(703, None, tty=42)
            write_with_tty(704, CG, tty=0)  # background Claude daemon in Orca's exact group (no tab/tty)

            with patch.object(op, 'PROC', proc), \
                    patch.object(roles.c, 'uidgid', return_value=(uid, os.getgid())), \
                    patch.object(roles, 'provider_process', side_effect=lambda pid: {'pid': pid, 'start_ticks': '100'}), \
                    patch.object(roles, 'provider_worktree', return_value=True):
                self.assertIsNone(roles.provider_kernel_check({'pid': 700, 'start_ticks': '100'}, '/wt', 500))
                for bad_pid in (701, 702, 703, 704):
                    self.assertEqual(roles.provider_kernel_check({'pid': bad_pid, 'start_ticks': '100'}, '/wt', 500),
                                     'orca_ancestry_mismatch', f'pid {bad_pid} must be refused')
                # Group changing between first check and final recheck must fail.
                calls = []
                real_same = op.same_orca_service_group
                def flip_on_second(pid, main_pid, *, proc=None):
                    calls.append(pid)
                    return real_same(pid, main_pid, proc=proc) if len(calls) == 1 else False
                with patch.object(op, 'same_orca_service_group', side_effect=flip_on_second):
                    self.assertEqual(roles.provider_kernel_check({'pid': 700, 'start_ticks': '100'}, '/wt', 500),
                                     'provider_process_recheck_failed')

    def test_prove_idle_shell_accepts_survivor_and_refuses_child_and_outside(self):
        import om_coordinator_launch as cl
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            proc = base / 'proc'
            wt = base / 'wt'
            wt.mkdir()
            zsh = base / 'zsh'
            zsh.write_text('zsh')
            uid = os.getuid()
            pane = {'handle': 'term_surv', 'tabId': 't1', 'leafId': 'l1', 'worktreePath': str(wt)}

            def make_shell(cg_val):
                p = proc / '700'
                if p.exists():
                    import shutil
                    shutil.rmtree(p)
                p.mkdir(parents=True)
                (p / 'stat').write_text('700 (zsh) S 1 700 700 42 700' + ' 0' * 13 + ' 550')
                (p / 'cgroup').write_text(f'0::{cg_val}\n')
                (p / 'cwd').symlink_to(wt)
                (p / 'exe').symlink_to(zsh)
                (p / 'environ').write_bytes(b'ORCA_TERMINAL_HANDLE=term_surv\0ORCA_PANE_KEY=t1:l1\0')

            with patch.object(roles.c, 'uidgid', return_value=(uid, os.getgid())), \
                    patch.object(roles, 'orca_service_group_before', return_value=(999, CG)), \
                    patch.object(cl, 'analyst_pane_matches', return_value=True):
                make_shell(CG)
                self.assertEqual(roles._prove_idle_shell_process(pane, proc=proc)['pid'], 700)

                for bad_cg in (CG + '/child', '/user.slice/session-1.scope'):
                    with self.subTest(bad_cg=bad_cg):
                        make_shell(bad_cg)
                        with self.assertRaises(roles.RoleProblem):
                            roles._prove_idle_shell_process(pane, proc=proc)

                # Unreadable cgroup refused.
                make_shell(CG)
                (proc / '700' / 'cgroup').unlink()
                with self.assertRaises(roles.RoleProblem):
                    roles._prove_idle_shell_process(pane, proc=proc)

                # Group changing between first read and final recheck refused.
                make_shell(CG)
                seq = iter([(999, CG), (999, CG + '/changed')])
                with patch.object(roles, 'orca_service_group_before', side_effect=lambda _: next(seq)):
                    with self.assertRaises(roles.RoleProblem):
                        roles._prove_idle_shell_process(pane, proc=proc)

                # Background process (tty=0, non-foreground) in Orca's exact group with copied env refused.
                make_shell(CG)
                (proc / '700' / 'stat').write_text('700 (zsh) S 1 700 700 0 -1' + ' 0' * 13 + ' 550')
                with self.assertRaises(roles.RoleProblem):
                    roles._prove_idle_shell_process(pane, proc=proc)

    def test_background_claude_and_cgroup_matrix_refused_across_all_part_b_sites(self):
        """Lead conditions 1 & 2: background Claude (no tab/tty, parent 1) in Orca's exact cgroup with copied env,
        plus child cgroup, outside cgroup, unreadable cgroup, and group-change TOCTOU refused at each site."""
        import om_coordinator_launch as cl
        from om_work import board
        from test_admin_pod import ProviderShellFixture

        uid = os.getuid()
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            proc = base / 'proc'
            wt = base / 'wt'
            wt.mkdir()
            claude_bin = base / 'claude'
            claude_bin.write_text('claude')
            sudo_bin = base / 'sudo'
            sudo_bin.write_text('sudo')
            env_bytes = (b'ORCA_TERMINAL_HANDLE=term_bg1\0ORCA_PANE_KEY=tab1:leaf1\0'
                         b'OM_BROWSER_SCOPE=none\0')
            pane = {'handle': 'term_bg1', 'tabId': 'tab1', 'leafId': 'leaf1',
                    'worktreePath': str(wt), 'agentIdentity': 'claude'}

            def make_proc_entry(pid, *, parent=1, tty=42, fg=None, cg_val=CG, exe=claude_bin,
                                argv=None, env=env_bytes, uid_val=uid):
                p = proc / str(pid)
                if p.exists():
                    import shutil
                    shutil.rmtree(p)
                p.mkdir(parents=True)
                fg_val = pid if fg is None else fg
                (p / 'stat').write_text(f'{pid} (p) S {parent} {pid} {pid} {tty} {fg_val}' + ' 0' * 13 + ' 550')
                (p / 'status').write_text(f'Uid:\t{uid_val}\t{uid_val}\t{uid_val}\t{uid_val}\n')
                if cg_val is not None:
                    (p / 'cgroup').write_text(f'0::{cg_val}\n')
                (p / 'cwd').symlink_to(wt)
                (p / 'exe').symlink_to(exe)
                words = argv or [str(claude_bin), '--resume', '11111111-1111-4111-8111-111111111111']
                (p / 'cmdline').write_bytes(b'\0'.join(os.fsencode(w) for w in words) + b'\0')
                (p / 'environ').write_bytes(env)
                (p / 'fd').mkdir()
                tdir = p / 'task' / str(pid)
                tdir.mkdir(parents=True)
                (tdir / 'children').write_bytes(b'')
                return p

            # 1) _reopened_provider: surviving foreground Claude accepted; bg Claude (tty=0), child, outside, unreadable, TOCTOU refused.
            make_proc_entry(700, parent=1, tty=42, cg_val=CG)
            with patch.object(roles.c, 'uidgid', return_value=(uid, os.getgid())), \
                    patch.object(roles, 'agent_executable', return_value=str(claude_bin)), \
                    patch.object(roles, 'provider_process', side_effect=lambda pid, proc=None: {'pid': pid, 'start_ticks': '550'}), \
                    patch.object(roles, 'orca_service_group_before', return_value=(999, CG)):
                self.assertEqual(roles._reopened_provider(pane, role='lead', proc=proc)[0]['pid'], 700)

                # Background Claude in Orca's exact group with copied env (tty=0) refused.
                make_proc_entry(700, parent=1, tty=0, fg=-1, cg_val=CG)
                with self.assertRaises(roles.RoleProblem):
                    roles._reopened_provider(pane, role='lead', proc=proc)

                # Child, outside, unreadable cgroup refused.
                for bad_cg in (CG + '/child', '/user.slice/session-1.scope', None):
                    make_proc_entry(700, parent=1, tty=42, cg_val=bad_cg)
                    with self.assertRaises(roles.RoleProblem):
                        roles._reopened_provider(pane, role='lead', proc=proc)

                # Group changing between two reads refused.
                make_proc_entry(700, parent=1, tty=42, cg_val=CG)
                seq = iter([(999, CG), (999, CG + '/changed')])
                with patch.object(roles, 'orca_service_group_before', side_effect=lambda _: next(seq)):
                    with self.assertRaises(roles.RoleProblem):
                        roles._reopened_provider(pane, role='lead', proc=proc)

            # 2) _adoption_caller: surviving sudo shell accepted; bg (tty=0), child, outside, unreadable, TOCTOU refused.
            make_proc_entry(710, parent=1, tty=42, cg_val=CG, exe=claude_bin)
            make_proc_entry(711, parent=710, tty=42, cg_val=CG, exe=sudo_bin, uid_val=0)
            orig_path_stat = pathlib.Path.stat
            def fake_sudo_stat(self_path, *args, **kwargs):
                if str(self_path) == '/usr/bin/sudo':
                    return sudo_bin.stat()
                return orig_path_stat(self_path, *args, **kwargs)
            orig_process_stat = roles.process_stat
            def fake_sudo_process_stat(pid, **kwargs):
                row = orig_process_stat(pid, **kwargs)
                if pid == 711:
                    row['uid'] = 0
                return row
            with patch.object(roles.os, 'geteuid', return_value=0), \
                    patch.object(roles.os, 'getppid', return_value=711), \
                    patch.object(roles.os, 'isatty', return_value=True), \
                    patch.dict(roles.os.environ, {'SUDO_UID': str(uid)}), \
                    patch.object(roles.c, 'uidgid', return_value=(uid, os.getgid())), \
                    patch.object(pathlib.Path, 'stat', fake_sudo_stat), \
                    patch.object(roles, 'process_stat', side_effect=fake_sudo_process_stat), \
                    patch.object(roles, 'orca_service_group_before', return_value=(999, CG)):
                parent_row, env = roles._adoption_caller(proc)
                self.assertEqual((parent_row['pid'], env['ORCA_TERMINAL_HANDLE']), (710, 'term_bg1'))

                # Background shell (tty=0) in exact group refused.
                make_proc_entry(710, parent=1, tty=0, fg=-1, cg_val=CG, exe=claude_bin)
                with self.assertRaises(roles.RoleProblem):
                    roles._adoption_caller(proc)

                for bad_cg in (CG + '/child', '/user.slice/session-1.scope', None):
                    make_proc_entry(710, parent=1, tty=42, cg_val=bad_cg, exe=claude_bin)
                    with self.assertRaises(roles.RoleProblem):
                        roles._adoption_caller(proc)

                make_proc_entry(710, parent=1, tty=42, cg_val=CG, exe=claude_bin)
                seq = iter([(999, CG), (999, CG + '/changed')])
                with patch.object(roles, 'orca_service_group_before', side_effect=lambda _: next(seq)):
                    with self.assertRaises(roles.RoleProblem):
                        roles._adoption_caller(proc)

            # 3) board._find_resumed_claude_processes: bg Claude (tty=0) in exact group with copied env refused;
            #    child/outside/unreadable/TOCTOU refused; surviving foreground Claude accepted.
            sid = '11111111-1111-4111-8111-111111111111'
            cand = {
                'node': 'term:term_bg1',
                'ident': {
                    'worktree_id': 'folder::' + str(wt), 'worktree_path': str(wt),
                    'incarnation_id': 'inc-1',
                    'binding': {'handle': 'term_bg1', 'tabId': 'tab1', 'leafId': 'leaf1'},
                },
                'session_id': sid, 'objective': 'obj-1', 'old_handle': 'term_old1',
                'terminal': {'title': 'Coordinator'},
            }
            for item in list(proc.iterdir()):
                import shutil
                shutil.rmtree(item)
            make_proc_entry(720, parent=1, tty=42, cg_val=CG, argv=[str(claude_bin), '--resume', sid])
            with patch.object(board.c, 'uidgid', return_value=(uid, os.getgid())), \
                    patch.object(roles, 'orca_service_group_before', return_value=(999, CG)), \
                    patch.object(roles, 'provider_process', side_effect=lambda pid, proc=None: {'pid': pid, 'start_ticks': '550'}):
                self.assertEqual(board._find_resumed_claude_processes([cand], proc=proc), {'term:term_bg1'})

                # Background Claude (tty=0) in exact group with copied env refused.
                make_proc_entry(720, parent=1, tty=0, fg=-1, cg_val=CG, argv=[str(claude_bin), '--resume', sid])
                self.assertEqual(board._find_resumed_claude_processes([cand], proc=proc), set())

                # Child, outside, unreadable cgroup refused.
                for bad_cg in (CG + '/child', '/user.slice/session-1.scope', None):
                    make_proc_entry(720, parent=1, tty=42, cg_val=bad_cg, argv=[str(claude_bin), '--resume', sid])
                    self.assertEqual(board._find_resumed_claude_processes([cand], proc=proc), set())

                # Group change between scan and readback refused.
                make_proc_entry(720, parent=1, tty=42, cg_val=CG, argv=[str(claude_bin), '--resume', sid])
                seq = iter([(999, CG), (999, CG + '/changed')])
                with patch.object(roles, 'orca_service_group_before', side_effect=lambda _: next(seq)):
                    self.assertEqual(board._find_resumed_claude_processes([cand], proc=proc), set())

            # 4) om_admin_fam_pod.provider_shell: background process (tty=0) & service-group change between two reads refused.
            with ProviderShellFixture(direct=True) as kernel:
                kernel.field(kernel.process['pid'], 4, 0)  # tty=0 on background provider
                self.assertIsNone(kernel.resolve())
            with ProviderShellFixture(direct=True) as kernel:
                seq = iter([(kernel.main_pid, CG), (kernel.main_pid, CG + '/changed')])
                with patch.object(op, 'orca_service_group', side_effect=lambda *_: next(seq)):
                    self.assertIsNone(kernel.resolve())

            # 5) _prove_analyst_recovery_pane: surviving shell accepted; child/outside/unreadable/group-change refused.
            for item in list(proc.iterdir()):
                import shutil
                shutil.rmtree(item)
            make_proc_entry(730, parent=1, tty=42, cg_val=CG)
            prior = {
                'terminal': {'handle': 'term_old_a', 'incarnationId': 'inc-old', 'tabId': 't0', 'leafId': 'l0'},
                'boot_id': 'other-boot', 'process': {'pid': 11, 'start_ticks': '1'},
            }
            receiver = {
                'handle': 'term_new_a', 'incarnationId': 'inc-new', 'tabId': 't1', 'leafId': 'l1',
                'executionHostId': 'local', 'worktreeId': 'folder::' + str(wt),
                'worktreePath': str(wt), 'connected': True, 'orphaned': False, 'agentIdentity': 'shell',
            }
            session_id = {'pid': 730, 'start_ticks': '550'}
            adapter = unittest.mock.Mock()
            adapter.orca.return_value = {'ok': False, 'outage': False, 'code': 'terminal_not_found',
                                         '_meta': {'runtimeId': 'rt-now'}}
            svc = {'ActiveState': 'active', 'MainPID': '999', 'ControlGroup': CG}
            with patch.object(cl, 'PROC', proc), \
                    patch.object(cl, '_recorded_process_state', return_value='gone'), \
                    patch.object(cl, '_single_startup_pane', return_value=True), \
                    patch.object(cl, '_startup_pty_root', return_value=730), \
                    patch.object(cl, '_coordinator_kernel_state', return_value=({'cwd': str(wt)}, {}, {'session': session_id})), \
                    patch.object(cl, 'identity', return_value=session_id), \
                    patch.object(cl, 'analyst_pane_matches', return_value=True), \
                    patch.object(op, '_service', return_value=svc):
                self.assertEqual(
                    cl._prove_analyst_recovery_pane(prior, receiver, {'analysts_root': str(wt)}, adapter=adapter),
                    ('rt-now', {'session': session_id}),
                )
                for bad_cg in (CG + '/child', '/user.slice/session-1.scope', None):
                    make_proc_entry(730, parent=1, tty=42, cg_val=bad_cg)
                    with self.assertRaises(cl.Refused):
                        cl._prove_analyst_recovery_pane(prior, receiver, {'analysts_root': str(wt)}, adapter=adapter)
                make_proc_entry(730, parent=1, tty=42, cg_val=CG)
                calls = []
                real_in = op.in_orca_service_group
                def flip_in(pid, cg, *, proc=None):
                    calls.append(pid)
                    return real_in(pid, cg, proc=proc) if len(calls) == 1 else False
                with patch.object(op, 'in_orca_service_group', side_effect=flip_in):
                    with self.assertRaises(cl.Refused):
                        cl._prove_analyst_recovery_pane(prior, receiver, {'analysts_root': str(wt)}, adapter=adapter)

    def test_reconcile_reopened_accepts_live_survivor_across_new_runtime_and_saves_runtime(self):
        import om_admin_store as st
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            store = st.Store(base / 'admin', base / 'anchor/instance')
            store.init()
            records = roles.RoleRecords(store)
            boot = 'aaaaaaaa-0000-4000-8000-000000000001'
            place = {
                'role': 'lead', 'project': 'os',
                'worktree': '/home/j3w1/worktrees/os/lead', 'branch': 'orca/ce-lead',
            }
            route = {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'medium'}
            rec = {
                'role': 'lead', 'project': 'os', 'state': 'running', 'pending': None,
                'host': 'local', 'boot_id': boot, 'orca_runtime': 'rt-old',
                'terminal': 'term_surv1', 'incarnation': 'inc-surv1',
                'worktree': place['worktree'], 'branch': place['branch'],
                'run': 'run_16e085292d3e', 'run_generation': 2,
                'provider_session': '11111111-1111-4111-8111-111111111111',
                'provider_process': {'pid': 700, 'start_ticks': '550'},
                'requested_route': route, 'effective_route': route,
                'runtime_history': [],
            }
            rec = records.change('lead', 'os', lambda row: row.update(rec), create=rec)
            pane = {
                'handle': 'term_surv1', 'incarnationId': 'inc-surv1',
                'connected': True, 'orphaned': False, 'executionHostId': 'local',
                'worktreePath': place['worktree'], 'tabId': 't1', 'leafId': 'l1',
            }
            with patch.object(roles.st, 'boot_id', return_value=boot), \
                    patch.object(roles, 'settled_standing_role', return_value=False), \
                    patch.object(roles, '_settle_abandoned_pending', return_value=(rec, None)), \
                    patch.object(roles, '_rebind_inventory', return_value=({'term_surv1': pane}, 'rt-new')), \
                    patch.object(roles, '_inspect_live_role_pane', return_value=('live_provider', {'pid': 700, 'start_ticks': '550'})), \
                    patch.object(roles, '_rebind_run', return_value=2):
                res = roles._reconcile_reopened(records, object(), rec, place, expected_runtime='rt-new')
            self.assertEqual(res['code'], 'reconciled_live')
            saved = records.get('lead', 'os')
            self.assertEqual(saved['orca_runtime'], 'rt-new')

    def test_inspect_live_role_pane_survivor_and_conditions_1_and_2(self):
        """Direct _inspect_live_role_pane coverage (live_provider & shell_only) for Lead Conditions 1 & 2."""
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            proc = base / 'proc'
            proc.mkdir()
            wt = base / 'wt'
            wt.mkdir()
            claude_dir = base / 'claude-dir'
            claude_dir.mkdir()
            claude_bin = claude_dir / 'claude'
            claude_bin.write_text('claude')
            bin_dir = base / 'bin'
            bin_dir.mkdir()
            zsh_bin = bin_dir / 'zsh'
            zsh_bin.write_text('zsh')
            uid = os.getuid()
            boot = 'aaaaaaaa-0000-4000-8000-000000000001'
            sid = '11111111-1111-4111-8111-111111111111'
            route = {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'medium'}
            pane = {
                'handle': 'term_surv1', 'incarnationId': 'inc-surv1',
                'connected': True, 'orphaned': False, 'executionHostId': 'local',
                'worktreePath': str(wt), 'tabId': 't1', 'leafId': 'l1', 'agentIdentity': 'claude',
            }
            record = {
                'role': 'lead', 'project': 'os', 'state': 'running', 'host': 'local', 'boot_id': boot,
                'terminal': 'term_surv1', 'incarnation': 'inc-surv1', 'worktree': str(wt),
                'provider_session': sid, 'provider_process': None,
                'requested_route': route, 'effective_route': route,
            }
            scope_val = roles.role_browser_env('lead')['OM_BROWSER_SCOPE']

            def reset_proc():
                for item in list(proc.iterdir()):
                    shutil.rmtree(item)

            def add_entry(pid, *, parent=1, tty=42, fg=None, grp=None, sess=None, cg_val=CG,
                          exe=claude_bin, argv=None, extra_env=None):
                p = proc / str(pid)
                p.mkdir(parents=True, exist_ok=True)
                grp_v = pid if grp is None else grp
                sess_v = pid if sess is None else sess
                fg_v = grp_v if fg is None else fg
                (p / 'stat').write_text(f'{pid} (p) S {parent} {grp_v} {sess_v} {tty} {fg_v}' + ' 0' * 11 + ' 1 0 550')
                if cg_val is not None:
                    (p / 'cgroup').write_text(f'0::{cg_val}\n')
                elif (p / 'cgroup').exists():
                    (p / 'cgroup').unlink()
                for link, target in (('cwd', wt), ('exe', exe)):
                    lp = p / link
                    if lp.exists() or lp.is_symlink():
                        lp.unlink()
                    lp.symlink_to(target)
                (p / 'cmdline').write_bytes(b'\0'.join(a.encode() for a in (argv or [str(exe)])) + b'\0')
                env_words = [
                    'ORCA_TERMINAL_HANDLE=term_surv1', 'ORCA_PANE_KEY=t1:l1',
                    f'OM_BROWSER_SCOPE={scope_val}', *(extra_env or ()),
                ]
                (p / 'environ').write_bytes(b'\0'.join(w.encode() for w in env_words) + b'\0')
                (p / 'fd').mkdir(exist_ok=True)
                tdir = p / 'task' / str(pid)
                tdir.mkdir(parents=True, exist_ok=True)
                (tdir / 'children').write_bytes(b'')

            # 1) live_provider path: reparented surviving Claude (parent=1, tty=42) accepted.
            reset_proc()
            add_entry(700, parent=1, tty=42, cg_val=CG, exe=claude_bin, argv=[str(claude_bin), '--resume', sid])
            with patch.object(roles.st, 'boot_id', return_value=boot), \
                    patch.object(roles.c, 'uidgid', return_value=(uid, os.getgid())), \
                    patch.object(roles, 'agent_executable', return_value=str(claude_bin)), \
                    patch.object(roles, 'orca_service_group_before', return_value=(999, CG)), \
                    patch.object(roles, '_rebind_provider_route', return_value=None):
                state, pid_info = roles._inspect_live_role_pane(object(), 'rt-new', pane, record, route, proc=proc)
                self.assertEqual((state, pid_info), ('live_provider', {'pid': 700, 'start_ticks': '550'}))

                # Condition 1: background Claude (parent=1, tty=0, copied env) in Orca's exact cgroup refused.
                reset_proc()
                add_entry(700, parent=1, tty=0, fg=-1, cg_val=CG, exe=claude_bin, argv=[str(claude_bin), '--resume', sid])
                with self.assertRaises(roles.RoleProblem) as err:
                    roles._inspect_live_role_pane(object(), 'rt-new', pane, record, route, proc=proc)
                self.assertIn(err.exception.code, ('role_provider_foreign', 'role_provider_unfenced'))

                # Condition 2: child cgroup, outside cgroup, unreadable cgroup refused.
                for bad_cg in (CG + '/child', '/user.slice/session-1.scope', None):
                    reset_proc()
                    add_entry(700, parent=1, tty=42, cg_val=bad_cg, exe=claude_bin, argv=[str(claude_bin), '--resume', sid])
                    with self.assertRaises(roles.RoleProblem) as err:
                        roles._inspect_live_role_pane(object(), 'rt-new', pane, record, route, proc=proc)
                    self.assertEqual(err.exception.code, 'role_provider_foreign')

                # Condition 2 TOCTOU: service-group change between first read and final readback refused.
                reset_proc()
                add_entry(700, parent=1, tty=42, cg_val=CG, exe=claude_bin, argv=[str(claude_bin), '--resume', sid])
                seq = iter([(999, CG), (999, CG + '/changed')])
                with patch.object(roles, 'orca_service_group_before', side_effect=lambda _: next(seq)):
                    with self.assertRaises(roles.RoleProblem) as err:
                        roles._inspect_live_role_pane(object(), 'rt-new', pane, record, route, proc=proc)
                    self.assertEqual(err.exception.code, 'provider_process_unverified')

            # 2) shell_only path: reparented surviving zsh (parent=1, tty=42) accepted; tty=0, child/outside/unreadable/TOCTOU refused.
            shell_pane = dict(pane, agentIdentity='shell')
            reset_proc()
            add_entry(710, parent=1, tty=42, cg_val=CG, exe=zsh_bin, argv=['-zsh'])
            with patch.object(roles.st, 'boot_id', return_value=boot), \
                    patch.object(roles.c, 'uidgid', return_value=(uid, os.getgid())), \
                    patch.object(roles, 'agent_executable', return_value=str(claude_bin)), \
                    patch.object(roles, '_is_trusted_shell', return_value=True), \
                    patch.object(roles, 'orca_service_group_before', return_value=(999, CG)):
                state, pid_info = roles._inspect_live_role_pane(object(), 'rt-new', shell_pane, record, route, proc=proc)
                self.assertEqual((state, pid_info), ('shell_only', {'pid': 710, 'start_ticks': '550'}))

                # Condition 1: tty=0 background shell in exact cgroup with copied env refused.
                reset_proc()
                add_entry(710, parent=1, tty=0, fg=-1, cg_val=CG, exe=zsh_bin, argv=['-zsh'])
                with self.assertRaises(roles.RoleProblem) as err:
                    roles._inspect_live_role_pane(object(), 'rt-new', shell_pane, record, route, proc=proc)
                self.assertEqual(err.exception.code, 'role_pane_occupied')

                # Condition 2: child cgroup, outside cgroup, unreadable cgroup refused.
                for bad_cg in (CG + '/child', '/user.slice/session-1.scope', None):
                    reset_proc()
                    add_entry(710, parent=1, tty=42, cg_val=bad_cg, exe=zsh_bin, argv=['-zsh'])
                    with self.assertRaises(roles.RoleProblem) as err:
                        roles._inspect_live_role_pane(object(), 'rt-new', shell_pane, record, route, proc=proc)
                    self.assertEqual(err.exception.code, 'role_pane_occupied')

                # Condition 2 TOCTOU: service-group change between first read and final readback refused.
                reset_proc()
                add_entry(710, parent=1, tty=42, cg_val=CG, exe=zsh_bin, argv=['-zsh'])
                seq = iter([(999, CG), (999, CG + '/changed')])
                with patch.object(roles, 'orca_service_group_before', side_effect=lambda _: next(seq)):
                    with self.assertRaises(roles.RoleProblem) as err:
                        roles._inspect_live_role_pane(object(), 'rt-new', shell_pane, record, route, proc=proc)
                    self.assertEqual(err.exception.code, 'provider_process_unverified')


if __name__ == '__main__':
    unittest.main()
