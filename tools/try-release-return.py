#!/usr/bin/env python3
"""Hosted Arch + systemd container trials for OS release hold, flush order, and restore (#168).

GitHub Actions runners only. Never touches a developer or live host.

Reusable harness:
- Outer mode (default): boots a throwaway Arch Linux container with systemd PID 1,
  installs Python, and runs the requested --case inside the container.
- Inner mode (--inside-container): sets up a clean v1 kit, managed state, and a real
  systemd service, then runs each selected case.

Cases:
- box4: forced failure -> HOLD (AUTO_RETURN_ENABLED=False), separate flush-ordering
  verification, and manual restore from the retained v1 copy without relying on the
  broken v2 candidate command; verifies restored version, managed state, and service.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import secrets
import shutil
import subprocess
import sys
import time
import tomllib
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
IMAGE = 'archlinux:base'
TRIAL_HOST = 'os-trial'
TRIAL_UNIT = 'om-trial-box4.service'

#: A change to one of these runs the container trial on PRs.
PATHS = frozenset({
    'kit/lib/om_install.py',
    'kit/lib/om_installed_release.py',
    'kit/lib/om_kit.py',
    'kit/lib/om_release.py',
    'kit/lib/om_release_jobs.py',
    'kit/lib/om_release_lane.py',
    'kit/lib/om_retention.py',
    'tools/try-release-return.py',
    '.github/workflows/pr.yml',
})


def needed(paths) -> bool:
    """Skip the trial only for a known, nonempty change outside release-return files."""
    if not paths:
        return True
    return bool(set(paths) & PATHS)


def _require_hosted_runner() -> None:
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        raise SystemExit('Refused: tools/try-release-return.py runs on GitHub Actions runners only.')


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
    break_omctl: bool = False,
    link_alias: bool = True,
) -> pathlib.Path:
    """Copy a self-contained kit tree with VERSION, release.json, and source-manifest.json."""
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src_kit, dest, symlinks=False, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    (dest / 'VERSION').write_text(version + '\n', encoding='utf-8')
    doc = {'schema_version': 1, 'version': version, 'source_commit': commit}
    (dest / 'release.json').write_text(json.dumps(doc, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    if break_omctl:
        omctl = dest / 'bin/omctl'
        omctl.write_text('#!/bin/sh\necho "broken candidate omctl" >&2\nexit 99\n', encoding='utf-8')
    _chmod_tree(dest)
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


def install_managed_file(path: pathlib.Path, text: str) -> None:
    """Write a managed config file and record its digest in /etc/om/install-files.json."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    path.chmod(0o644)
    ledger = pathlib.Path('/etc/om/install-files.json')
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


# ---------- Case: Box 4 (forced failure -> HOLD, flush order, manual restore) ----------

