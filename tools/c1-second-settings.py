#!/usr/bin/env python3
"""Run the c1 second-settings verification leg against the committed grow-only module list.

Every module in MODULES must pass completely under both second settings files:
- Variant A ('no-gateway'): gateway.enabled = false
- Variant B ('with-gateway'): gateway.enabled = true

The list may only grow as remaining test fixtures are parameterized. c1 is complete
only when MODULES equals the full set of tests/test_*.py modules.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]

# Grow-only list of test modules verified to pass completely under both second settings files.
MODULES: tuple[str, ...] = (
    'test_admin_mcp',
    'test_admin_mcp_concierge',
    'test_admin_store_publication',
    'test_analysts_return_1304',
    'test_auth',
    'test_browser_access',
    'test_browser_certs',
    'test_browser_ctl_failures',
    'test_browser_engine_suite',
    'test_browser_facade',
    'test_browser_fold_adb',
    'test_browser_fold_control',
    'test_browser_fold_vnc',
    'test_browser_login',
    'test_browser_native',
    'test_browser_native_ctl',
    'test_browser_password_policy',
    'test_browser_passwords',
    'test_browser_phone',
    'test_browser_phone_routes',
    'test_browser_phone_ui',
    'test_browser_phone_view',
    'test_browser_pm_code',
    'test_browser_presence',
    'test_browser_presence_corrections',
    'test_browser_process_view',
    'test_browser_screen_focus',
    'test_browser_sharing',
    'test_browser_tailnet',
    'test_browser_ui_layout',
    'test_browser_ui_panels',
    'test_browser_ui_releases',
    'test_browser_ui_rfb',
    'test_browser_ui_scrollbar',
    'test_browser_ui_served',
    'test_browser_ui_sizing',
    'test_browser_ui_steps',
    'test_browser_ui_system',
    'test_browser_ui_theme',
    'test_browser_ui_usage',
    'test_browser_ui_v3',
    'test_ci_pipeline',
    'test_claude_link',
    'test_claude_usage',
    'test_cleanup_state',
    'test_closed_tab_1370',
    'test_codex_clipboard',
    'test_codex_gemini_analysts_1305',
    'test_coordinators_return_1304',
    'test_delivery',
    'test_dev_phone',
    'test_evidence',
    'test_fallback_drill',
    'test_former_coordinator_mail_199',
    'test_gemini_return_1304',
    'test_hermes_boundary',
    'test_hermes_env',
    'test_hermes_update',
    'test_install_precompile_1372',
    'test_installed_release',
    'test_inventory',
    'test_layout_move',
    'test_lead_tasks',
    'test_links_land_854',
    'test_machine_update',
    'test_maintenance_inputs',
    'test_manage',
    'test_neighbour',
    'test_neighbour_restart',
    'test_om_settled_ops',
    'test_one_tap_1303',
    'test_orca_agents_survive_1325',
    'test_orca_maintenance',
    'test_orca_projects',
    'test_orca_sidebar',
    'test_orca_update',
    'test_orca_window',
    'test_password_manager',
    'test_phone_container_exclusion_1371',
    'test_pins',
    'test_pm_api',
    'test_pm_certs',
    'test_pm_cli',
    'test_pm_csv',
    'test_pm_integration',
    'test_pm_store',
    'test_pm_sync',
    'test_pod_reads',
    'test_polkit',
    'test_projects',
    'test_protected_install',
    'test_protected_tree',
    'test_rebuild',
    'test_redact',
    'test_release_build',
    'test_release_identity',
    'test_release_lane',
    'test_replaced_mail_176',
    'test_report',
    'test_restart_replays_1304',
    'test_restart_window_1222',
    'test_restart_window_freeze',
    'test_restart_window_plan',
    'test_restart_window_preflight',
    'test_retention',
    'test_retired_tools',
    'test_return_after_reboot_152',
    'test_roles_thin',
    'test_seat_recovery_663',
    'test_seats_return_1304',
    'test_second_orca_start_1304',
    'test_secrets',
    'test_secrets_access_289',
    'test_secrets_admission',
    'test_secrets_broker',
    'test_secrets_setup',
    'test_send_guard',
    'test_settings_b2b_names',
    'test_settings_browser_guide',
    'test_settings_c1_list',
    'test_settings_e2_e3',
    'test_settings_generators',
    'test_settings_home_paths',
    'test_settings_home_system',
    'test_settings_nonrisk_names',
    'test_settings_owner_words',
    'test_settings_texts_1',
    'test_settings_texts_2',
    'test_settings_texts_3',
    'test_settings_texts_4',
    'test_settings_texts_5',
    'test_settings_windows_export',
    'test_tools',
    'test_two_messages_1302',
    'test_unanswered_read_1304',
    'test_update',
    'test_vault',
    'test_vault_cli',
    'test_verification_tiers',
    'test_version_order',
    'test_viewer_name_integration',
    'test_windows',
    'test_workstation_key_recovery',
    'test_ws',
)

VARIANTS = ('no-gateway', 'with-gateway')

_SITECUSTOMIZE = """\
import os
import pathlib
import sys
import traceback

