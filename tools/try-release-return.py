#!/usr/bin/env python3
"""Hosted Arch + systemd container trials for OS release hold, flush order, and restore (#168).

GitHub-hosted Actions runners only. Never touches a developer, self-hosted, or live host.

Reusable harness:
- Outer mode (default): boots a throwaway Arch Linux container with systemd PID 1,
  writes a container-only marker inside it, installs Python, and runs --case inside it.
- Inner mode (--inside-container): verifies the disposable container marker and refuses
  any pre-existing installation, then sets up a clean v1 kit, managed state at the real
  production ledger path, and a real systemd service before running each selected case.

Cases:
- box4:
  - Production flush-ordering proof (wrapping real om_install._sync_source / _retain_prior
    and real om_release_lane.restore flushes).
  - Part A (HOLD proof): forced failure on broken v2 with AUTO_RETURN_ENABLED=False settles
    HOLD (auto_return_disabled) with no release-sweep-ready.json.
  - Part B (seeded existing-RESTORE-intent recovery proof): separately seeds a RESTORE
    intent and executes the retained v1 copy directly via python3 -I without relying on the
    broken v2 candidate command; verifies restored v1 version, managed ledger integrity,
    working omctl, and active real systemd service.
- box5:
  - Broken v2 breaks Watch (om-monitor.service), Telegram relay (om-telegram-relay.service),
    installed omctl, and installed om_admin_fam_pod.py on disk.
  - Real systemd transient unit (om-release-install.service) executes ExecStopPost using the
    frozen .pyz worker built before the swap, delivering the call for help to the lead Run
    via the local Orca stub without Watch, Telegram relay, or installed v2 modules.
- box7:
  - Verifies om-release-recover.service is installed (not enabled) and manual start while
    BOOT_RESUME_ENABLED=False is a clean no-op.
  - Forces automatic return (in-container only, no env var read by production code), then
    proves missing/broken settings.toml stops cleanly without substituting saved settings or
    overwriting owner edits or leaving unit drop-ins, and that repairing settings.toml lets
    real systemctl start om-release-recover.service complete recovery once (bounded one-try).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import pwd
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.request
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
IMAGE = 'archlinux:base'
TRIAL_HOST = 'os-trial'
TRIAL_UNIT = 'om-trial-box4.service'
CONTAINER_MARKER = pathlib.Path('/run/os-release-return-trial-container')

#: A change to one of these runs the container trial on PRs.
PATHS = frozenset({
    'kit/lib/om_core.py',
    'kit/lib/om_install.py',
    'kit/lib/om_installed_release.py',
    'kit/lib/om_kit.py',
    'kit/lib/om_pod_install.py',
    'kit/lib/om_release.py',
    'kit/lib/om_release_jobs.py',
    'kit/lib/om_release_lane.py',
    'kit/lib/om_retention.py',
    'kit/templates/om-release-recover.service',
    'tools/try-release-return.py',
    '.github/workflows/pr.yml',
})


def needed(paths) -> bool:
    """Skip the trial only for a known, nonempty change outside release-return files."""
    if not paths:
        return True
    return bool(set(paths) & PATHS)


def _require_hosted_runner() -> None:
    if os.environ.get('GITHUB_ACTIONS') != 'true' or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted':
        raise SystemExit(
            'Refused: tools/try-release-return.py runs on GitHub-hosted Actions runners only '
            '(requires GITHUB_ACTIONS=true and RUNNER_ENVIRONMENT=github-hosted).'
        )


def _require_disposable_container(
    *,
    marker: pathlib.Path = CONTAINER_MARKER,
    dockerenv: pathlib.Path = pathlib.Path('/.dockerenv'),
    installed: pathlib.Path = pathlib.Path('/usr/local/lib/om'),
    settings: pathlib.Path = pathlib.Path('/etc/om/settings.toml'),
) -> None:
    _require_hosted_runner()
    if os.geteuid() != 0:
        raise SystemExit('Refused: --inside-container requires root inside the throwaway container.')
    if pathlib.Path('/proc/1/comm').read_text(encoding='utf-8').strip() != 'systemd':
        raise SystemExit('Refused: --inside-container requires systemd as PID 1.')
    if not dockerenv.exists() or not marker.is_file():
        raise SystemExit('Refused: --inside-container requires a throwaway trial container marker.')
    if installed.exists() or installed.is_symlink() or settings.exists() or settings.is_symlink():
        raise SystemExit('Refused: existing OS installation or settings detected; refusing to overwrite host.')


# ---------- Reusable container harness helpers (inner mode) ----------

def _chmod_tree(root: pathlib.Path) -> None:
    root.chmod(0o755)
    for path in root.rglob('*'):
        if path.is_symlink():
            continue
        if path.is_dir():
            path.chmod(0o755)
        elif path.parent.name in ('bin', 'orca-terminal') or path.suffix == '.sh':
            path.chmod(0o755)
        else:
            path.chmod(0o644)


def _render_trial_settings(work_root: pathlib.Path) -> tuple[str, str, str]:
    """Build container-only settings.toml matching built-in account defaults with trial.invalid host values."""
    work_lib = str(work_root / 'kit/lib')
    sys.path.insert(0, work_lib)
    try:
        import om_settings

        fixed = om_settings.fallback_values()
        data = tomllib.loads((work_root / 'settings.example.toml').read_text(encoding='utf-8'))
        for name in ('owner_name', 'linux_user', 'home', 'github_user'):
            data[name] = fixed[name]
        data.update(
            machine_name=TRIAL_HOST,
            domain='trial.invalid',
            web_address='dev.trial.invalid',
            workstations=['trial-one', 'trial-two'],
            dev_lan='198.18.0.10',
            esxi_lan='198.18.0.11',
            public_ipv4='203.0.113.10',
        )
        data['preview']['address'] = 'dev.trial.invalid'
        data['tailscale']['login'] = 'operator@trial.invalid'
        data['gateway'].update(enabled=True, lan='198.18.0.12')
        om_settings.check_not_invented(data)
        om_settings.validate(data)
    finally:
        if work_lib in sys.path:
            sys.path.remove(work_lib)
        sys.modules.pop('om_settings', None)
    lines = [f'{key} = {json.dumps(value)}' for key, value in data.items() if not isinstance(value, dict)]
    for section, fields in data.items():
        if isinstance(fields, dict):
            lines.append(f'[{section}]')
            for key, value in fields.items():
                lines.append(f'{key} = {json.dumps(value)}')
    return '\n'.join(lines) + '\n', str(fixed['linux_user']), str(fixed['home'])


def prepare_container_host(work_root: pathlib.Path) -> None:
    """Seed minimal OS host directories, settings.toml, and trial owner account inside the container."""
    for folder in (
        pathlib.Path('/etc/om'),
        pathlib.Path('/var/lib/om'),
        pathlib.Path('/var/lib/om/rollback'),
        pathlib.Path('/usr/local/lib'),
        pathlib.Path('/usr/local/bin'),
    ):
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0o755)

    settings_text, user, home = _render_trial_settings(work_root)
    if subprocess.run(['id', '-u', user], capture_output=True).returncode != 0:
        subprocess.run(['useradd', '-m', '-d', home, user], check=True)

    settings_dst = pathlib.Path('/etc/om/settings.toml')
    settings_dst.write_text(settings_text, encoding='utf-8')
    os.chown(settings_dst, 0, 0)
    settings_dst.chmod(0o644)


def install_kit_tree(
    src_kit: pathlib.Path,
    dest: pathlib.Path,
    *,
    version: str,
    commit: str,
    tree: str = '1' * 40,
    manifest_digest: str = '2' * 64,
    pod_version: str | None = None,
    break_omctl: bool = False,
    link_alias: bool = True,
) -> pathlib.Path:
    """Copy a self-contained kit tree with VERSION, release.json, and source-manifest.json."""
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src_kit, dest, symlinks=False, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    if pod_version is not None and (dest / 'lib/pod/VERSION').exists():
        (dest / 'lib/pod/VERSION').write_text(pod_version + '\n', encoding='ascii')
    (dest / 'VERSION').write_text(version + '\n', encoding='utf-8')
    doc = {'schema_version': 1, 'version': version, 'source_commit': commit,
           'source_tree': tree, 'manifest_digest': manifest_digest}
    (dest / 'release.json').write_text(json.dumps(doc, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    if break_omctl:
        omctl = dest / 'bin/omctl'
        omctl.write_text('#!/bin/sh\necho "broken candidate omctl" >&2\nexit 99\n', encoding='utf-8')
    _chmod_tree(dest)
    if (dest / 'lib/pod/scripts/pod.py').is_file():
        (dest / 'lib/pod/scripts/pod.py').chmod(0o755)
    manifest = {
        str(p.relative_to(dest)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(dest.rglob('*'))
        if p.is_file() and '__pycache__' not in p.parts
    }
    manifest_path = dest / 'source-manifest.json'
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    manifest_path.chmod(0o644)
    if link_alias:
        alias = pathlib.Path('/usr/local/bin/omctl')
        temp = alias.with_name('.omctl.trial')
        temp.unlink(missing_ok=True)
        temp.symlink_to(dest / 'bin/omctl')
        os.replace(temp, alias)
    return dest


def install_managed_file(path: pathlib.Path, text: str, ledger: pathlib.Path) -> None:
    """Write a managed config file and record its digest in the real production ledger path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    path.chmod(0o644)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(ledger.read_text(encoding='utf-8')) if ledger.exists() else {}
    data[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    ledger.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    ledger.chmod(0o644)


def install_trial_service(unit_name: str = TRIAL_UNIT) -> None:
    """Install and start a simple real systemd service inside the Arch container."""
    unit_path = pathlib.Path('/etc/systemd/system') / unit_name
    unit_path.write_text(
        '[Unit]\n'
        'Description=OS release return trial service\n\n'
        '[Service]\n'
        'Type=simple\n'
        'ExecStart=/usr/bin/python3 -c "import time; time.sleep(3600)"\n'
        'Restart=no\n',
        encoding='utf-8',
    )
    unit_path.chmod(0o644)
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', 'restart', unit_name], check=True)
    state = subprocess.run(['systemctl', 'is-active', unit_name], capture_output=True, text=True).stdout.strip()
    if state != 'active':
        raise RuntimeError(f'Expected {unit_name} active after start, got {state!r}')


def _verify_restore_flush_order(lane, installed_src: pathlib.Path) -> None:
    """Observe real lane.restore() flush ordering on a disposable swap pair."""
    with tempfile.TemporaryDirectory(prefix='restore-flush-') as tmp:
        base = pathlib.Path(tmp)
        inst_dir = base / 'installed'
        rb_dir = base / 'rollback'
        snap_dir = rb_dir / 'kit-99'
        rb_dir.mkdir(parents=True)
        install_kit_tree(installed_src, inst_dir, version='0.6.901', commit='b' * 40, link_alias=False)
        install_kit_tree(installed_src, snap_dir, version='0.6.900', commit='a' * 40, link_alias=False)
        rec_path = base / 'release-lane.json'
        tx_id = '9' * 32
        prior_id = lane.claimed_identity(snap_dir)
        cand_id = lane.claimed_identity(inst_dir)
        rec = {
            'schema': 1, 'transaction_id': tx_id, 'status': 'RESTORE', 'phase': 'RESTORE',
            'prior': prior_id, 'candidate': cand_id,
            'highest_attempted_version': '0.6.901', 'interrupted': False,
            'snapshot': str(snap_dir), 'restorable': True,
            'snapshot_manifest_sha256': prior_id['manifest_sha256'],
            'prior_runner_sha256': lane.digest((snap_dir / 'lib/om_release_lane.py').read_bytes()),
            'prior_recover_capable': True, 'reason': '',
            'restore': {
                'state': 'restore_intent_recorded', 'step': 'exchange',
                'installed_path': str(inst_dir), 'snapshot_path': str(snap_dir),
                'failed_path': str(snap_dir), 'runner_path': str(snap_dir),
                'runner_sha256': lane.digest((snap_dir / 'lib/om_release_lane.py').read_bytes()),
                'runner_manifest_sha256': prior_id['manifest_sha256'],
                'recovery_command': f'sudo python3 -I {snap_dir}/lib/om_release_lane.py recover --transaction {tx_id}',
                'prior_inode': lane._inode(snap_dir), 'candidate_inode': lane._inode(inst_dir),
                'prior_manifest_sha256': prior_id['manifest_sha256'],
                'failed_manifest_sha256': cand_id['manifest_sha256'],
                'checks': {}, 'units': [], 'left_as_before': [], 'unit_progress': {},
            },
        }
        trace: list[tuple[str, str]] = []
        real_exchange = lane._exchange
        real_fsync = lane._fsync_dir
        real_checkpoint = lane._checkpoint

        def obs_exchange(left, right):
            trace.append(('exchange', f'{left}->{right}'))
            return real_exchange(left, right)

        def obs_fsync(path):
            trace.append(('fsync_dir', str(path)))
            return real_fsync(path)

        def obs_checkpoint(record, step):
            trace.append(('checkpoint', step))
            return real_checkpoint(record, step)

        with (patch.object(lane, 'INSTALLED', inst_dir),
              patch.object(lane, 'ROLLBACK', rb_dir),
              patch.object(lane, 'RECORD', rec_path),
              patch.object(lane, '_exchange', side_effect=obs_exchange),
              patch.object(lane, '_fsync_dir', side_effect=obs_fsync),
              patch.object(lane, '_checkpoint', side_effect=obs_checkpoint)):
            lane.save(rec)
            res = lane.restore(rec)
        assert res['recovery'] == 'restored_unaccepted', f'restore() flush check failed: {res}'
        ex_i = next(i for i, (ev, _) in enumerate(trace) if ev == 'exchange')
        inst_parent_fsync = next(
            (i for i, (ev, arg) in enumerate(trace) if i > ex_i and ev == 'fsync_dir' and arg == str(inst_dir.parent)),
            None,
        )
        snap_parent_fsync = next(
            (i for i, (ev, arg) in enumerate(trace) if i > ex_i and ev == 'fsync_dir' and arg == str(snap_dir.parent)),
            None,
        )
        handoff_i = next(
            (i for i, (ev, arg) in enumerate(trace) if i > ex_i and ev == 'checkpoint' and arg == 'handoff'),
            None,
        )
        assert inst_parent_fsync is not None, f'restore() omitted INSTALLED.parent flush: {trace}'
        assert snap_parent_fsync is not None, f'restore() omitted snapshot.parent flush: {trace}'
        assert handoff_i is not None and inst_parent_fsync < handoff_i and snap_parent_fsync < handoff_i, (
            f'restore() must flush both parents before handoff checkpoint: {trace}'
        )


# ---------- Case: Box 4 (production flush order, HOLD proof, seeded RESTORE recovery) ----------

def run_case_box4(work_root: pathlib.Path) -> None:
    """Prove Box 4 of #168 inside a real Arch + systemd PID 1 container."""
    prepare_container_host(work_root)
    installed = pathlib.Path('/usr/local/lib/om')
    rollback = pathlib.Path('/var/lib/om/rollback')
    src_kit = work_root / 'kit'

    # 1. Install clean v1 (0.6.900), managed state at real production om_kit.INSTALL_FILES, and active service.
    install_kit_tree(src_kit, installed, version='0.6.900', commit='a' * 40)
    install_trial_service(TRIAL_UNIT)

    sys.path.insert(0, str(installed / 'lib'))
    import om_install as inst
    import om_kit
    import om_release as rel
    import om_release_lane as lane

    # Install lane is active for #530 switch; automatic return stays OFF by default on disk.
    assert lane.INSTALL_LANE_ENABLED is True, 'INSTALL_LANE_ENABLED must be True for #530 switch'
    assert lane.AUTO_RETURN_ENABLED is False, 'AUTO_RETURN_ENABLED must default False'

    managed_conf = pathlib.Path('/etc/om/trial-managed.conf')
    install_managed_file(managed_conf, 'trial=v1\n', om_kit.INSTALL_FILES)
    assert om_kit.INSTALL_FILES == pathlib.Path('/var/lib/om/install-files.json')
    failures, partial = om_kit.integrity(installed)
    assert (failures, partial) == ([], False), f'v1 integrity failed: {failures}, partial={partial}'
    # Prove the production managed ledger genuinely participates in integrity().
    managed_conf.write_text('trial=tampered\n', encoding='utf-8')
    tampered_failures, _ = om_kit.integrity(installed)
    assert any('Managed configuration changed: ' + str(managed_conf) in f for f in tampered_failures), (
        f'Expected managed ledger drift failure, got {tampered_failures}'
    )
    managed_conf.write_text('trial=v1\n', encoding='utf-8')
    assert om_kit.integrity(installed) == ([], False)

    # 2. Separate production flush-ordering check via real om_install._sync_source() + _retain_prior().
    tx_id = '4' * 32
    tx = rel.Transaction(
        tx_id, 'dev', '2027-01-02T00:00:00+00:00',
        from_version='0.6.900', to_version='0.6.901', source_commit='b' * 40,
        status='complete', completed_at='2027-01-02T00:00:02+00:00',
        installed_release_changed=True, config_reconciled=True, pending_activation_unknown=False,
        phases=[{'name': 'admin-migrate', 'status': 'done', 'effect': {'known': True, 'changed': False}}],
        browser_engine={'state': 'absent'},
        hermes={'state': 'current', 'managed_changed': False},
    )
    tx.save()

    with tempfile.TemporaryDirectory(prefix='trial-src-v2-') as src_tmp:
        src_v2_root = pathlib.Path(src_tmp)
        shutil.copytree(src_kit, src_v2_root / 'kit', symlinks=False, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        shutil.copytree(work_root / 'docs', src_v2_root / 'docs', symlinks=False)
        (src_v2_root / 'VERSION').write_text('0.6.901\n', encoding='utf-8')
        broken_omctl = src_v2_root / 'kit/bin/omctl'
        broken_omctl.write_text('#!/bin/sh\necho "broken candidate omctl" >&2\nexit 99\n', encoding='utf-8')
        broken_omctl.chmod(0o755)

        trace: list[tuple[str, str]] = []
        stage_seen: list[str] = []
        real_fsync_tree = inst.fsync_tree
        real_exchange = inst.exchange_dirs
        real_fsync_dir = inst.fsync_directory
        real_path_rename = pathlib.Path.rename
        real_os_rename = inst.os.rename

        def obs_fsync_tree(path):
            trace.append(('fsync_tree', str(path)))
            return real_fsync_tree(path)

        def obs_exchange(a, b):
            trace.append(('exchange_dirs', f'{a}->{b}'))
            return real_exchange(a, b)

        def obs_fsync_dir(path):
            trace.append(('fsync_directory', str(path)))
            return real_fsync_dir(path)

        def obs_path_rename(self_p, target_p):
            res = real_path_rename(self_p, target_p)
            if stage_seen and str(self_p) == stage_seen[0] and pathlib.Path(target_p).name.startswith('.om-old-'):
                trace.append(('retire_rename', f'{self_p}->{target_p}'))
            return res

        def obs_os_rename(src_p, dst_p):
            res = real_os_rename(src_p, dst_p)
            if pathlib.Path(dst_p).parent == rollback and pathlib.Path(dst_p).name.startswith('kit-'):
                trace.append(('backup_rename', f'{src_p}->{dst_p}'))
            return res

        with (patch.object(lane, 'INSTALL_LANE_ENABLED', True),
              patch.object(inst, 'KIT', src_v2_root / 'kit'),
              patch.object(inst, 'confirm', return_value=None),
              patch.object(inst, 'release_document',
                           return_value={'schema_version': 1, 'version': '0.6.901', 'source_commit': 'b' * 40}),
              patch.object(inst, 'fsync_tree', side_effect=obs_fsync_tree),
              patch.object(inst, 'exchange_dirs', side_effect=obs_exchange),
              patch.object(inst, 'fsync_directory', side_effect=obs_fsync_dir),
              patch.object(pathlib.Path, 'rename', obs_path_rename),
              patch.object(inst.os, 'rename', side_effect=obs_os_rename)):
            prepared = lane.prepare(tx)

            def on_before_exchange(stage_p):
                stage_seen.append(str(stage_p))
                lane.record_candidate(prepared, stage_p)
                trace.append(('record_candidate', str(stage_p)))

            backup = inst._sync_source('dev', before_exchange=on_before_exchange)

    assert len(stage_seen) == 1, f'Expected single stage path, got {stage_seen}'
    stage_str = stage_seen[0]
    fsync_stage_i = next((i for i, (ev, arg) in enumerate(trace) if ev == 'fsync_tree' and arg == stage_str), None)
    record_cand_i = next((i for i, (ev, arg) in enumerate(trace) if ev == 'record_candidate' and arg == stage_str), None)
    exchange_i = next((i for i, (ev, _) in enumerate(trace) if ev == 'exchange_dirs'), None)
    retire_i = next((i for i, (ev, _) in enumerate(trace) if ev == 'retire_rename'), None)
    backup_rename_i = next((i for i, (ev, _) in enumerate(trace) if ev == 'backup_rename'), None)
    parent_after_ex_i = next(
        (i for i, (ev, arg) in enumerate(trace)
         if exchange_i is not None and retire_i is not None and exchange_i < i < retire_i
         and ev == 'fsync_directory' and arg == str(installed.parent)),
        None,
    )
    parent_after_retire_i = next(
        (i for i, (ev, arg) in enumerate(trace)
         if retire_i is not None and backup_rename_i is not None and retire_i < i < backup_rename_i
         and ev == 'fsync_directory' and arg == str(installed.parent)),
        None,
    )
    rollback_after_backup_i = next(
        (i for i, (ev, arg) in enumerate(trace)
         if backup_rename_i is not None and i > backup_rename_i
         and ev == 'fsync_directory' and arg == str(rollback)),
        None,
    )
    parent_after_backup_i = next(
        (i for i, (ev, arg) in enumerate(trace)
         if backup_rename_i is not None and i > backup_rename_i
         and ev == 'fsync_directory' and arg == str(installed.parent)),
        None,
    )
    assert None not in (
        fsync_stage_i, record_cand_i, exchange_i, parent_after_ex_i,
        retire_i, parent_after_retire_i, backup_rename_i,
        rollback_after_backup_i, parent_after_backup_i,
    ), f'Missing required production flush/rename step in _sync_source trace: {trace}'
    assert (
        fsync_stage_i < record_cand_i < exchange_i < parent_after_ex_i
        < retire_i < parent_after_retire_i < backup_rename_i
        < rollback_after_backup_i and backup_rename_i < parent_after_backup_i
    ), f'Production flush order violated in _sync_source trace: {trace}'
    assert backup is not None and backup.parent == rollback and backup.is_dir(), f'Expected retained prior in {rollback}, got {backup}'
    assert not list(installed.parent.glob('.om-old-*')), 'Leftover .om-old-* after retention'
    assert (installed / 'VERSION').read_text(encoding='utf-8').strip() == '0.6.901'

    # Also verify real lane.restore() flush ordering separately.
    _verify_restore_flush_order(lane, src_kit)

    # Prove candidate command is unusable and stop the trial service to simulate service failure.
    broken_run = subprocess.run(['/usr/local/bin/omctl', '--version'], capture_output=True, text=True)
    assert broken_run.returncode == 99, f'Expected broken candidate omctl rc=99, got {broken_run.returncode}'
    subprocess.run(['systemctl', 'stop', TRIAL_UNIT], check=True)
    assert subprocess.run(['systemctl', 'is-active', TRIAL_UNIT], capture_output=True, text=True).stdout.strip() != 'active'

    # 3. Part A (HOLD proof): forced failure with real AUTO_RETURN_ENABLED=False settles HOLD (no sweep-ready marker).
    lane.bind(prepared)
    loaded = lane.load()
    assert loaded is not None
    settled = lane.evaluate_and_settle(loaded, tx=tx, check_admission=lambda: ('fail', 'forced_box4_failure'))
    assert settled['status'] == 'HOLD', f'Expected HOLD with AUTO_RETURN_ENABLED=False, got {settled}'
    assert settled['reason'] == 'auto_return_disabled', f'Unexpected HOLD reason: {settled["reason"]!r}'
    assert lane.load()['highest_attempted_version'] == '0.6.901'
    assert not rel.RECORD.with_name(rel.SWEEP_READY_NAME).exists(), 'release-sweep-ready.json must not exist after HOLD'

    # 4. Part B (seeded existing-RESTORE-intent recovery proof): separately seed a RESTORE intent
    # and run the retained v1 copy directly via python3 -I without relying on candidate omctl.
    rec = lane.load()
    prior_sha = lane.digest((backup / 'lib/om_release_lane.py').read_bytes())
    rec.update(
        status='RESTORE',
        phase='RESTORE',
        reason='',
        restore={
            'state': 'restore_intent_recorded',
            'step': 'exchange',
            'installed_path': str(installed),
            'snapshot_path': str(backup),
            'failed_path': str(backup),
            'runner_path': str(backup),
            'runner_sha256': prior_sha,
            'runner_manifest_sha256': rec['prior']['manifest_sha256'],
            'recovery_command': f'sudo python3 -I {backup}/lib/om_release_lane.py recover --transaction {tx_id}',
            'prior_inode': lane._inode(backup),
            'candidate_inode': lane._inode(installed),
            'prior_manifest_sha256': rec['prior']['manifest_sha256'],
            'failed_manifest_sha256': rec['candidate']['manifest_sha256'],
            'checks': {},
            'units': [TRIAL_UNIT],
            'left_as_before': [],
            'unit_progress': {},
        },
    )
    lane.save(rec)

    recover_proc = subprocess.run(
        [sys.executable, '-I', str(backup / 'lib/om_release_lane.py'), 'recover', '--transaction', tx_id, '--json'],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if not recover_proc.stdout.strip():
        raise RuntimeError(f'recover produced no JSON output (rc={recover_proc.returncode}): {recover_proc.stderr}')
    recover_out = json.loads(recover_proc.stdout.strip().splitlines()[-1])
    assert (recover_out['status'], recover_out['code']) == ('FAILED_RESTORED', ''), (
        f'Expected FAILED_RESTORED, got {recover_out} (stderr={recover_proc.stderr})'
    )

    # 5. Verify restored v1 version, production managed ledger integrity, working command, and active service.
    assert (installed / 'VERSION').read_text(encoding='utf-8').strip() == '0.6.900'
    assert om_kit.INSTALL_FILES.is_file(), 'Production managed ledger missing after recovery'
    assert str(managed_conf) in json.loads(om_kit.INSTALL_FILES.read_text(encoding='utf-8'))
    assert managed_conf.read_text(encoding='utf-8') == 'trial=v1\n'
    failures_after, partial_after = om_kit.integrity(installed)
    assert (failures_after, partial_after) == ([], False), (
        f'Post-restore integrity failed: {failures_after}, partial={partial_after}'
    )
    restored_cmd = subprocess.run(['/usr/local/bin/omctl', '--help'], capture_output=True, text=True, timeout=30)
    assert restored_cmd.returncode == 0, f'Restored omctl failed: {restored_cmd.stderr}'
    svc_state = subprocess.run(['systemctl', 'is-active', TRIAL_UNIT], capture_output=True, text=True).stdout.strip()
    assert svc_state == 'active', f'Expected {TRIAL_UNIT} active after restore, got {svc_state!r}'
    print(
        'PASS box4: production flush ordering verified (_sync_source + restore); '
        'Part A forced failure settled HOLD (auto_return_disabled); '
        'Part B recovery of seeded RESTORE intent from retained prior restored v1, managed ledger integrity, omctl, and active service without candidate command.',
        flush=True,
    )


def reset_container_trial_state() -> None:
    """Clean container-only trial state between cases inside a single disposable container."""
    for unit in (TRIAL_UNIT, 'om-monitor.service', 'om-telegram-relay.service',
                 'om-release-recover.service', 'om-release-install.service'):
        subprocess.run(['systemctl', 'stop', unit], capture_output=True)
        subprocess.run(['systemctl', 'reset-failed', unit], capture_output=True)
        unit_file = pathlib.Path('/etc/systemd/system') / unit
        unit_file.unlink(missing_ok=True)
        dropin_dir = pathlib.Path('/etc/systemd/system') / (unit + '.d')
        if dropin_dir.exists():
            shutil.rmtree(dropin_dir)
    pathlib.Path('/etc/systemd/system/om-workloads.slice').unlink(missing_ok=True)
    subprocess.run(['systemctl', 'daemon-reload'], capture_output=True)
    for target in (
        pathlib.Path('/usr/local/lib/om'),
        pathlib.Path('/var/lib/om'),
        pathlib.Path('/etc/om'),
        pathlib.Path('/var/tmp/trial-orca-inbox'),
    ):
        if target.is_symlink() or target.is_file():
            target.unlink(missing_ok=True)
        elif target.exists():
            shutil.rmtree(target)
    for bin_file in (pathlib.Path('/usr/local/bin/omctl'), pathlib.Path('/usr/local/bin/orca-ide')):
        bin_file.unlink(missing_ok=True)
    for home_dir in pathlib.Path('/home').iterdir() if pathlib.Path('/home').is_dir() else ():
        for sub in ('.agents/skills/pod', '.claude/skills/pod', '.local/state/claude/skills/pod', '.local/bin/pod', '.local/share/pod', '.config/pod', '.local/state/pod'):
            p = home_dir / sub
            if p.is_symlink() or p.is_file(): p.unlink(missing_ok=True)
            elif p.exists(): shutil.rmtree(p)
    for name in list(sys.modules):
        if name == 'omctl' or name.startswith(('om_', 'omctl.')):
            sys.modules.pop(name, None)


def _install_failing_service(unit_name: str, description: str) -> None:
    unit_path = pathlib.Path('/etc/systemd/system') / unit_name
    unit_path.write_text(
        f'[Unit]\nDescription={description}\n\n'
        '[Service]\nType=oneshot\nExecStart=/usr/bin/false\nRestart=no\n',
        encoding='utf-8',
    )
    unit_path.chmod(0o644)


# ---------- Case: Box 5 (frozen ExecStopPost lead alert with Watch + Telegram relay broken) ----------

def run_case_box5(work_root: pathlib.Path) -> None:
    """Prove Box 5 of #168: frozen .pyz ExecStopPost mails the lead even when Watch, Telegram relay, and v2 kit fail."""
    prepare_container_host(work_root)
    installed = pathlib.Path('/usr/local/lib/om')
    src_kit = work_root / 'kit'
    install_kit_tree(src_kit, installed, version='0.6.900', commit='a' * 40)

    # Provide om-workloads.slice so systemd-run admits om-release-install.service cleanly.
    slice_path = pathlib.Path('/etc/systemd/system/om-workloads.slice')
    slice_path.write_text('[Unit]\nDescription=Trial workloads slice\n\n[Slice]\n', encoding='utf-8')
    slice_path.chmod(0o644)

    # Install Watch (om-monitor.service) and Telegram relay (om-telegram-relay.service) initially healthy.
    install_trial_service('om-monitor.service')
    install_trial_service('om-telegram-relay.service')

    sys.path.insert(0, str(installed / 'lib'))
    import om_core as core
    import om_release_jobs as jobs

    # Install a local Orca stub at /usr/local/bin/orca-ide recording lead mail as the owner user.
    inbox_dir = pathlib.Path('/var/tmp/trial-orca-inbox')
    inbox_dir.mkdir(parents=True, exist_ok=True)
    uid, gid = core.uidgid()
    os.chown(inbox_dir, uid, gid)
    inbox_dir.chmod(0o755)
    inbox_file = inbox_dir / 'inbox.json'

    orca_stub = pathlib.Path('/usr/local/bin/orca-ide')
    orca_stub.write_text(
        '#!/usr/bin/env python3\n'
        'import json, pathlib, sys\n'
        f'inbox = pathlib.Path({str(inbox_file)!r})\n'
        'args = sys.argv[1:]\n'
        'def opt(flag):\n'
        '    return args[args.index(flag) + 1] if flag in args and args.index(flag) + 1 < len(args) else None\n'
        'rows = json.loads(inbox.read_text(encoding="utf-8")) if inbox.exists() else []\n'
        'rows.append({"argv": args, "to": opt("--to"), "subject": opt("--subject"), "body": opt("--body")})\n'
        'inbox.write_text(json.dumps(rows, indent=2) + "\\n", encoding="utf-8")\n'
        'print(json.dumps({"ok": True, "id": "req_trial_box5", "_meta": {"runtimeId": "rt_trial_box5"}, '
        '"result": {"message": {"id": "msg_trial_box5"}}}))\n',
        encoding='utf-8',
    )
    orca_stub.chmod(0o755)

    # Queue the detached release job BEFORE the bad v2 swap so its frozen .pyz is built from good v1.
    lead_run = 'run_trial_lead_box5'
    bad_commit = 'b' * 40
    with jobs._admission('install'):
        job = jobs._queue('install', bad_commit, lead_run)
    pyz_path = jobs._record('install', job['id']).with_suffix('.pyz')
    assert pyz_path.is_file(), f'Expected frozen worker archive at {pyz_path}'

    # Break Watch, break Telegram relay, break installed omctl, AND corrupt installed om_admin_fam_pod.py on disk.
    _install_failing_service('om-monitor.service', 'Broken v2 Watch')
    _install_failing_service('om-telegram-relay.service', 'Broken v2 Telegram relay')
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', 'restart', 'om-monitor.service'], capture_output=True)
    subprocess.run(['systemctl', 'restart', 'om-telegram-relay.service'], capture_output=True)
    assert subprocess.run(['systemctl', 'is-failed', 'om-monitor.service'], capture_output=True, text=True).stdout.strip() == 'failed'
    assert subprocess.run(['systemctl', 'is-failed', 'om-telegram-relay.service'], capture_output=True, text=True).stdout.strip() == 'failed'

    broken_omctl = installed / 'bin/omctl'
    broken_omctl.write_text('#!/bin/sh\necho "FAIL: broken v2 installer" >&2\nexit 99\n', encoding='utf-8')
    broken_omctl.chmod(0o755)
    (installed / 'lib/om_admin_fam_pod.py').write_text('def broken(:\n', encoding='utf-8')

    # Submit via real systemd-run (ExecStopPost runs the frozen .pyz finish hook).
    submitted = jobs._submit(job)
    assert submitted.get('ok') is True, f'Failed to submit release job unit: {submitted}'

    deadline = time.monotonic() + 60
    final_job = None
    while time.monotonic() < deadline:
        rec = jobs._read(jobs._record('install', job['id']))
        unit_state = subprocess.run(['systemctl', 'is-active', jobs._unit('install')], capture_output=True, text=True).stdout.strip()
        if rec.get('mail') == 'msg_trial_box5' and unit_state not in ('active', 'activating', 'deactivating'):
            final_job = rec
            break
        time.sleep(0.5)

    assert final_job is not None, (
        f'Frozen ExecStopPost did not confirm lead mail within timeout; job={jobs._read(jobs._record("install", job["id"]))}'
    )
    assert final_job['state'] == 'failed', f'Expected failed job state, got {final_job}'
    assert final_job.get('child_exit') == 99, f'Expected broken installer child_exit 99, got {final_job}'
    assert final_job['mail'] == 'msg_trial_box5', f'Expected confirmed mail receipt, got {final_job}'
    assert inbox_file.is_file(), 'Local Orca stub received no call for help'
    messages = json.loads(inbox_file.read_text(encoding='utf-8'))
    assert len(messages) == 1, f'Expected exactly one lead mail, got {messages}'
    msg = messages[0]
    assert msg['to'] == 'run:' + lead_run, f'Unexpected mail recipient: {msg}'
    assert '--type' in msg['argv'] and msg['argv'][msg['argv'].index('--type') + 1] == 'handoff', (
        f'Expected wake handoff mail, got {msg["argv"]}'
    )
    assert 'failed' in (msg['subject'] or '').lower(), f'Unexpected mail subject: {msg}'
    assert bad_commit in (msg['body'] or ''), f'Expected commit in mail body: {msg}'
    assert 'broken v2 installer' in (msg['body'] or ''), f'Expected broken installer failure marker in body: {msg}'
    print(
        'PASS box5: broken Watch, broken Telegram relay, broken omctl, and broken installed om_admin_fam_pod.py; '
        'frozen .pyz ExecStopPost still delivered the lead call for help.',
        flush=True,
    )


# ---------- Case: Box 7 (forced auto-return, missing/broken/repaired settings, bounded boot resume) ----------

def run_case_box7(work_root: pathlib.Path) -> None:
    """Prove Box 7 of #168: auto-return, settings preservation, and bounded one-try boot resume."""
    prepare_container_host(work_root)
    installed = pathlib.Path('/usr/local/lib/om')
    rollback = pathlib.Path('/var/lib/om/rollback')
    src_kit = work_root / 'kit'

    # 1. Install clean v1, production managed file + ledger, active service, and dormant om-release-recover.service.
    install_kit_tree(src_kit, installed, version='0.6.900', commit='a' * 40)
    install_trial_service(TRIAL_UNIT)
    recover_unit = pathlib.Path('/etc/systemd/system/om-release-recover.service')
    recover_unit.write_text((src_kit / 'templates/om-release-recover.service').read_text(encoding='utf-8'), encoding='utf-8')
    recover_unit.chmod(0o644)
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    enabled_out = subprocess.run(['systemctl', 'is-enabled', 'om-release-recover.service'], capture_output=True, text=True).stdout.strip()
    assert enabled_out == 'disabled', f'Expected om-release-recover.service disabled by default, got {enabled_out!r}'

    sys.path.insert(0, str(installed / 'lib'))
    import om_kit
    import om_release as rel
    import om_release_lane as lane

    assert lane.INSTALL_LANE_ENABLED is True, 'INSTALL_LANE_ENABLED must be True for #530 switch'
    assert lane.AUTO_RETURN_ENABLED is False, 'AUTO_RETURN_ENABLED must default False'
    assert lane.BOOT_RESUME_ENABLED is False, 'BOOT_RESUME_ENABLED must default False'

    managed_conf = pathlib.Path('/etc/om/trial-managed.conf')
    install_managed_file(managed_conf, 'trial=v1\n', om_kit.INSTALL_FILES)
    owner_note = pathlib.Path('/etc/om/owner-later-edit.conf')
    owner_note.write_text('owner_edit=preserve_me\n', encoding='utf-8')

    # 2. Swap to broken v2 (keeping verified v1 snapshot at rollback/kit-1) and force automatic return in-container.
    tx_id = '7' * 32
    tx = rel.Transaction(
        tx_id, 'dev', '2027-01-02T00:00:00+00:00',
        from_version='0.6.900', to_version='0.6.901', source_commit='b' * 40,
        status='complete', completed_at='2027-01-02T00:00:02+00:00',
        installed_release_changed=True, config_reconciled=True, pending_activation_unknown=False,
        phases=[{'name': 'admin-migrate', 'status': 'done', 'effect': {'known': True, 'changed': False}}],
        browser_engine={'state': 'absent'},
        hermes={'state': 'current', 'managed_changed': False},
    )
    tx.save()

    snap = rollback / 'kit-1'
    with patch.object(lane, 'INSTALL_LANE_ENABLED', True):
        prepared = lane.prepare(tx)
    shutil.copytree(installed, snap, symlinks=False)
    install_kit_tree(src_kit, installed, version='0.6.901', commit='b' * 40, break_omctl=True)
    with patch.object(lane, 'INSTALL_LANE_ENABLED', True):
        lane.record_candidate(prepared, installed)
        lane.bind(prepared)

    # Enable automatic return ONLY inside this disposable container via in-process patch (never an env var).
    with (patch.object(lane, 'INSTALL_LANE_ENABLED', True),
          patch.object(lane, 'AUTO_RETURN_ENABLED', True)):
        settled = lane.evaluate_and_settle(
            lane.load(),
            tx=tx,
            check_command=lambda: ('fail', 'candidate_command_failed'),
            check_admission=lambda: ('fail', 'capabilities_admission_failed'),
        )
    assert settled['status'] == 'RESTORE' and settled['recovery'] == 'restore_intent_recorded', (
        f'Expected forced auto-return to enter RESTORE, got {settled}'
    )

    # 3. Starting om-release-recover.service while BOOT_RESUME_ENABLED=False must be a clean no-op.
    noop = subprocess.run(['systemctl', 'start', 'om-release-recover.service'], capture_output=True, text=True)
    assert noop.returncode == 0, f'Expected no-op exit 0 when BOOT_RESUME_ENABLED=False: {noop.stderr}'
    rec_after_noop = lane.load()
    assert rec_after_noop['status'] == 'RESTORE' and 'boot_resume_attempts' not in rec_after_noop, (
        f'Expected no mutation when BOOT_RESUME_ENABLED=False, got {rec_after_noop}'
    )

    # 4. Enable BOOT_RESUME_ENABLED ONLY in the disposable container's broken v2 copy (retained v1 snapshot untouched).
    v2_lane = installed / 'lib/om_release_lane.py'
    v2_text = v2_lane.read_text(encoding='utf-8')
    assert 'BOOT_RESUME_ENABLED = False' in v2_text
    v2_lane.write_text(v2_text.replace('BOOT_RESUME_ENABLED = False', 'BOOT_RESUME_ENABLED = True', 1), encoding='utf-8')

    # 5. Missing settings.toml: both retained recover CLI (from rollback/kit-1, outside /usr/local/lib/om)
    # and enabled boot-resume CLI/service stop cleanly with settings_unreadable without substituting defaults
    # or consuming boot_resume_attempts.
    settings_path = pathlib.Path('/etc/om/settings.toml')
    saved_settings = settings_path.read_text(encoding='utf-8')
    journal_before_faults = lane.RECORD.read_text(encoding='utf-8')
    settings_path.unlink()

    rec_missing_cli = subprocess.run(
        ['/usr/bin/python3', '-I', str(snap / 'lib/om_release_lane.py'), 'recover', '--transaction', tx_id, '--json'],
        capture_output=True, text=True, timeout=60,
    )
    assert rec_missing_cli.returncode == 1, f'Expected retained recover exit 1 on missing settings: {rec_missing_cli.stderr}'
    rec_missing_json = json.loads(rec_missing_cli.stdout.strip().splitlines()[-1])
    assert (rec_missing_json['status'], rec_missing_json['code']) == ('RESTORE', 'settings_unreadable'), (
        f'Expected RESTORE settings_unreadable from retained recover, got {rec_missing_json}'
    )
    br_missing_cli = subprocess.run(
        ['/usr/bin/python3', '-I', str(v2_lane), 'boot-resume', '--json'],
        capture_output=True, text=True, timeout=60,
    )
    assert br_missing_cli.returncode == 1, f'Expected boot-resume exit 1 on missing settings: {br_missing_cli.stderr}'
    br_missing_json = json.loads(br_missing_cli.stdout.strip().splitlines()[-1])
    assert (br_missing_json['status'], br_missing_json['code']) == ('RESTORE', 'settings_unreadable'), (
        f'Expected RESTORE settings_unreadable from boot-resume, got {br_missing_json}'
    )
    missing_res = subprocess.run(['systemctl', 'start', 'om-release-recover.service'], capture_output=True, text=True)
    assert missing_res.returncode != 0, 'Expected boot resume service to stop cleanly on missing settings.toml'
    assert not settings_path.exists(), 'Recovery must never substitute saved settings for missing settings.toml'
    assert not pathlib.Path('/etc/systemd/system/om-release-recover.service.d').exists(), 'No unit extensions allowed'
    assert lane.RECORD.read_text(encoding='utf-8') == journal_before_faults
    rec_missing = lane.load()
    assert rec_missing['status'] == 'RESTORE' and rec_missing.get('boot_resume_attempts', 0) == 0, (
        f'Missing settings must leave RESTORE untouched without burning attempt: {rec_missing}'
    )

    # 6. Broken settings.toml (owner edit): both retained recover CLI and enabled boot-resume CLI/service
    # stop cleanly with settings_unreadable without overwriting owner's broken file or burning attempt.
    broken_owner_settings = '# owner edit in progress\nbroken = [invalid\n'
    settings_path.write_text(broken_owner_settings, encoding='utf-8')
    rec_broken_cli = subprocess.run(
        ['/usr/bin/python3', '-I', str(snap / 'lib/om_release_lane.py'), 'recover', '--transaction', tx_id, '--json'],
        capture_output=True, text=True, timeout=60,
    )
    assert rec_broken_cli.returncode == 1, f'Expected retained recover exit 1 on broken settings: {rec_broken_cli.stderr}'
    rec_broken_json = json.loads(rec_broken_cli.stdout.strip().splitlines()[-1])
    assert (rec_broken_json['status'], rec_broken_json['code']) == ('RESTORE', 'settings_unreadable'), (
        f'Expected RESTORE settings_unreadable from retained recover, got {rec_broken_json}'
    )
    br_broken_cli = subprocess.run(
        ['/usr/bin/python3', '-I', str(v2_lane), 'boot-resume', '--json'],
        capture_output=True, text=True, timeout=60,
    )
    assert br_broken_cli.returncode == 1, f'Expected boot-resume exit 1 on broken settings: {br_broken_cli.stderr}'
    br_broken_json = json.loads(br_broken_cli.stdout.strip().splitlines()[-1])
    assert (br_broken_json['status'], br_broken_json['code']) == ('RESTORE', 'settings_unreadable'), (
        f'Expected RESTORE settings_unreadable from boot-resume, got {br_broken_json}'
    )
    broken_res = subprocess.run(['systemctl', 'start', 'om-release-recover.service'], capture_output=True, text=True)
    assert broken_res.returncode != 0, 'Expected boot resume service to stop cleanly on broken settings.toml'
    assert settings_path.read_text(encoding='utf-8') == broken_owner_settings, (
        'Recovery must never overwrite a broken or owner-edited settings.toml'
    )
    assert lane.RECORD.read_text(encoding='utf-8') == journal_before_faults
    rec_broken = lane.load()
    assert rec_broken['status'] == 'RESTORE' and rec_broken.get('boot_resume_attempts', 0) == 0, (
        f'Broken settings must leave RESTORE untouched without burning attempt: {rec_broken}'
    )

    # 7. Repair settings.toml with a distinct valid owner edit -> real systemctl start om-release-recover.service
    # completes recovery once while preserving the owner's distinct settings edit!
    repaired_owner_settings = saved_settings.rstrip('\n') + '\n# owner-repaired-box7\n'
    settings_path.write_text(repaired_owner_settings, encoding='utf-8')
    resumed = subprocess.run(['systemctl', 'start', 'om-release-recover.service'], capture_output=True, text=True)
    assert resumed.returncode == 0, f'Expected repaired boot resume to succeed: {resumed.stderr}'
    rec_done = lane.load()
    assert rec_done['status'] == 'FAILED_RESTORED' and rec_done.get('boot_resume_attempts') == 1, (
        f'Expected FAILED_RESTORED with boot_resume_attempts=1, got {rec_done}'
    )
    assert (installed / 'VERSION').read_text(encoding='utf-8').strip() == '0.6.900'
    assert settings_path.read_text(encoding='utf-8') == repaired_owner_settings
    assert owner_note.read_text(encoding='utf-8') == 'owner_edit=preserve_me\n'
    assert om_kit.integrity(installed) == ([], False)
    assert subprocess.run(['/usr/local/bin/omctl', '--help'], capture_output=True, text=True, timeout=30).returncode == 0
    assert subprocess.run(['systemctl', 'is-active', TRIAL_UNIT], capture_output=True, text=True).stdout.strip() == 'active'
    assert not pathlib.Path('/etc/systemd/system/om-release-recover.service.d').exists()

    # 8. Strict one-try bound: a RESTORE record already at boot_resume_attempts=1 settles HOLD (boot_resume_exhausted).
    exhausted_rec = dict(rec_missing, boot_resume_attempts=1)
    lane.save(exhausted_rec)
    with patch.object(lane, 'BOOT_RESUME_ENABLED', True):
        bound_res = lane.boot_resume()
    assert bound_res['status'] == 'HOLD' and bound_res['reason'] == 'boot_resume_exhausted', (
        f'Expected strict one-try bound HOLD (boot_resume_exhausted), got {bound_res}'
    )
    print(
        'PASS box7: om-release-recover.service disabled & no-op while off; forced auto-return entered RESTORE; '
        'missing/broken settings stopped cleanly without overwriting owner edits; repaired boot resume restored v1 once '
        'and strict one-try bound settled HOLD (boot_resume_exhausted) on repeat.',
        flush=True,
    )


def _seed_standalone_pod(home: pathlib.Path, src_pod: pathlib.Path, uid: int, gid: int, *, version: str = '0.23.115') -> None:
    import om_pod_install as pi
    paths = pi.resolve_paths(home, env={})
    canon, clink, launcher, receipt = paths['canonical'], paths['claude_link'], paths['launcher'], paths['receipt']
    shutil.copytree(src_pod, canon, symlinks=False, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    (canon / 'VERSION').write_text(version + '\n', encoding='ascii')
    (canon / 'scripts/pod.py').chmod(0o755)
    clink.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(os.path.relpath(canon, clink.parent), clink, target_is_directory=True)
    launcher.parent.mkdir(parents=True, exist_ok=True)
    lbytes = f'#!/bin/sh\n# pod-launcher\nexec /usr/bin/python3 -I -B "{canon}/scripts/pod.py" "$@"\n'.encode('utf-8')
    launcher.write_bytes(lbytes)
    launcher.chmod(0o755)
    raw = {rel: data for rel, (data, _) in pi._walk_pod_tree(canon, strict_modes=False).items()}
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(json.dumps({
        'schema': 'pod-install/v1', 'status': 'installed', 'previous': None,
        'target': {'version': version, 'digest': pi.bundle_digest_from_map(raw)},
        'launcher': str(launcher), 'launcher_digest': hashlib.sha256(lbytes).hexdigest(),
    }, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    receipt.chmod(0o600)
    for cur, dirs, files in os.walk(home):
        os.chown(cur, uid, gid)
        for name in [*dirs, *files]: os.lchown(os.path.join(cur, name), uid, gid)


def run_case_pod_return(work_root: pathlib.Path) -> None:
    """Prove #494 as real root in Arch+systemd: as_owner two-pipe handshake, busy return, late retries, and SIGKILL after proceed."""
    prepare_container_host(work_root)
    installed, rollback, src_kit = pathlib.Path('/usr/local/lib/om'), pathlib.Path('/var/lib/om/rollback'), work_root / 'kit'
    install_kit_tree(src_kit, installed, version='0.6.900', commit='a' * 40, tree='1' * 40, manifest_digest='2' * 64, pod_version='0.6.900')
    install_trial_service(TRIAL_UNIT)
    sys.path.insert(0, str(installed / 'lib'))
    import om_core as c, om_pod_install as pi, om_release as rel, om_release_lane as lane
    assert lane.POD_PLACE_ENABLED is True
    owner_pw = pwd.getpwnam(c.OWNER)
    uid, gid, home = owner_pw.pw_uid, owner_pw.pw_gid, pathlib.Path(owner_pw.pw_dir)
    _seed_standalone_pod(home, src_kit / 'lib/pod', uid, gid, version='0.23.115')
    cfg = home / '.config/pod/config.yaml'; cfg.parent.mkdir(parents=True, exist_ok=True); cfg.write_text('schema: pod/v2\n', encoding='utf-8')
    jlog = home / '.local/state/pod/objectives/example/j1.jsonl'; jlog.parent.mkdir(parents=True, exist_ok=True); jlog.write_text('{"n":0}\n', encoding='utf-8')
    for p in (cfg.parent, cfg, jlog.parent.parent.parent, jlog.parent.parent, jlog.parent, jlog): os.chown(p, uid, gid)

    def _run_as_user(cmd: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(['setpriv', f'--reuid={uid}', f'--regid={gid}', '--init-groups', '--', *cmd],
                              cwd=str(home), env={'HOME': str(home), 'PATH': '/usr/bin:/bin'}, capture_output=True, text=True, timeout=20)

    # 1. Real root snapshot (0750/0640 root:owner_gid), place_pod via real om_core.as_owner + two-pipe handshake, then busy return.
    tx1_id = '6' * 32
    tx1 = rel.Transaction(tx1_id, 'dev', '2027-01-02T00:00:00+00:00', from_version='0.6.900', to_version='0.6.901',
                          source_commit='b' * 40, status='complete', completed_at='2027-01-02T00:00:02+00:00',
                          installed_release_changed=True, config_reconciled=True, pending_activation_unknown=False,
                          phases=[{'name': 'admin-migrate', 'status': 'done', 'effect': {'known': True, 'changed': False}}],
                          browser_engine={'state': 'absent'}, hermes={'state': 'current', 'managed_changed': False})
    tx1.save()
    snap1 = rollback / 'kit-1'
    with patch.object(lane, 'INSTALL_LANE_ENABLED', True), patch.object(lane, 'POD_PLACE_ENABLED', True):
        prep1 = lane.prepare(tx1)
        pod_snap = lane.snapshot_pod_prior(prep1[0], home=home, current_release_root=installed, env={}, owner_uid=uid, owner_gid=gid, machine_lock_version='0.23.115')
        assert os.lstat(pod_snap['snapshot_path']).st_gid == gid and (os.lstat(pod_snap['snapshot_path']).st_mode & 0o777) == 0o750
        shutil.copytree(installed, snap1, symlinks=False)
        install_kit_tree(src_kit, installed, version='0.6.901', commit='b' * 40, tree='3' * 40, manifest_digest='4' * 64, pod_version='0.6.901', break_omctl=True)
        lane.record_candidate(prep1, installed); lane.bind(prep1)
        assert pod_snap['snapshot_path'] in lane.rollback_dependencies(rollback)
        rec1 = lane.load()
        placed1 = lane.place_pod(rec1, installed)
        ver1 = _run_as_user([str(home / '.local/bin/pod'), '--version'])
        assert placed1['pod']['state'] == 'placed' and ver1.stdout.strip() == '0.6.901', f'place_pod failed: {placed1} / ver={ver1.returncode}:{ver1.stdout!r}:{ver1.stderr!r}'
        stale_att = {'transaction_id': tx1_id, 'attempt_id': rec1['pod']['attempt_id'], 'phase': 'place', 'current_release_root': str(installed)}
        cfg.write_text('schema: pod/v2\n# owner-v2-edit\n', encoding='utf-8'); os.chown(cfg, uid, gid)
        jlog.write_text('{"n":0}\n{"n":1}\n', encoding='utf-8'); os.chown(jlog, uid, gid)
        with patch.object(lane, 'AUTO_RETURN_ENABLED', True):
            settled1 = lane.evaluate_and_settle(rec1, tx=tx1, check_command=lambda: ('fail', 'candidate_command_failed'), check_admission=lambda: ('fail', 'capabilities_admission_failed'))
        assert settled1['status'] == 'RESTORE'
        # Start a real busy owner process inside Pod dir before recover -> OS returns immediately, Pod waits without killing caller.
        holder = subprocess.Popen(['setpriv', f'--reuid={uid}', f'--regid={gid}', '--init-groups', '--', '/usr/bin/python3', '-IB', '-c', 'import sys; print("LIVE", flush=True); sys.stdin.readline()'],
                                  cwd=str(home / '.agents/skills/pod'), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            assert holder.stdout.readline().strip() == 'LIVE'
            rec_res = lane.recover(tx1_id, kit=snap1)
            assert rec_res['status'] == 'RESTORE' and (installed / 'VERSION').read_text(encoding='utf-8').strip() == '0.6.900'
            assert _run_as_user(['/usr/local/bin/omctl', '--help']).returncode == 0
            st_wait = lane.pod_status()
            assert st_wait['state'] == 'waiting_restore' and st_wait['status_text'] == 'OS is back, Pod not yet' and st_wait['blocker']['pid'] == holder.pid
            assert holder.poll() is None and st_wait['first_deferred_at']
            try: lane.prepare(tx1); raise AssertionError('new install must block while Pod waits')
            except lane.LaneHold as exc: assert str(exc) == 'pod_placement_pending'
            with patch.object(lane, 'BOOT_RESUME_ENABLED', True):
                br = lane.boot_resume()
            assert br['status'] == 'RESTORE' and lane.load().get('boot_resume_attempts', 0) == 0
            # Late forward retry delivered TWICE after return -> superseded, zero writes both times.
            for _ in range(2):
                sup = lane.place_pod(lane.load(), snap1, attempt=stale_att)
                assert sup['pod_result']['action'] == 'superseded' and sup['pod_result']['written'] is False
        finally:
            holder.stdin.write('EXIT\n'); holder.stdin.flush(); holder.communicate(timeout=10)
        done_res = lane.resume_pod()
        assert done_res['status'] == 'FAILED_RESTORED' and done_res['pod']['state'] == 'restored'
        assert _run_as_user([str(home / '.local/bin/pod'), '--version']).stdout.strip() == '0.23.115'
        assert '# owner-v2-edit' in cfg.read_text(encoding='utf-8') and '{"n":1}' in jlog.read_text(encoding='utf-8')

    # 2. old -> new -> old -> same new + SIGKILL parent right after "proceed" -> unfinished -> resume_pod finishes cleanly.
    tx2_id = '7' * 32
    tx2 = rel.Transaction(tx2_id, 'dev', '2027-01-02T00:01:00+00:00', from_version='0.6.900', to_version='0.6.901',
                          source_commit='b' * 40, status='complete', completed_at='2027-01-02T00:01:02+00:00',
                          installed_release_changed=True, config_reconciled=True, pending_activation_unknown=False,
                          phases=[{'name': 'admin-migrate', 'status': 'done', 'effect': {'known': True, 'changed': False}}],
                          browser_engine={'state': 'absent'}, hermes={'state': 'current', 'managed_changed': False})
    tx2.save()
    snap2 = rollback / 'kit-2'
    with patch.object(lane, 'INSTALL_LANE_ENABLED', True), patch.object(lane, 'POD_PLACE_ENABLED', True):
        prep2 = lane.prepare(tx2)
        lane.snapshot_pod_prior(prep2[0], home=home, current_release_root=installed, env={}, owner_uid=uid, owner_gid=gid, machine_lock_version='0.23.115')
        shutil.copytree(installed, snap2, symlinks=False)
        install_kit_tree(src_kit, installed, version='0.6.901', commit='b' * 40, tree='3' * 40, manifest_digest='4' * 64, pod_version='0.6.901')
        lane.record_candidate(prep2, installed); lane.bind(prep2)
        rec2 = lane.load(); rec2.update(status='ACCEPT', phase='ACCEPT'); lane.save(rec2)
        killer_code = (
            'import pathlib, subprocess, sys, time\n'
            'sys.path.insert(0, "/usr/local/lib/om/lib")\n'
            'import om_pod_install as pi, om_release_lane as lane\n'
            'lane.POD_PLACE_ENABLED = True\n'
            'orig_popen, orig_write, child_pid = subprocess.Popen, pi._write_all_fd, [0]\n'
            'def wrap_popen(*a, **k): p = orig_popen(*a, **k); child_pid[0] = p.pid; return p\n'
            'def wrap_write(fd, data):\n'
            '    orig_write(fd, data)\n'
            '    if b"proceed" in data: print(f"PROCEEDED {child_pid[0]}", flush=True); time.sleep(60)\n'
            'subprocess.Popen, pi._write_all_fd = wrap_popen, wrap_write\n'
            'lane.place_pod(lane.load(), pathlib.Path("/usr/local/lib/om"))\n'
        )
        parent_p = subprocess.Popen(['/usr/bin/python3', '-IB', '-c', killer_code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        line = parent_p.stdout.readline().strip()
        assert line.startswith('PROCEEDED '), f'Expected PROCEEDED marker, got {line!r}: {parent_p.stderr.read()}'
        helper_pid = int(line.split()[1])
        os.kill(parent_p.pid, signal.SIGKILL); parent_p.wait(timeout=10)
        try: os.kill(helper_pid, signal.SIGKILL)
        except ProcessLookupError: pass
        time.sleep(0.3)
        st_unf = lane.pod_status()
        assert st_unf['state'] == 'unfinished' and st_unf['status_text'] == 'unfinished', f'Expected unfinished, got {st_unf}'
        res_fin = lane.resume_pod()
        assert res_fin['status'] == 'COMPLETE' and res_fin['pod']['state'] == 'placed'
        assert _run_as_user([str(home / '.local/bin/pod'), '--version']).stdout.strip() == '0.6.901'
        # 3. Manual offline way back from COMPLETE: restore-pod -> recurring resume_pod() stays on old Pod -> prior OS restore.
        man = subprocess.run(
            ['/usr/bin/python3', '-I', str(installed / 'lib/om_release_lane.py'), 'restore-pod',
             '--transaction', tx2_id, '--json'],
            capture_output=True, text=True, timeout=60,
        )
        assert man.returncode == 0, f'restore-pod failed: {man.returncode} {man.stdout} {man.stderr}'
        man_doc = json.loads(man.stdout)
        assert man_doc['code'] == 'pod_restored' and man_doc['pod']['state'] == 'restored', man_doc
        assert _run_as_user([str(home / '.local/bin/pod'), '--version']).stdout.strip() == '0.23.115'
        # Recurring check between restore-pod and OS return must NOT re-place 0.6.901.
        noop_retry = lane.resume_pod()
        assert noop_retry['code'] == 'no_pending_pod', f'resume_pod must respect restored state: {noop_retry}'
        assert _run_as_user([str(home / '.local/bin/pod'), '--version']).stdout.strip() == '0.23.115'
        # Idempotent repeat of restore-pod succeeds cleanly.
        man2 = subprocess.run(
            ['/usr/bin/python3', '-I', str(installed / 'lib/om_release_lane.py'), 'restore-pod',
             '--transaction', tx2_id, '--json'],
            capture_output=True, text=True, timeout=60,
        )
        assert man2.returncode == 0 and json.loads(man2.stdout)['code'] == 'already_restored', man2.stdout + man2.stderr
        # Restore prior OS kit offline (simulating repair_os) -> exact old pair (0.6.900 + standalone 0.23.115) intact.
        om_install_mod = __import__('om_install')
        om_install_mod.exchange_dirs(installed, snap2)
        assert (installed / 'VERSION').read_text(encoding='utf-8').strip() == '0.6.900'
        assert _run_as_user([str(home / '.local/bin/pod'), '--version']).stdout.strip() == '0.23.115'
        assert json.loads((home / '.local/share/pod/install.json').read_text(encoding='utf-8'))['schema'] == 'pod-install/v1'
        assert '# owner-v2-edit' in cfg.read_text(encoding='utf-8') and '{"n":1}' in jlog.read_text(encoding='utf-8')
    print('PASS pod-return: real root as_owner handshake, busy return without killing caller, boot_resume no-burn, late retry x2 superseded, SIGKILL after proceed -> unfinished -> resumed COMPLETE, and manual restore-pod -> resume_pod no-op -> OS return keeps prior pair.', flush=True)
    if pathlib.Path('/rehearsal/rehearsal-meta.json').is_file():
        reset_container_trial_state()
        run_case_exact_pair_switch(work_root)


# ---------- Exact-pair switch rehearsal (#530): published prior OS + standalone Pod 0.23.115 -> candidate -> back ----------

REHEARSAL_PRIOR_TAG = 'v0.6.643'
REHEARSAL_PRIOR_VERSION = '0.6.643'
REHEARSAL_PRIOR_COMMIT = '5aa9b097cbf040284f0fe146c6df80bce4d73e9e'
REHEARSAL_PRIOR_ARCHIVE_URL = f'https://github.com/j3w1/os/releases/download/{REHEARSAL_PRIOR_TAG}/os-{REHEARSAL_PRIOR_VERSION}.tar.gz'
REHEARSAL_PRIOR_ARCHIVE_SHA256 = '39c30b1422208a1eda0e81e2f62311eaa991deae359e5df9243290f347eb8d36'
REHEARSAL_CANDIDATE_VERSION = '0.6.644'
REHEARSAL_POD_COMMIT = '27b88a53a33bd16c5dfcfee460bba7592db54d9e'
REHEARSAL_POD_VERSION = '0.23.115'
REHEARSAL_POD_BUNDLE_DIGEST = '97e4d4abe7db92ff68573ae07f98301ab5aa83f61a55bea4ac0a07aa8bb574c8'
REHEARSAL_POD_TARBALL_URL = f'https://codeload.github.com/j3w1/pod/tar.gz/{REHEARSAL_POD_COMMIT}'

REHEARSAL_STUBS_NAMED = [
    'container host-hardware systemd stubs: NetworkManager.service, vmtoolsd.service, tailscaled.service, sshd.service, fstrim.service, fstrim.timer (exact set from tools/build-release.py)',
    'container Orca binary placeholder: /opt/orca/current/AppRun (exit 0; exact placeholder from tools/build-release.py)',
    'container-only om_release.check_seat_admission stub (returns passed seat inventory because archlinux:base has no live Orca/provider daemons; fails with RuntimeError if ever loaded outside GITHUB_ACTIONS=true + RUNNER_ENVIRONMENT=github-hosted + /run/os-release-return-trial-container)',
    'container-only om_release.install_browser_engine stub (skips offline npm playwright download while container network is physically disconnected)',
]


def _sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def _download_verified(url: str, dest: pathlib.Path, *, expected_sha256: str | None = None) -> str:
    req = urllib.request.Request(url, headers={'User-Agent': 'os-rehearsal/1'})
    with urllib.request.urlopen(req, timeout=120) as resp, dest.open('wb') as out:
        shutil.copyfileobj(resp, out)
    got = _sha256_file(dest)
    if expected_sha256 and got != expected_sha256:
        raise RuntimeError(f'Downloaded archive SHA256 mismatch for {url}: got {got}, expected {expected_sha256}')
    return got


def _prepare_rehearsal_bundle(work_root: pathlib.Path) -> pathlib.Path:
    """On the outer GitHub-hosted runner, pre-fetch verified prior OS + Pod 0.23.115 and build candidate archive."""
    out_dir = pathlib.Path(tempfile.mkdtemp(prefix='os-rehearsal-'))
    prior_archive = out_dir / f'os-{REHEARSAL_PRIOR_VERSION}.tar.gz'
    prior_sha = _download_verified(
        REHEARSAL_PRIOR_ARCHIVE_URL, prior_archive, expected_sha256=REHEARSAL_PRIOR_ARCHIVE_SHA256,
    )
    pod_tarball = out_dir / f'pod-{REHEARSAL_POD_VERSION}.tar.gz'
    pod_tar_sha = _download_verified(REHEARSAL_POD_TARBALL_URL, pod_tarball)

    cand_commit = subprocess.run(
        ['git', '-C', str(work_root), 'rev-parse', 'HEAD'],
        capture_output=True, text=True, check=True, timeout=30,
    ).stdout.strip()
    cand_archive = out_dir / f'os-{REHEARSAL_CANDIDATE_VERSION}.tar.gz'
    subprocess.run(
        [sys.executable, '-B', str(work_root / 'tools/build-release.py'), 'build-archive',
         '--commit', cand_commit, '--version', REHEARSAL_CANDIDATE_VERSION, '--out', str(cand_archive)],
        check=True, timeout=180,
    )
    cand_sha = _sha256_file(cand_archive)
    meta = {
        'prior_tag': REHEARSAL_PRIOR_TAG,
        'prior_version': REHEARSAL_PRIOR_VERSION,
        'prior_commit': REHEARSAL_PRIOR_COMMIT,
        'prior_archive': prior_archive.name,
        'prior_archive_sha256': prior_sha,
        'pod_commit': REHEARSAL_POD_COMMIT,
        'pod_version': REHEARSAL_POD_VERSION,
        'pod_tarball': pod_tarball.name,
        'pod_tarball_sha256': pod_tar_sha,
        'pod_bundle_digest': REHEARSAL_POD_BUNDLE_DIGEST,
        'candidate_version': REHEARSAL_CANDIDATE_VERSION,
        'candidate_commit': cand_commit,
        'candidate_archive': cand_archive.name,
        'candidate_archive_sha256': cand_sha,
    }
    (out_dir / 'rehearsal-meta.json').write_text(json.dumps(meta, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    return out_dir


def _policy_digest(installed: pathlib.Path) -> str:
    h = hashlib.sha256()
    docs_root = installed / 'docs'
    assert docs_root.is_dir(), f'Installed docs missing at {docs_root}'
    for p in sorted(docs_root.rglob('*')):
        if p.is_file():
            rel = p.relative_to(installed).as_posix()
            data = p.read_bytes()
            h.update(rel.encode() + b'\0' + len(data).to_bytes(8, 'big') + data)
    return h.hexdigest()


def _extract_repair_os_script(maintain_md: pathlib.Path) -> str:
    text = maintain_md.read_text(encoding='utf-8')
    m = re.search(
        r'```bash\n(?:cd / && umask 022\n)?(repair_os\(\) \{.*?^\})\n(?:repair_os\n)?```',
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert m, f'Could not extract repair_os() from {maintain_md}'
    return 'cd / && umask 022\n' + m.group(1)


def _stage_protected_release_from_archive(
    archive: pathlib.Path,
    *,
    expected_sha256: str,
    expected_commit: str,
    expected_version: str,
    state: str = 'verified',
    base_release: dict | None = None,
) -> tuple[str, pathlib.Path, dict]:
    actual_sha = _sha256_file(archive)
    assert actual_sha == expected_sha256, f'Archive sha256 mismatch: {actual_sha} != {expected_sha256}'
    base = pathlib.Path('/var/lib/om/release-src')
    base.mkdir(parents=True, exist_ok=True)
    os.chmod(base, 0o755)
    folder_name = f'{expected_commit[:12]}-{time.time_ns()}'
    folder = base / folder_name
    folder.mkdir(mode=0o700)
    with tarfile.open(archive, 'r:gz') as tar:
        tar.extractall(folder, filter='data')
    tree = folder / 'tree'
    (folder / f'os-{expected_version}').rename(tree)
    for cur, dirs, files in os.walk(tree):
        cp = pathlib.Path(cur)
        os.chmod(cp, 0o755)
        for name in files:
            fp = cp / name
            if fp.is_symlink():
                continue
            mode = fp.lstat().st_mode
            os.chmod(fp, 0o755 if (mode & 0o100) else 0o644)
    meta = json.loads((tree / 'RELEASE.json').read_text(encoding='utf-8'))
    manifest_digest = _sha256_file(tree / 'SHA256SUMS')
    record = {
        'schema_version': 1,
        'commit': expected_commit,
        'version': expected_version,
        'source_tree': meta['tree'],
        'path': str(tree),
        'origin': 'github-release',
        'archive_sha256': actual_sha,
        'manifest_digest': manifest_digest,
        'subject': f'Exact-pair rehearsal {expected_version}',
        'checkout': None,
        'state': state,
        'reason': None,
        **({'base': base_release} if base_release is not None else {}),
    }
    (folder / 'source.json').write_text(json.dumps(record, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    os.chmod(folder / 'source.json', 0o644)
    return folder_name, tree, record


def _seed_exact_standalone_pod_from_tarball(
    pod_tarball: pathlib.Path,
    *,
    home: pathlib.Path,
    uid: int,
    gid: int,
    work_root: pathlib.Path,
) -> dict:
    sys.path.insert(0, str(work_root / 'kit/lib'))
    import om_pod_install as pi

    # Match real OS canonical ~/.claude -> .local/state/claude and ~/.codex -> .local/state/codex layout
    for alias, rel_target in (('.claude', '.local/state/claude'), ('.codex', '.local/state/codex')):
        real_dir = home / rel_target
        real_dir.mkdir(parents=True, exist_ok=True)
        link_path = home / alias
        if not link_path.exists() and not link_path.is_symlink():
            link_path.symlink_to(rel_target)
    paths = pi.resolve_paths(home, env={})
    canon, clink, launcher, receipt = paths['canonical'], paths['claude_link'], paths['launcher'], paths['receipt']
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(pod_tarball, 'r:gz') as tar:
            tar.extractall(tmp, filter='data')
        roots = [p for p in pathlib.Path(tmp).iterdir() if p.is_dir()]
        assert len(roots) == 1, f'Expected single root dir in Pod tarball, got {roots}'
        src_repo = roots[0]
        shutil.copytree(src_repo / 'skills/pod', canon, symlinks=False, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        (canon / 'VERSION').write_bytes((src_repo / 'VERSION').read_bytes())
    (canon / 'scripts/pod.py').chmod(0o755)
    clink.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(os.path.relpath(canon, clink.parent.resolve()), clink, target_is_directory=True)
    launcher.parent.mkdir(parents=True, exist_ok=True)
    lbytes = f'#!/bin/sh\n# pod-launcher\nexec /usr/bin/python3 -I -B "{canon}/scripts/pod.py" "$@"\n'.encode('utf-8')
    launcher.write_bytes(lbytes)
    launcher.chmod(0o755)
    raw = {rel: data for rel, (data, _) in pi._walk_pod_tree(canon, strict_modes=False).items()}
    digest = pi.bundle_digest_from_map(raw)
    ver = (canon / 'VERSION').read_text(encoding='ascii').strip()
    assert ver == REHEARSAL_POD_VERSION, f'Standalone Pod version mismatch: {ver} != {REHEARSAL_POD_VERSION}'
    assert digest == REHEARSAL_POD_BUNDLE_DIGEST, f'Standalone Pod digest mismatch: {digest} != {REHEARSAL_POD_BUNDLE_DIGEST}'
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(json.dumps({
        'schema': 'pod-install/v1', 'status': 'installed', 'previous': None,
        'target': {'version': ver, 'digest': digest},
        'launcher': str(launcher), 'launcher_digest': hashlib.sha256(lbytes).hexdigest(),
    }, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    receipt.chmod(0o600)
    for cur, dirs, files in os.walk(home):
        os.chown(cur, uid, gid)
        for name in [*dirs, *files]:
            os.lchown(os.path.join(cur, name), uid, gid)
    return {'version': ver, 'bundle_digest': digest, 'schema': 'pod-install/v1'}


def _write_rehearsal_stub_dir(stub_dir: pathlib.Path, trace_file: pathlib.Path) -> None:
    """Write container-only sitecustomize.py that FAILS outside the hosted container and stubs ONLY check_seat_admission."""
    stub_dir.mkdir(parents=True, exist_ok=True)
    (stub_dir / 'sitecustomize.py').write_text(
        'import importlib.abc, json, os, pathlib, sys\n'
        'if (os.environ.get("GITHUB_ACTIONS") != "true"\n'
        '        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"\n'
        '        or not pathlib.Path("/run/os-release-return-trial-container").is_file()):\n'
        '    raise RuntimeError("REFUSED: container rehearsal stub loaded outside disposable hosted trial container")\n'
        f'_TRACE = pathlib.Path({str(trace_file)!r})\n'
        'def _record(event):\n'
        '    data = json.loads(_TRACE.read_text(encoding="utf-8")) if _TRACE.is_file() else []\n'
        '    data.append(event)\n'
        '    _TRACE.write_text(json.dumps(data), encoding="utf-8")\n'
        'class _PostImportWrap(importlib.abc.MetaPathFinder):\n'
        '    def find_spec(self, fullname, path, target=None):\n'
        '        if fullname != "om_release":\n'
        '            return None\n'
        '        sys.meta_path.remove(self)\n'
        '        spec = importlib.util.find_spec(fullname)\n'
        '        if spec and spec.loader:\n'
        '            orig_exec = spec.loader.exec_module\n'
        '            def _wrapped_exec(mod):\n'
        '                orig_exec(mod)\n'
        '                def _stub_seats():\n'
        '                    _record("stub:om_release.check_seat_admission")\n'
        '                    return {"inventory_complete": True, "seats": [{"seat": "container-trial", "passed": True}]}\n'
        '                mod.check_seat_admission = _stub_seats\n'
        '                def _stub_browser_engine():\n'
        '                    _record("stub:om_release.install_browser_engine")\n'
        '                    return {"state": "skipped", "detail": "offline container rehearsal"}\n'
        '                mod.install_browser_engine = _stub_browser_engine\n'
        '                _orig_apply = mod.apply\n'
        '                def _traced_apply(*a, **kw):\n'
        '                    _record("real:candidate_om_release.apply")\n'
        '                    return _orig_apply(*a, **kw)\n'
        '                mod.apply = _traced_apply\n'
        '            spec.loader.exec_module = _wrapped_exec\n'
        '        return spec\n'
        'import importlib.util\n'
        'sys.meta_path.insert(0, _PostImportWrap())\n',
        encoding='utf-8',
    )


def _snapshot_exact_pair(installed: pathlib.Path, home: pathlib.Path, uid: int, gid: int) -> dict:
    rel = json.loads((installed / 'release.json').read_text(encoding='utf-8'))
    manifest_sha = _sha256_file(installed / 'source-manifest.json')
    env = {'HOME': str(home), 'PATH': f'{home}/.local/bin:/usr/local/bin:/usr/bin:/bin', 'NO_COLOR': '1'}
    ver_p = subprocess.run(
        ['setpriv', f'--reuid={uid}', f'--regid={gid}', '--init-groups', '--', str(home / '.local/bin/pod'), '--version'],
        cwd=str(home), env=env, capture_output=True, text=True, timeout=20,
    )
    doc_p = subprocess.run(
        ['setpriv', f'--reuid={uid}', f'--regid={gid}', '--init-groups', '--', str(home / '.local/bin/pod'), 'doctor', '--json'],
        cwd=str(home), env=env, capture_output=True, text=True, timeout=20,
    )
    doc_json = json.loads(doc_p.stdout) if doc_p.stdout.strip().startswith('{') else {}
    inst = doc_json.get('installation') if isinstance(doc_json.get('installation'), dict) else {}
    receipt = json.loads((home / '.local/share/pod/install.json').read_text(encoding='utf-8'))
    return {
        'os_version': (installed / 'VERSION').read_text(encoding='ascii').strip(),
        'os_commit': rel.get('source_commit'),
        'os_tree': rel.get('source_tree'),
        'os_manifest_digest': rel.get('manifest_digest'),
        'installed_source_manifest_sha256': manifest_sha,
        'policy_sha256': _policy_digest(installed),
        'pod_version': ver_p.stdout.strip(),
        'pod_version_rc': ver_p.returncode,
        'pod_doctor_rc': doc_p.returncode,
        'pod_doctor_healthy': inst.get('healthy'),
        'pod_doctor_status': inst.get('status'),
        'pod_doctor_managed_by': inst.get('managed_by'),
        'pod_doctor_runtime_lock': inst.get('runtime_lock'),
        'pod_receipt_schema': receipt.get('schema'),
        'pod_managed_by': receipt.get('managed_by'),
        'pod_bundle_digest': (receipt.get('target') or {}).get('digest'),
        'pod_os_release': receipt.get('os_release'),
    }


def _setup_exact_pair_host(work_root: pathlib.Path, meta: dict) -> tuple[str, pathlib.Path, pathlib.Path, int, int, pathlib.Path, pathlib.Path, pathlib.Path]:
    """Mount 620G sparse /home, install real published prior release + standalone Pod 0.23.115 + owner data."""
    rehearsal_dir = pathlib.Path('/rehearsal')
    # Ensure sparse 620G /home is mounted (exact setup from tools/build-release.py)
    if subprocess.run(['mountpoint', '-q', '/home']).returncode != 0:
        img = pathlib.Path('/var/tmp/trial-home.img')
        if not img.exists():
            subprocess.run(['truncate', '-s', '620G', str(img)], check=True)
            subprocess.run(['mkfs.ext4', '-q', '-F', str(img)], check=True)
        subprocess.run(['mount', '-o', 'loop', str(img), '/home'], check=True)
    else:
        for entry in pathlib.Path('/home').iterdir():
            if entry.name == 'lost+found':
                continue
            if entry.is_symlink() or entry.is_file():
                entry.unlink()
            else:
                shutil.rmtree(entry)

    # Host-hardware stub units + /opt/orca/current/AppRun (exact set from tools/build-release.py)
    unit_root = pathlib.Path('/etc/systemd/system')
    for name in ('NetworkManager.service', 'vmtoolsd.service', 'tailscaled.service', 'sshd.service', 'fstrim.service'):
        (unit_root / name).write_text(
            '[Unit]\nDescription=Trial stub\n[Service]\nType=oneshot\nExecStart=/usr/bin/true\n'
            'RemainAfterExit=yes\n[Install]\nWantedBy=multi-user.target\n',
            encoding='utf-8',
        )
    (unit_root / 'fstrim.timer').write_text(
        '[Unit]\nDescription=Trial stub timer\n[Timer]\nOnCalendar=weekly\n[Install]\nWantedBy=timers.target\n',
        encoding='utf-8',
    )
    orca_bin = pathlib.Path('/opt/orca/current/AppRun')
    orca_bin.parent.mkdir(parents=True, exist_ok=True)
    orca_bin.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    orca_bin.chmod(0o755)
    subprocess.run(['systemctl', 'daemon-reload'], check=True)

    # Seed settings.toml and trial user account on the 620G /home mount
    prepare_container_host(work_root)
    settings_text, user, home_str = _render_trial_settings(work_root)
    home = pathlib.Path(home_str)
    home.mkdir(parents=True, exist_ok=True)
    pw = pwd.getpwnam(user)
    uid, gid = pw.pw_uid, pw.pw_gid
    os.chown(home, uid, gid)

    # Stage verified prior release under /var/lib/om/release-src and install via its own install.sh dev recovery --yes
    prior_folder, prior_tree, _ = _stage_protected_release_from_archive(
        rehearsal_dir / meta['prior_archive'],
        expected_sha256=meta['prior_archive_sha256'],
        expected_commit=meta['prior_commit'],
        expected_version=meta['prior_version'],
        state='installed',
    )
    prev_install = subprocess.run(
        ['bash', str(prior_tree / 'install.sh'), 'dev', 'recovery', '--yes'],
        capture_output=True, text=True, timeout=180,
    )
    assert prev_install.returncode == 0, f'Prior install.sh failed: {prev_install.stdout}\n{prev_install.stderr}'
    assert (pathlib.Path('/usr/local/lib/om/VERSION')).read_text(encoding='ascii').strip() == meta['prior_version']
    # Verify prior integrity cleanly
    prior_int = subprocess.run(['/usr/local/bin/omctl', 'host', 'update', 'integrity'], capture_output=True, text=True, timeout=60)
    assert prior_int.returncode == 0, f'Prior integrity failed: {prior_int.stdout}\n{prior_int.stderr}'

    # Read exact installed prior release identity as `base` for candidate source.json (matches om_kit.verified_release)
    base_json = subprocess.run(
        ['/usr/bin/python3', '-I', '-B', '-c',
         'import json, sys; sys.path.insert(0, "/usr/local/lib/om/lib"); '
         'import om_kit; print(json.dumps(om_kit.installed_release()))'],
        capture_output=True, text=True, check=True, timeout=30,
    ).stdout.strip()
    base_release = json.loads(base_json)
    cand_folder, cand_tree, _ = _stage_protected_release_from_archive(
        rehearsal_dir / meta['candidate_archive'],
        expected_sha256=meta['candidate_archive_sha256'],
        expected_commit=meta['candidate_commit'],
        expected_version=meta['candidate_version'],
        state='verified',
        base_release=base_release,
    )

    # Seed exact standalone Pod 0.23.115 + machine lock + owner Pod config/objective journal
    _seed_exact_standalone_pod_from_tarball(
        rehearsal_dir / meta['pod_tarball'], home=home, uid=uid, gid=gid, work_root=work_root,
    )
    lock_path = pathlib.Path('/var/lib/om/toolchain-lock.json')
    lock_path.write_text(json.dumps({
        'schema_version': 1, 'updated_at': '2027-01-02T00:00:00Z', 'scope': 'all',
        'versions': {'pod': REHEARSAL_POD_VERSION}, 'arch_packages': {},
    }, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    lock_path.chmod(0o644)
    cfg = home / '.config/pod/config.yaml'
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text('schema: pod/v2\n# owner-rehearsal-keep\n', encoding='utf-8')
    jlog = home / '.local/state/pod/objectives/example/j1.jsonl'
    jlog.parent.mkdir(parents=True, exist_ok=True)
    jlog.write_text('{"event":"before-switch"}\n', encoding='utf-8')
    for p in (cfg.parent, cfg, jlog.parent.parent.parent, jlog.parent.parent, jlog.parent, jlog):
        os.chown(p, uid, gid)

    return prior_folder, prior_tree, cand_tree, uid, gid, home, cfg, jlog


def _run_one_exact_pair_round(
    label: str,
    *,
    work_root: pathlib.Path,
    meta: dict,
    busy_pod: bool,
) -> dict:
    """Run one full exact-pair round: prior omctl reexec_to_checkout -> candidate apply -> (busy resume) -> MAINTAIN.md way back."""
    installed = pathlib.Path('/usr/local/lib/om')
    prior_folder, prior_tree, cand_tree, uid, gid, home, cfg, jlog = _setup_exact_pair_host(work_root, meta)
    steps_run: list[str] = []

    before = _snapshot_exact_pair(installed, home, uid, gid)
    assert before['os_version'] == meta['prior_version'], before
    assert before['os_commit'] == meta['prior_commit'], before
    assert before['pod_version'] == REHEARSAL_POD_VERSION and before['pod_version_rc'] == 0, before
    assert before['pod_receipt_schema'] == 'pod-install/v1' and before['pod_managed_by'] is None, before
    assert before['pod_bundle_digest'] == REHEARSAL_POD_BUNDLE_DIGEST, before
    steps_run.append('before_snapshot_verified')

    stub_dir = pathlib.Path(tempfile.mkdtemp(prefix='os-rehearsal-stubs-'))
    trace_file = stub_dir / 'trace.json'
    _write_rehearsal_stub_dir(stub_dir, trace_file)

    # Guard proof: container stub MUST fail immediately if ever loaded outside the hosted container!
    bad_env = dict(os.environ, PYTHONPATH=str(stub_dir), RUNNER_ENVIRONMENT='self-hosted')
    guard_proc = subprocess.run(
        ['/usr/bin/python3', '-c', 'import sitecustomize'],
        env=bad_env, capture_output=True, text=True, timeout=15,
    )
    assert guard_proc.returncode != 0 and 'REFUSED: container rehearsal stub' in guard_proc.stderr, (
        f'Stub outside-container guard did not refuse: rc={guard_proc.returncode} err={guard_proc.stderr}'
    )
    steps_run.append('stub_outside_container_guard_proven')

    holder = None
    try:
        if busy_pod:
            lock_file = home / '.local/share/pod/.runtime.lock'
            lock_file.parent.mkdir(parents=True, exist_ok=True)
            lock_file.touch(exist_ok=True)
            os.chown(lock_file, uid, gid)
            holder = subprocess.Popen(
                ['setpriv', f'--reuid={uid}', f'--regid={gid}', '--init-groups', '--',
                 '/usr/bin/python3', '-I', '-c',
                 f'import fcntl, sys; f=open({str(lock_file)!r}, "rb"); fcntl.flock(f, fcntl.LOCK_SH); '
                 'print("LOCKED", flush=True); sys.stdin.readline(); fcntl.flock(f, fcntl.LOCK_UN); f.close()'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            assert holder.stdout.readline().strip() == 'LOCKED', f'Busy Pod holder failed: {holder.stderr.read()}'
            steps_run.append('busy_pod_lock_acquired')

        # REAL forward switch: installed prior release's om_kit.reexec_to_checkout hands over via execv
        # to candidate kit/bin/omctl host update apply --no-pull --yes!
        driver = (
            'import json, pathlib, sys; '
            f't = pathlib.Path({str(trace_file)!r}); '
            't.write_text(json.dumps(["real:prior_om_kit.reexec_to_checkout"]), encoding="utf-8"); '
            'sys.path.insert(0, "/usr/local/lib/om/lib"); '
            'import om_kit; '
            f'om_kit.reexec_to_checkout(["host", "update", "apply", "--no-pull", "--yes"], '
            f'pathlib.Path({str(cand_tree / "kit/bin/omctl")!r}))'
        )
        run_env = dict(os.environ, PYTHONPATH=str(stub_dir), NO_COLOR='1', PYTHONDONTWRITEBYTECODE='1')
        t_fwd = time.monotonic()
        fwd = subprocess.run(
            ['/usr/bin/python3', '-B', '-c', driver],
            env=run_env, capture_output=True, text=True, timeout=240,
        )
        forward_ms = round((time.monotonic() - t_fwd) * 1000, 1)
        assert fwd.returncode == 0, f'[{label}] Forward handover apply failed (rc={fwd.returncode}):\nSTDOUT:\n{fwd.stdout}\nSTDERR:\n{fwd.stderr}'
        trace = json.loads(trace_file.read_text(encoding='utf-8'))
        assert 'real:prior_om_kit.reexec_to_checkout' in trace, f'Missing handover trace: {trace}'
        assert 'real:candidate_om_release.apply' in trace, f'Missing candidate apply trace: {trace}'
        assert 'stub:om_release.check_seat_admission' in trace, f'Expected seat stub trace: {trace}'
        steps_run.append('prior_reexec_to_candidate_apply_succeeded')

        # Read lane record written by real candidate apply
        lane_rec = json.loads(pathlib.Path('/var/lib/om/release-lane.json').read_text(encoding='utf-8'))
        tx_id = lane_rec['transaction_id']
        assert lane_rec['status'] == 'COMPLETE', f'[{label}] Expected COMPLETE lane record, got {lane_rec}'
        assert (installed / 'VERSION').read_text(encoding='ascii').strip() == meta['candidate_version']

        busy_resume_ms = None
        if busy_pod:
            # Active Pod caller must still be alive, Pod must still be 0.23.115, lane pod must be waiting_place!
            assert holder is not None and holder.poll() is None, 'Busy Pod caller was killed during OS install!'
            assert (lane_rec.get('pod') or {}).get('state') == 'waiting_place', f'Expected waiting_place: {lane_rec}'
            assert 'Pod machine lock left unchanged: standalone Pod 0.23.115 is still in use (waiting for placement).' in fwd.stdout, fwd.stdout
            assert '⚠ Pod machine lock not reconciled' not in fwd.stdout, fwd.stdout
            lock_mid = json.loads(pathlib.Path('/var/lib/om/toolchain-lock.json').read_text(encoding='utf-8'))
            assert lock_mid['versions']['pod'] == REHEARSAL_POD_VERSION, lock_mid
            mid = _snapshot_exact_pair(installed, home, uid, gid)
            assert mid['os_version'] == meta['candidate_version'], mid
            assert mid['pod_version'] == REHEARSAL_POD_VERSION and mid['pod_receipt_schema'] == 'pod-install/v1', mid
            steps_run.append('busy_pod_deferred_without_killing_caller')

            # Release busy Pod caller cleanly, then run regular check lane.resume_pod()!
            holder.stdin.write('\n'); holder.stdin.flush()
            holder.wait(timeout=15)
            holder = None
            t_res = time.monotonic()
            res_p = subprocess.run(
                ['/usr/bin/python3', '-I', '-c',
                 'import json, sys; sys.path.insert(0, "/usr/local/lib/om/lib"); '
                 'import om_release_lane as l; print(json.dumps(l.resume_pod()))'],
                capture_output=True, text=True, timeout=60,
            )
            busy_resume_ms = round((time.monotonic() - t_res) * 1000, 1)
            assert res_p.returncode == 0, f'resume_pod failed: {res_p.stdout} {res_p.stderr}'
            res_doc = json.loads(res_p.stdout.strip().splitlines()[-1])
            assert res_doc['status'] == 'COMPLETE' and (res_doc.get('pod') or {}).get('state') == 'placed', res_doc
            steps_run.append('busy_pod_placed_by_regular_check')
        else:
            assert (lane_rec.get('pod') or {}).get('state') == 'placed', f'Expected placed: {lane_rec}'
            lock_after = json.loads(pathlib.Path('/var/lib/om/toolchain-lock.json').read_text(encoding='utf-8'))
            assert lock_after['versions']['pod'] == meta['candidate_version'], lock_after
            steps_run.append('idle_pod_placed_during_apply')

        after_switch = _snapshot_exact_pair(installed, home, uid, gid)
        assert after_switch['os_version'] == meta['candidate_version'], after_switch
        assert after_switch['os_commit'] == meta['candidate_commit'], after_switch
        assert after_switch['pod_version'] == meta['candidate_version'] and after_switch['pod_version_rc'] == 0, after_switch
        assert after_switch['pod_doctor_rc'] == 0 and after_switch['pod_doctor_healthy'] is True, after_switch
        assert after_switch['pod_doctor_managed_by'] == 'os' and after_switch['pod_doctor_runtime_lock'] is True, after_switch
        assert after_switch['pod_receipt_schema'] == 'os-pod-install/v1' and after_switch['pod_managed_by'] == 'os', after_switch
        assert '# owner-rehearsal-keep' in cfg.read_text(encoding='utf-8')
        assert '{"event":"before-switch"}' in jlog.read_text(encoding='utf-8')
        steps_run.append('after_switch_verified')

        # EXACT 2-STEP OFFLINE WAY BACK FROM docs/run/MAINTAIN.md!
        t_ret = time.monotonic()
        # Step 1: exact documented restore-pod command
        step1 = subprocess.run(
            ['/usr/bin/python3', '-I', '/usr/local/lib/om/lib/om_release_lane.py',
             'restore-pod', '--transaction', tx_id, '--json'],
            capture_output=True, text=True, timeout=60,
        )
        pod_restore_ms = round((time.monotonic() - t_ret) * 1000, 1)
        assert step1.returncode == 0, f'[{label}] restore-pod failed: {step1.stdout}\n{step1.stderr}'
        step1_doc = json.loads(step1.stdout)
        assert step1_doc['code'] == 'pod_restored' and (step1_doc.get('pod') or {}).get('state') == 'restored', step1_doc
        steps_run.append('way_back_step1_restore_pod')

        # Recurring resume_pod() between Step 1 and Step 2 must NOT re-place candidate Pod
        between = subprocess.run(
            ['/usr/bin/python3', '-I', '-c',
             'import json, sys; sys.path.insert(0, "/usr/local/lib/om/lib"); '
             'import om_release_lane as l; print(json.dumps(l.resume_pod()))'],
            capture_output=True, text=True, timeout=30,
        )
        assert between.returncode == 0, between.stderr
        between_doc = json.loads(between.stdout.strip().splitlines()[-1])
        assert between_doc['code'] == 'no_pending_pod', f'resume_pod must stay on restored Pod: {between_doc}'
        steps_run.append('way_back_resume_pod_noop_verified')

        # Step 2: verbatim repair_os() from docs/run/MAINTAIN.md!
        repair_fn = _extract_repair_os_script(work_root / 'docs/run/MAINTAIN.md')
        t_os = time.monotonic()
        step2 = subprocess.run(
            ['/bin/bash', '-euo', 'pipefail', '-c', f'{repair_fn}\nrepair_os "$1" "$2"', '_', prior_folder, meta['prior_commit']],
            capture_output=True, text=True, timeout=180,
        )
        os_restore_ms = round((time.monotonic() - t_os) * 1000, 1)
        return_total_ms = round((time.monotonic() - t_ret) * 1000, 1)
        assert step2.returncode == 0, f'[{label}] MAINTAIN.md repair_os failed (rc={step2.returncode}):\nSTDOUT:\n{step2.stdout}\nSTDERR:\n{step2.stderr}'
        steps_run.append('way_back_step2_maintain_md_repair_os')

        # Step 3: offline verification commands from MAINTAIN.md
        post_int = subprocess.run(['/usr/local/bin/omctl', 'host', 'update', 'integrity'], capture_output=True, text=True, timeout=60)
        assert post_int.returncode == 0, f'[{label}] Post-return omctl integrity failed: {post_int.stdout}\n{post_int.stderr}'
        after_return = _snapshot_exact_pair(installed, home, uid, gid)
        assert after_return['os_version'] == before['os_version'], (after_return, before)
        assert after_return['os_commit'] == before['os_commit'], (after_return, before)
        assert after_return['os_tree'] == before['os_tree'], (after_return, before)
        assert after_return['os_manifest_digest'] == before['os_manifest_digest'], (after_return, before)
        assert after_return['installed_source_manifest_sha256'] == before['installed_source_manifest_sha256'], (after_return, before)
        assert after_return['policy_sha256'] == before['policy_sha256'], (after_return, before)
        assert after_return['pod_version'] == before['pod_version'] == REHEARSAL_POD_VERSION, (after_return, before)
        assert after_return['pod_receipt_schema'] == 'pod-install/v1' and after_return['pod_managed_by'] is None, after_return
        assert after_return['pod_bundle_digest'] == before['pod_bundle_digest'] == REHEARSAL_POD_BUNDLE_DIGEST, (after_return, before)
        assert '# owner-rehearsal-keep' in cfg.read_text(encoding='utf-8')
        assert '{"event":"before-switch"}' in jlog.read_text(encoding='utf-8')
        steps_run.append('after_return_exact_digests_verified')

        expected_steps = [
            'before_snapshot_verified', 'stub_outside_container_guard_proven',
            *(['busy_pod_lock_acquired'] if busy_pod else []),
            'prior_reexec_to_candidate_apply_succeeded',
            *(['busy_pod_deferred_without_killing_caller', 'busy_pod_placed_by_regular_check'] if busy_pod else ['idle_pod_placed_during_apply']),
            'after_switch_verified', 'way_back_step1_restore_pod', 'way_back_resume_pod_noop_verified',
            'way_back_step2_maintain_md_repair_os', 'after_return_exact_digests_verified',
        ]
        assert steps_run == expected_steps, f'Step checklist mismatch: got {steps_run}, expected {expected_steps}'
        return {
            'label': label,
            'busy_pod': busy_pod,
            'steps_run': steps_run,
            'timings_ms': {
                'forward_handover_apply_ms': forward_ms,
                **({'busy_resume_place_ms': busy_resume_ms} if busy_resume_ms is not None else {}),
                'pod_restore_ms': pod_restore_ms,
                'os_restore_ms': os_restore_ms,
                'return_total_ms': return_total_ms,
            },
            'before': before,
            'after_switch': after_switch,
            'after_return': after_return,
        }
    finally:
        if holder is not None and holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5)
        shutil.rmtree(stub_dir, ignore_errors=True)


def run_case_exact_pair_switch(work_root: pathlib.Path) -> None:
    """Prove exact-pair switch (published prior OS + standalone Pod 0.23.115 -> candidate -> back) in idle & busy modes."""
    meta_path = pathlib.Path('/rehearsal/rehearsal-meta.json')
    assert meta_path.is_file(), f'Missing pre-fetched rehearsal metadata at {meta_path}'
    meta = json.loads(meta_path.read_text(encoding='utf-8'))

    run_idle = _run_one_exact_pair_round('idle-pod', work_root=work_root, meta=meta, busy_pod=False)
    reset_container_trial_state()
    run_busy = _run_one_exact_pair_round('busy-pod', work_root=work_root, meta=meta, busy_pod=True)

    proof = {
        'meta': meta,
        'offline_container_verified': True,
        'substitutions': REHEARSAL_STUBS_NAMED,
        'runs': {'idle': run_idle, 'busy': run_busy},
    }
    print('EXACT_PAIR_REHEARSAL_PROOF_JSON=' + json.dumps(proof, sort_keys=True), flush=True)
    print(
        f"PASS exact-pair-switch: {meta['prior_tag']} ({meta['prior_commit'][:12]}) + standalone Pod {REHEARSAL_POD_VERSION} "
        f"-> {meta['candidate_version']} ({meta['candidate_commit'][:12]}) -> exact way back via MAINTAIN.md restore-pod + repair_os "
        f"(idle fwd={run_idle['timings_ms']['forward_handover_apply_ms']}ms ret={run_idle['timings_ms']['return_total_ms']}ms; "
        f"busy fwd={run_busy['timings_ms']['forward_handover_apply_ms']}ms resume={run_busy['timings_ms']['busy_resume_place_ms']}ms "
        f"ret={run_busy['timings_ms']['return_total_ms']}ms).",
        flush=True,
    )


CASES = {
    'box4': run_case_box4,
    'box5': run_case_box5,
    'box7': run_case_box7,
    'pod-return': run_case_pod_return,
    'exact-pair-switch': run_case_exact_pair_switch,
}


# ---------- Outer launcher (GitHub-hosted Actions runner -> Arch + systemd container) ----------

def run_in_container(cases: list[str]) -> int:
    _require_hosted_runner()
    if not shutil.which('docker'):
        raise RuntimeError('docker is required to run the hosted Arch container trial.')
    container = f'os-release-return-{os.getpid()}-{secrets.token_hex(4)}'

    def dexec(cmd: list[str], *, check: bool = True, timeout: int = 300) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                'docker', 'exec',
                '-e', 'GITHUB_ACTIONS=true',
                '-e', 'RUNNER_ENVIRONMENT=github-hosted',
                container,
                *cmd,
            ],
            capture_output=True,
            text=True,
            check=check,
            timeout=timeout,
        )

    rehearsal_dir = None
    need_rehearsal = bool(set(cases) & {'pod-return', 'exact-pair-switch'})
    if need_rehearsal:
        # Match .github/workflows/pr.yml recovery job: Ubuntu 24.04 runners enable /dev/zram0 swap,
        # which fails om_settings disk.swap=false validation inside real v0.6.643 install.sh.
        subprocess.run(['sudo', 'swapoff', '-a'], check=True, timeout=30)
        rehearsal_dir = _prepare_rehearsal_bundle(ROOT)

    docker_cmd = [
        'docker', 'run', '-d',
        '--name', container,
        '--hostname', TRIAL_HOST,
        '--privileged',
        '--cgroupns=private',
        '--tmpfs', '/run',
        '--tmpfs', '/run/lock',
        '--tmpfs', '/tmp',
        '--stop-signal=SIGRTMIN+3',
        '-v', f'{ROOT}:/work:ro',
    ]
    if rehearsal_dir is not None:
        docker_cmd.extend(['-v', f'{rehearsal_dir}:/rehearsal:ro'])
    docker_cmd.extend([IMAGE, '/usr/lib/systemd/systemd'])

    start = subprocess.run(
        docker_cmd,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if start.returncode != 0:
        if rehearsal_dir is not None:
            shutil.rmtree(rehearsal_dir, ignore_errors=True)
        raise RuntimeError(f'Failed to start Arch container ({IMAGE}): {start.stderr.strip()}')

    try:
        pid1 = ''
        systemd_state = ''
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            pid1 = dexec(['cat', '/proc/1/comm'], check=False, timeout=10).stdout.strip()
            st = dexec(['systemctl', 'is-system-running'], check=False, timeout=10)
            systemd_state = (st.stdout or st.stderr).strip().splitlines()[0] if (st.stdout or st.stderr).strip() else ''
            if pid1 == 'systemd' and systemd_state in ('running', 'degraded'):
                break
            time.sleep(1)
        if pid1 != 'systemd' or systemd_state not in ('running', 'degraded'):
            raise RuntimeError(f'Container did not boot systemd as PID 1 (pid1={pid1!r}, state={systemd_state!r}).')

        dexec(['touch', str(CONTAINER_MARKER)], timeout=30)
        pkgs = ['python', 'e2fsprogs', 'sudo', 'git', 'git-lfs', 'php', 'npm'] if need_rehearsal else ['python']
        dexec(['pacman', '-Sy', '--noconfirm', '--needed', *pkgs], timeout=300)
        if need_rehearsal:
            # Physically disconnect container network so forward switch (from pre-fetched archives)
            # and the 2-step MAINTAIN.md way back are proven 100% offline!
            subprocess.run(['docker', 'network', 'disconnect', 'bridge', container], check=True, capture_output=True, timeout=30)
        cmd = [
            'docker', 'exec',
            '-e', 'GITHUB_ACTIONS=true',
            '-e', 'RUNNER_ENVIRONMENT=github-hosted',
            container,
            'python3', '-B', '/work/tools/try-release-return.py', '--inside-container',
        ]
        for case in cases:
            cmd.extend(['--case', case])
        proc = subprocess.run(cmd, timeout=480)
        return proc.returncode
    finally:
        subprocess.run(['docker', 'rm', '-f', container], capture_output=True, timeout=60)
        if rehearsal_dir is not None:
            shutil.rmtree(rehearsal_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Hosted Arch + systemd container trials for OS release return (#168).')
    parser.add_argument('--inside-container', action='store_true', help='Run directly inside the throwaway container.')
    parser.add_argument('--case', action='append', choices=sorted(CASES), help='Trial case to run (default: all).')
    args = parser.parse_args(argv)
    cases = args.case or list(CASES)
    if args.inside_container:
        _require_disposable_container()
        work_root = pathlib.Path(__file__).resolve().parents[1]
        for idx, case in enumerate(cases):
            if idx > 0:
                reset_container_trial_state()
            CASES[case](work_root)
        return 0
    return run_in_container(cases)


if __name__ == '__main__':
    raise SystemExit(main())