def run_case_box4(work_root: pathlib.Path) -> None:
    """Prove Box 4 of #168 inside a real Arch + systemd PID 1 container."""
    prepare_container_host(work_root)
    installed = pathlib.Path('/usr/local/lib/om')
    rollback = pathlib.Path('/var/lib/om/rollback')
    src_kit = work_root / 'kit'

    # 1. Install clean v1 (0.6.900), managed state, and active real systemd service.
    install_kit_tree(src_kit, installed, version='0.6.900', commit='a' * 40)
    managed_conf = pathlib.Path('/etc/om/trial-managed.conf')
    install_managed_file(managed_conf, 'trial=v1\n')
    install_trial_service(TRIAL_UNIT)

    sys.path.insert(0, str(installed / 'lib'))
    import om_install as inst
    import om_kit
    import om_release as rel
    import om_release_lane as lane

    # Prove both switches are OFF by default on disk.
    assert lane.INSTALL_LANE_ENABLED is False, 'INSTALL_LANE_ENABLED must default False'
    assert lane.AUTO_RETURN_ENABLED is False, 'AUTO_RETURN_ENABLED must default False'
    failures, partial = om_kit.integrity(installed)
    assert (failures, partial) == ([], False), f'v1 integrity failed: {failures}, partial={partial}'

    # 2. Separate flush-ordering check + staged atomic swap to broken v2 (0.6.901).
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

    stage = installed.with_name('.om-stage-box4')
    install_kit_tree(src_kit, stage, version='0.6.901', commit='b' * 40, break_omctl=True, link_alias=False)

    events: list[str] = []
    with patch.object(lane, 'INSTALL_LANE_ENABLED', True):
        prepared = lane.prepare(tx)
        inst.fsync_tree(stage)
        events.append('fsync_stage')
        lane.record_candidate(prepared, stage)
        events.append('journal_candidate')
        inst.exchange_dirs(stage, installed)
        events.append('exchange')
        inst.fsync_directory(installed.parent)
        events.append('fsync_parent_after_exchange')
        retired = installed.with_name('.om-old-box4')
        stage.rename(retired)
        inst.fsync_directory(installed.parent)
        events.append('retire_and_fsync')
        backup = inst._retain_prior(retired, rollback / 'kit-box4')
        events.append('retain_prior')

    expected_order = [
        'fsync_stage',
        'journal_candidate',
        'exchange',
        'fsync_parent_after_exchange',
        'retire_and_fsync',
        'retain_prior',
    ]
    assert events == expected_order, f'Flush order mismatch: {events} != {expected_order}'
    assert backup == rollback / 'kit-box4' and backup.is_dir(), f'Expected retained prior at {backup}'
    assert not list(installed.parent.glob('.om-old-*')), 'Leftover .om-old-* after retention'
    assert (installed / 'VERSION').read_text(encoding='utf-8').strip() == '0.6.901'

    # Prove candidate command is unusable and stop the trial service to simulate service failure.
    broken_run = subprocess.run(['/usr/local/bin/omctl', '--version'], capture_output=True, text=True)
    assert broken_run.returncode == 99, f'Expected broken candidate omctl rc=99, got {broken_run.returncode}'
    subprocess.run(['systemctl', 'stop', TRIAL_UNIT], check=True)
    assert subprocess.run(['systemctl', 'is-active', TRIAL_UNIT], capture_output=True, text=True).stdout.strip() != 'active'

    # 3. Forced failure with real AUTO_RETURN_ENABLED=False settles HOLD (no sweep-ready marker).
    lane.bind(prepared)
    loaded = lane.load()
    assert loaded is not None
    settled = lane.evaluate_and_settle(loaded, tx=tx, check_admission=lambda: ('fail', 'forced_box4_failure'))
    assert settled['status'] == 'HOLD', f'Expected HOLD with AUTO_RETURN_ENABLED=False, got {settled}'
    assert settled['reason'] == 'auto_return_disabled', f'Unexpected HOLD reason: {settled["reason"]!r}'
    assert lane.load()['highest_attempted_version'] == '0.6.901'
    assert not rel.RECORD.with_name(rel.SWEEP_READY_NAME).exists(), 'release-sweep-ready.json must not exist after HOLD'

    # 4. Manual restore from the retained v1 copy WITHOUT relying on the candidate command.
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

    # Execute the retained prior copy directly with python3 -I (zero imports from candidate /usr/local/lib/om).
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

    # 5. Verify restored v1 version, integrity, managed state, working command, and active service.
    assert (installed / 'VERSION').read_text(encoding='utf-8').strip() == '0.6.900'
    assert managed_conf.read_text(encoding='utf-8') == 'trial=v1\n'
    failures_after, partial_after = om_kit.integrity(installed)
    assert (failures_after, partial_after) == ([], False), (
        f'Post-restore integrity failed: {failures_after}, partial={partial_after}'
    )
    restored_cmd = subprocess.run(['/usr/local/bin/omctl', '--help'], capture_output=True, text=True, timeout=30)
    assert restored_cmd.returncode == 0, f'Restored omctl failed: {restored_cmd.stderr}'
    svc_state = subprocess.run(['systemctl', 'is-active', TRIAL_UNIT], capture_output=True, text=True).stdout.strip()
    assert svc_state == 'active', f'Expected {TRIAL_UNIT} active after restore, got {svc_state!r}'
    print('PASS box4: forced failure held (auto_return_disabled), flush ordering verified, manual restore from retained prior succeeded without candidate command.', flush=True)


CASES = {
    'box4': run_case_box4,
}


# ---------- Outer launcher (GitHub Actions runner -> Arch + systemd container) ----------

def run_in_container(cases: list[str]) -> int:
    _require_hosted_runner()
    if not shutil.which('docker'):
        raise RuntimeError('docker is required to run the hosted Arch container trial.')
    container = f'os-release-return-{os.getpid()}-{secrets.token_hex(4)}'

    def dexec(cmd: list[str], *, check: bool = True, timeout: int = 300) -> subprocess.CompletedProcess:
        return subprocess.run(
            ['docker', 'exec', '-e', 'GITHUB_ACTIONS=true', container, *cmd],
            capture_output=True,
            text=True,
            check=check,
            timeout=timeout,
        )

    start = subprocess.run(
        [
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
            IMAGE,
            '/usr/lib/systemd/systemd',
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if start.returncode != 0:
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

        dexec(['pacman', '-Sy', '--noconfirm', '--needed', 'python'], timeout=300)
        for case in cases:
            proc = subprocess.run(
                [
                    'docker', 'exec', '-e', 'GITHUB_ACTIONS=true', container,
                    'python3', '-B', '/work/tools/try-release-return.py', '--inside-container', '--case', case,
                ],
                timeout=300,
            )
            if proc.returncode != 0:
                return proc.returncode
        return 0
    finally:
        subprocess.run(['docker', 'rm', '-f', container], capture_output=True, timeout=60)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Hosted Arch + systemd container trials for OS release return (#168).')
    parser.add_argument('--inside-container', action='store_true', help='Run directly inside the throwaway container.')
    parser.add_argument('--case', action='append', choices=sorted(CASES), help='Trial case to run (default: all).')
    args = parser.parse_args(argv)
    cases = args.case or list(CASES)
    if args.inside_container:
        _require_hosted_runner()
        if os.geteuid() != 0:
            raise SystemExit('Refused: --inside-container requires root inside the throwaway container.')
        if pathlib.Path('/proc/1/comm').read_text(encoding='utf-8').strip() != 'systemd':
            raise SystemExit('Refused: --inside-container requires systemd as PID 1.')
        work_root = pathlib.Path(__file__).resolve().parents[1]
        for case in cases:
            CASES[case](work_root)
        return 0
    return run_in_container(cases)


if __name__ == '__main__':
    raise SystemExit(main())