_cfg = os.environ.get('OM_C1_SETTINGS_FILE')
if _cfg:
    try:
        _repo = os.environ.get('OM_C1_REPO_ROOT')
        if _repo:
            _lib = str(pathlib.Path(_repo) / 'kit' / 'lib')
            if _lib not in sys.path:
                sys.path.insert(0, _lib)
        import om_settings
        _path = pathlib.Path(_cfg)
        om_settings.SETTINGS_PATH = _path
        if hasattr(om_settings, '_check_step1_compatibility'):
            om_settings._check_step1_compatibility = lambda data: []
        om_settings.load_core = lambda _p=_path: om_settings.load(
            _p, owner_uid=os.getuid(), check_mode=True, check_account=False
        )
        om_settings._snapshot.cache_clear()
        # Verify the second settings file loads right away so a broken harness never falls back silently.
        if om_settings.core_snapshot()['owner_name'] != 'alex':
            raise RuntimeError('c1 sitecustomize failed to activate second settings')
    except BaseException:
        traceback.print_exc()
        os._exit(97)
"""


def _toml_scalar(value: object) -> str:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (list, tuple)):
        return '[' + ', '.join(json.dumps(item) for item in value) + ']'
    raise TypeError(f'Unsupported TOML value: {value!r}')


def render_settings(variant: str) -> str:
    if variant not in VARIANTS:
        raise ValueError(f'Unknown variant: {variant!r}; expected one of {VARIANTS}')
    lib = str(ROOT / 'kit' / 'lib')
    if lib not in sys.path:
        sys.path.insert(0, lib)
    import om_settings

    data = om_settings.public_example_values()
    data.update({
        'owner_name': 'alex',
        'linux_user': 'alex',
        'home': '/home/alex',
        'machine_name': 'anvil',
        'github_user': 'alex-dev',
        'time_zone': 'Europe/Berlin',
        'locale': 'de_DE.UTF-8',
        'keyboard': 'de',
        'projects': ['north-app'],
        'dev_vcpu': 16,
        'domain': 'north.test',
        'web_address': 'ui.north.test',
        'dev_lan': '192.0.2.20',
        'workstations': ['desk-a', 'desk-b'],
        'esxi_lan': '192.0.2.10' if variant == 'with-gateway' else '',
        'public_ipv4': '198.51.100.20' if variant == 'with-gateway' else '',
    })
    data['preview']['address'] = 'previews.north.test'
    data['secrets']['main_project'] = 'vault-north'
    data['accounts']['doctl_context'] = 'north-ops'
    data['passwords']['environment'] = 'staging'
    data['backups']['branch'] = 'backup'
    data['backups']['repo'] = 'alex-dev/north-state'
    data['telegram']['owner_id'] = '987654321'
    data['telegram']['digest_job'] = '0123456789ab'
    data['telegram']['previous_digest_job'] = 'fedcba987654'
    if variant == 'with-gateway':
        data['gateway']['enabled'] = True
        data['gateway']['host'] = 'gate-1'
        data['gateway']['lan'] = '192.0.2.21'
        data['gateway']['ssh_user'] = 'edgeops'
        data['gateway']['ssh_host_key'] = 'ssh-ed25519 ' + 'A' * 68
        data['tailscale']['login'] = 'alex@north.test'
    else:
        data['gateway']['enabled'] = False
        data['gateway']['host'] = ''
        data['gateway']['lan'] = ''
        data['gateway']['ssh_user'] = ''
        data['gateway']['ssh_host_key'] = ''
        data['tailscale']['login'] = ''

    lines = [f'{k} = {_toml_scalar(v)}' for k, v in data.items() if not isinstance(v, dict)]
    for section, table in data.items():
        if isinstance(table, dict):
            lines.append('')
            lines.append(f'[{section}]')
            lines.extend(f'{k} = {_toml_scalar(v)}' for k, v in table.items())
    return '\n'.join(lines) + '\n'


def check_modules(root: pathlib.Path = ROOT) -> None:
    if not MODULES:
        raise SystemExit('tools/c1-second-settings.py: MODULES must not be empty')
    if list(MODULES) != sorted(MODULES):
        raise SystemExit('tools/c1-second-settings.py: MODULES must be sorted')
    if len(set(MODULES)) != len(MODULES):
        raise SystemExit('tools/c1-second-settings.py: MODULES contains duplicates')
    existing = {p.stem for p in (root / 'tests').glob('test_*.py')}
    missing = sorted(set(MODULES) - existing)
    if missing:
        raise SystemExit('tools/c1-second-settings.py: unknown test modules: ' + ', '.join(missing))


def run_variant(
    variant: str,
    jobs: int,
    timings_out: str | None,
    baseline_skipped_path: str | None = None,
    baseline_planned_path: str | None = None,
) -> int:
    check_modules()
    base_tmp = os.environ.get('RUNNER_TEMP') or None
    with tempfile.TemporaryDirectory(prefix=f'c1-{variant}-', dir=base_tmp) as tmp:
        tmp_path = pathlib.Path(tmp)
        settings_file = tmp_path / f'c1-settings-{variant}.toml'
        settings_file.write_text(render_settings(variant), encoding='utf-8')
        settings_file.chmod(0o644)
        lift_dir = tmp_path / 'site'
        lift_dir.mkdir()
        (lift_dir / 'sitecustomize.py').write_text(_SITECUSTOMIZE, encoding='utf-8')

        env = os.environ.copy()
        prev_py = env.get('PYTHONPATH', '')
        env['PYTHONPATH'] = str(lift_dir) + (os.pathsep + prev_py if prev_py else '')
        env['OM_C1_SETTINGS_FILE'] = str(settings_file)
        env['OM_C1_REPO_ROOT'] = str(ROOT)

        expected_gw = variant == 'with-gateway'
        expected_edge = 'gate-1' if expected_gw else ''
        prove = (
            'import sys, om_core, om_settings\n'
            'snap = om_settings.core_snapshot()\n'
            'builtin = om_settings.fallback_values()\n'
            'if om_core.OWNER != "alex": raise SystemExit(f"wrong OWNER: {om_core.OWNER!r}")\n'
            'if om_core.GITHUB_USER != "alex-dev": raise SystemExit(f"wrong GITHUB_USER: {om_core.GITHUB_USER!r}")\n'
            'if om_core.DEV_HOST != "anvil": raise SystemExit(f"wrong DEV_HOST: {om_core.DEV_HOST!r}")\n'
            f'if om_core.EDGE_HOST != {expected_edge!r}: raise SystemExit(f"wrong EDGE_HOST: {{om_core.EDGE_HOST!r}}")\n'
            'gw = snap["gateway"]["enabled"]\n'
            f'if gw is not {expected_gw!r}: raise SystemExit(f"wrong gateway.enabled: {{gw!r}}")\n'
            'def _flat(d, prefix=""):\n'
            '    out = {}\n'
            '    for k, v in d.items():\n'
            '        p = f"{prefix}.{k}" if prefix else k\n'
            '        if isinstance(v, dict): out.update(_flat(v, p))\n'
            '        else: out[p] = v\n'
            '    return out\n'
            'fs, fb = _flat(snap), _flat(builtin)\n'
            'changed = sorted(k for k in fs if fs[k] != fb.get(k))\n'
            'unchanged = sorted(k for k in fs if fs[k] == fb.get(k))\n'
            'for req in ("owner_name", "linux_user", "home", "machine_name", "github_user", '
            '"domain", "web_address", "dev_lan", "preview.address", "secrets.main_project"):\n'
            '    if fs[req] == fb[req]: raise SystemExit(f"{req} equals built-in {fb[req]!r}")\n'
            'print(f"PROVED c1 settings: owner={om_core.OWNER} github={om_core.GITHUB_USER} '
            'machine={om_core.DEV_HOST} gateway={gw}")\n'
            'print("PROVED changed vs built-in:", ", ".join(changed))\n'
            'print("NOTE unchanged (equals built-in, not counted as tested):", ", ".join(unchanged))\n'
        )
        proof = subprocess.run([sys.executable, '-c', prove], cwd=ROOT, env=env)
        if proof.returncode != 0:
            return proof.returncode

        report_path = pathlib.Path(timings_out) if timings_out else (tmp_path / f'c1-{variant}.json')
        argv = ['--only', ','.join(MODULES), '--jobs', str(jobs), '--timings-out', str(report_path)]

        driver = (
            'import importlib, sys\n'
            'import om_core, om_settings\n'
            'if om_core.OWNER != "alex" or om_core.GITHUB_USER != "alex-dev" '
            f'or om_settings.core_snapshot()["gateway"]["enabled"] is not {expected_gw!r}:\n'
            '    raise SystemExit("c1 second-settings hook not active in test runner")\n'
            'sys.path.insert(0, "tools")\n'
            'runner = importlib.import_module("run-tests")\n'
            'runner.lower_priority()\n'
            'runner.hide_installed()\n'
            'runner.KEEP_TEST_TIMES = 0\n'
            'sys.exit(runner.main(sys.argv[1:]))\n'
        )
        proc = subprocess.run([sys.executable, '-c', driver, *argv], cwd=ROOT, env=env)
        if proc.returncode != 0:
            return proc.returncode

        data = json.loads(report_path.read_text(encoding='utf-8'))
        ran_mods = {unit.split('[')[0] for unit in data.get('modules', {})}
        expected_mods = set(MODULES)
        missing_mods = sorted(expected_mods - ran_mods)
        failed_tests = data.get('failed_tests', {})
        failed_units = data.get('failed_units', [])
        if not data.get('ok') or missing_mods or failed_tests or failed_units:
            print(
                f'FAIL c1 verification ({variant}): ok={data.get("ok")} '
                f'missing_mods={missing_mods} failed_units={failed_units}',
                file=sys.stderr,
            )
            return 1

        baseline_ids = None
        if baseline_skipped_path:
            rows = json.loads(pathlib.Path(baseline_skipped_path).read_text(encoding='utf-8'))
            baseline_ids = {item['id'] for item in rows}

        baseline_planned_ids = None
        if baseline_planned_path:
            baseline_planned_ids = [
                line.strip()
                for line in pathlib.Path(baseline_planned_path).read_text(encoding='utf-8').splitlines()
                if line.strip()
            ]

        tools_dir = str(ROOT / 'tools')
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        ci_groups = importlib.import_module('ci-groups')
        skipped_rows = data.get('skipped_tests', [])
        ran_ids, _whole_skipped, skipped_ids = ci_groups.verify_test_coverage(
            data.get('planned_tests', []),
            data.get('started_tests', []),
            skipped_rows,
            baseline_skipped=baseline_ids,
            baseline_planned=baseline_planned_ids,
            modules=MODULES,
        )
        if skipped_rows:
            print(f'Skipped tests ({len(skipped_rows)}, all matched normal baseline):')
            for item in sorted(skipped_rows, key=lambda r: r['id']):
                print(f"  SKIP {item['id']}: {item.get('reason', '')}")
        print(
            f'PASS c1 second-settings ({variant}): owner=alex github=alex-dev '
            f'gateway={expected_gw} modules={len(ran_mods)} planned={len(data.get("planned_tests", []))} '
            f'ran={len(ran_ids)} skipped={len(skipped_ids)}'
        )
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='cmd', required=True)
    sub.add_parser('check', help='Validate the grow-only module list')
    p_run = sub.add_parser('run', help='Run MODULES under a second settings file')
    p_run.add_argument('--variant', choices=VARIANTS, required=True)
    p_run.add_argument('--jobs', type=int, default=4)
    p_run.add_argument('--timings-out', default='')
    p_run.add_argument('--baseline-skipped', default='')
    p_run.add_argument('--baseline-planned', default='')
    args = parser.parse_args(argv)
    if args.cmd == 'check':
        check_modules()
        print(f'PASS c1-second-settings: {len(MODULES)} modules')
        return 0
    return run_variant(
        args.variant,
        args.jobs,
        args.timings_out or None,
        args.baseline_skipped or None,
        args.baseline_planned or None,
    )


if __name__ == '__main__':
    raise SystemExit(main())
