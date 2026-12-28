#!/usr/bin/env python3
"""Run the c1 second-settings verification leg against ALL test modules except named exclusions.

Every module in tools/ci-groups.py runs under both second settings files:
- Variant A ('no-gateway'): gateway.enabled = false
- Variant B ('with-gateway'): gateway.enabled = true

Any new test file added to tests/test_*.py is automatically enrolled.
EXCLUDED may only hold explicitly justified temporary exceptions and may never grow silently.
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

# Explicitly justified temporary exclusions (module_name -> reason). May never grow silently.
EXCLUDED: dict[str, str] = {
    'test_hermes_preserve': 'rewritten by #263, follows after the rename',
}

VARIANTS = ('no-gateway', 'with-gateway')
PARTS = (1, 2)


def _load_ci_groups(root: pathlib.Path = ROOT):
    tools_dir = str(root / 'tools')
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    return importlib.import_module('ci-groups')


def enrolled_modules(part: int | None = None, root: pathlib.Path = ROOT) -> tuple[str, ...]:
    """Return sorted enrolled test modules from tools/ci-groups.py minus EXCLUDED.

    When `part` is 1 or 2, splits the ci-groups.py subjects into two balanced halves
    so hosted second-settings jobs run in parallel well within the job timeout.
    """
    ci_groups = _load_ci_groups(root)
    subjects = list(ci_groups.GROUPS.values())
    if part is None:
        chosen = subjects
    elif part == 1:
        chosen = subjects[:4]
    elif part == 2:
        chosen = subjects[4:]
    else:
        raise ValueError(f'Unknown part: {part!r}; expected one of {PARTS}')
    mods = {m for group in chosen for m in group} - set(EXCLUDED)
    return tuple(sorted(mods))


MODULES: tuple[str, ...] = enrolled_modules()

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
        _real_load_core = om_settings.load_core
        om_settings.SETTINGS_PATH = _path
        if hasattr(om_settings, '_check_step1_compatibility'):
            _real_step1 = om_settings._check_step1_compatibility
            def _c1_step1(data, _p=_path, _real=_real_step1):
                return [] if om_settings.SETTINGS_PATH == _p else _real(data)
            om_settings._check_step1_compatibility = _c1_step1
        def _c1_load_core(_p=_path, _real=_real_load_core):
            if om_settings.SETTINGS_PATH != _p:
                return _real()
            return om_settings.load(_p, owner_uid=os.getuid(), check_mode=True, check_account=False)
        om_settings.load_core = _c1_load_core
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
    existing = {p.stem for p in (root / 'tests').glob('test_*.py')}
    ci_groups = _load_ci_groups(root)
    grouped = {m for mods in ci_groups.GROUPS.values() for m in mods}
    for name, reason in EXCLUDED.items():
        if not isinstance(reason, str) or not reason.strip():
            raise SystemExit(f'tools/c1-second-settings.py: EXCLUDED[{name!r}] needs a non-empty reason')
        if name not in existing or name not in grouped:
            raise SystemExit(f'tools/c1-second-settings.py: EXCLUDED module no longer exists: {name}')
    all_enrolled = set(enrolled_modules(root=root))
    if not all_enrolled:
        raise SystemExit('tools/c1-second-settings.py: enrolled_modules() must not be empty')
    if all_enrolled | set(EXCLUDED) != existing:
        diff = sorted((all_enrolled | set(EXCLUDED)) ^ existing)
        raise SystemExit('tools/c1-second-settings.py: module coverage mismatch: ' + ', '.join(diff))
    p1 = set(enrolled_modules(part=1, root=root))
    p2 = set(enrolled_modules(part=2, root=root))
    if (p1 & p2) or (p1 | p2) != all_enrolled:
        raise SystemExit('tools/c1-second-settings.py: part 1 and part 2 must cleanly partition enrolled_modules()')


def run_variant(
    variant: str,
    jobs: int,
    timings_out: str | None,
    baseline_skipped_path: str | None = None,
    baseline_planned_path: str | None = None,
    part: int | None = None,
) -> int:
    check_modules()
    selected = enrolled_modules(part=part)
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
        argv = ['--only', ','.join(selected), '--jobs', str(jobs), '--timings-out', str(report_path)]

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
        expected_mods = set(selected)
        missing_mods = sorted(expected_mods - ran_mods)
        failed_tests = data.get('failed_tests', {})
        failed_units = data.get('failed_units', [])
        if not data.get('ok') or missing_mods or failed_tests or failed_units:
            print(
                f'FAIL c1 verification ({variant}, part={part}): ok={data.get("ok")} '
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

        ci_groups = _load_ci_groups()
        skipped_rows = data.get('skipped_tests', [])
        ran_ids, _whole_skipped, skipped_ids = ci_groups.verify_test_coverage(
            data.get('planned_tests', []),
            data.get('started_tests', []),
            skipped_rows,
            baseline_skipped=baseline_ids,
            baseline_planned=baseline_planned_ids,
            modules=selected,
        )
        if skipped_rows:
            print(f'Skipped tests ({len(skipped_rows)}, all matched normal baseline):')
            for item in sorted(skipped_rows, key=lambda r: r['id']):
                print(f"  SKIP {item['id']}: {item.get('reason', '')}")
        part_label = f' part={part}/2' if part is not None else ''
        print(
            f'PASS c1 second-settings ({variant}{part_label}): owner=alex github=alex-dev '
            f'gateway={expected_gw} modules={len(ran_mods)} planned={len(data.get("planned_tests", []))} '
            f'ran={len(ran_ids)} skipped={len(skipped_ids)} excluded={sorted(EXCLUDED)}'
        )
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='cmd', required=True)
    sub.add_parser('check', help='Validate module coverage and exclusions')
    p_run = sub.add_parser('run', help='Run enrolled modules under a second settings file')
    p_run.add_argument('--variant', choices=VARIANTS, required=True)
    p_run.add_argument('--part', type=int, choices=PARTS, default=None)
    p_run.add_argument('--jobs', type=int, default=4)
    p_run.add_argument('--timings-out', default='')
    p_run.add_argument('--baseline-skipped', default='')
    p_run.add_argument('--baseline-planned', default='')
    args = parser.parse_args(argv)
    if args.cmd == 'check':
        check_modules()
        print(f'PASS c1-second-settings: {len(enrolled_modules())} enrolled, {len(EXCLUDED)} excluded')
        return 0
    return run_variant(
        args.variant,
        args.jobs,
        args.timings_out or None,
        args.baseline_skipped or None,
        args.baseline_planned or None,
        args.part,
    )


if __name__ == '__main__':
    raise SystemExit(main())
