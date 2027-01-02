#!/usr/bin/env python3
"""Hosted test groups and reports."""
import html
import json
import math
import os
import pathlib
import sys
from collections import Counter


# Matrix order. Add each new test module to exactly one subject.
GROUPS = {
    'Layout & theme': """
        test_browser_ui_layout test_browser_ui_s0 test_browser_ui_scrollbar test_browser_ui_theme
        test_browser_ui_topbar_more test_style
    """.split(),
    'Pages & panels': """
        test_browser_ui_panels test_browser_ui_previews test_browser_ui_releases test_browser_ui_sizing
        test_browser_ui_steps test_browser_ui_v3 test_preview
    """.split(),
    'Dashboard & system': """
        test_browser_ui_agents test_browser_ui_system test_browser_ui_usage test_claude_usage test_doctor
        test_om_board test_om_comms test_om_digest test_om_projection test_om_settled_ops test_om_status
        test_om_ui test_system_view
    """.split(),
    'Phone & viewer': """
        test_browser_fold test_browser_fold_adb test_browser_fold_control test_browser_fold_vnc
        test_browser_phone test_browser_phone_prompt test_browser_phone_routes test_browser_phone_ui
        test_browser_phone_view test_browser_presence test_browser_presence_corrections
        test_browser_process_view test_browser_screen_focus test_browser_sharing test_browser_ui
        test_browser_ui_identity test_browser_ui_rfb test_browser_viewer test_dev_phone
        test_phone_container_exclusion_1371 test_viewer_contract test_viewer_name_integration test_windows test_ws
    """.split(),
    'Browser engine & routes': """
        test_browser_access test_browser_agents test_browser_certs test_browser_commands test_browser_controller
        test_browser_ctl_failures test_browser_engine_suite test_browser_facade test_browser_host
        test_browser_instances test_browser_launch test_browser_login
        test_browser_mcp_adapter test_browser_native test_browser_native_ctl test_browser_password_policy
        test_browser_passwords test_browser_pm_code test_browser_preserve test_browser_staging
        test_browser_tailnet test_browser_tls test_browser_ui_proxy test_browser_ui_served test_neighbour
        test_network test_site_routes
    """.split(),
    'Watch, seats & host': """
        test_afk test_agent test_agent_questions test_agents_quota test_agents_survive_step2a_1325 test_analyst_plans
        test_analysts_return_1304 test_claude_link test_closed_tab_1370 test_codex_clipboard
        test_codex_gemini_analysts_1305 test_coordinator_launch test_coordinator_recovery_1166
        test_coordinators_return_1304 test_fallback_drill test_former_coordinator_mail_199
        test_gemini_return_1304 test_lead_tasks test_monitor
        test_neighbour_restart test_one_coordinator_tab_1304 test_one_run_one_seat_1304 test_one_tap_1303
        test_one_way_back_1304
        test_orca test_orca_agents_survive_1325 test_orca_maintenance test_orca_names test_orca_projects
        test_orca_sidebar test_orca_update test_orca_window test_owner_pts test_pod_reads test_project_contract
        test_project_create test_project_git test_project_migrate test_projects test_reboot_saves_seats
        test_replaced_mail_176 test_restart_recovery_421 test_restart_replays_1304
        test_restart_window_1222 test_restart_window_freeze test_restart_window_plan
        test_restart_window_preflight test_resume_stopped test_return_after_reboot_152 test_roles_thin test_seat_recovery_663
        test_seat_report test_seats_return_1304 test_second_orca_start_1304 test_start_ready test_trusted_orca
        test_unanswered_read_1304 test_watch_search_reason test_worktree test_wp31_host_mcp_quota
    """.split(),
    'Telegram, cards & settings': """
        test_admin test_admin_activate test_admin_binding test_admin_callers test_admin_capabilities
        test_admin_capabilities_pm test_admin_cli test_admin_dev test_admin_edge test_admin_git
        test_admin_github test_admin_idempotency test_admin_mcp test_admin_mcp_concierge test_admin_migrate
        test_admin_owner test_admin_pod test_admin_setup test_admin_store_publication test_admin_vault test_auth
        test_auth_heal test_auth_registry test_confirm_cards test_decisions test_owner_requests
        test_password_manager test_pins test_pm_api test_pm_certs test_pm_cli test_pm_csv test_pm_integration
        test_pm_integration_admin test_pm_preserve test_pm_store test_pm_sync test_policy test_polkit
        test_redact test_request_retirement test_secrets test_secrets_access_289 test_secrets_admission
        test_secrets_broker test_secrets_setup test_send_guard test_settings test_settings_step2a test_tasks_ask
        test_telegram_relay test_two_messages_1302 test_vault test_vault_cli
    """.split(),
    'Install, Windows & tools': """
        test_ci_pipeline test_cleanup_state test_task_cleanup_apply test_cli test_core test_delivery test_docs test_evidence test_hermes
        test_hermes_boundary test_hermes_broker test_hermes_env test_hermes_preserve test_hermes_recovery
        test_hermes_update test_install test_install_precompile_1372 test_installed_release test_inventory
        test_links_land_854 test_machine_update test_maintenance_inputs test_manage test_native_guard
        test_deep_review_169 test_protected_install test_protected_tree test_rebuild
        test_release_build test_release_identity
        test_release_lane test_release_transaction test_report test_retention test_retired_tools
        test_ship_install test_toolchain test_tools test_update test_version_order
        test_workstation_key_recovery test_pod_install test_pod_return_continuity
    """.split(),
}


def check_groups(groups, expected):
    counts = Counter(module for modules in groups.values() for module in modules)
    missing = set(expected) - counts.keys()
    if missing:
        raise SystemExit(f"Add {', '.join(sorted(missing))} to one group in tools/ci-groups.py.")
    extra = counts.keys() - set(expected)
    repeated = {module for module, count in counts.items() if count > 1}
    if extra or repeated or not all(groups.values()):
        raise SystemExit(f'Invalid groups in tools/ci-groups.py: empty group or extra/repeated modules '
                         f'{sorted(extra | repeated)}')


def reports(root, run, sha, groups, attempts=None):
    """A partial rerun replaces only the parts that ran again. Never fall back on failure."""
    for part, (subject, modules) in enumerate(groups.items(), 1):
        prefix = f'timings-{run}-{sha}-{part}-'
        downloaded = (int(folder.name.removeprefix(prefix)) for folder in root.glob(prefix + '*'))
        # A rerun may only announce the parts it repeated. Never look below
        # either the job's attempt number or the highest downloaded attempt.
        announced = int((attempts or {}).get(f'part{part}', 0))
        newest = max(announced, max(downloaded, default=0))
        report = root / f'{prefix}{newest}' / f'tests-{part}.json'
        if not report.is_file():
            raise SystemExit(f'Missing report for {subject}')
        row = json.loads(report.read_text())
        if (row['ok'] is not True or row['shard'] != '1/1' or row['units'] != row['planned_units']
                or len(row['units']) != len(set(row['units'])) or set(row['modules']) != set(modules)
                or {tid.partition('.')[0] for tid in row['planned_tests']} != set(modules)):
            raise SystemExit(f'Incomplete or incorrect test group: {subject}')
        yield row


DURATIONS = pathlib.Path(__file__).resolve().parents[1] / 'tests/durations.json'
STALE_DELTA_SECONDS = 20.0
STALE_RATIO = 3.0


def stale_durations(row, durations=None):
    """Advisory list of modules whose measured hosted time diverges sharply from tests/durations.json."""
    modules = row.get('modules')
    if not isinstance(modules, dict) or not modules:
        return []
    if durations is None:
        try:
            durations = json.loads(DURATIONS.read_text())
        except (OSError, ValueError, RecursionError):
            return []
    if not isinstance(durations, dict):
        return []
    stale = []
    for name, stats in modules.items():
        if not isinstance(stats, dict) or name not in durations:
            continue
        tests_sec = stats.get('tests')
        overhead = stats.get('overhead', 0.0)
        processes = stats.get('processes', 1)
        recorded = durations.get(name)
        if (not isinstance(tests_sec, (int, float)) or isinstance(tests_sec, bool)
                or not isinstance(overhead, (int, float)) or isinstance(overhead, bool)
                or not isinstance(processes, int) or isinstance(processes, bool) or processes < 1
                or not isinstance(recorded, (int, float)) or isinstance(recorded, bool)):
            continue
        try:
            tests_f = float(tests_sec)
            overhead_f = float(overhead)
            recorded_f = float(recorded)
            actual = tests_f + overhead_f * processes
        except OverflowError:
            continue
        if (not math.isfinite(tests_f) or tests_f < 0
                or not math.isfinite(overhead_f) or overhead_f < 0
                or not math.isfinite(recorded_f) or recorded_f <= 0
                or not math.isfinite(actual)):
            continue
        delta = abs(actual - recorded_f)
        ratio = max(actual, recorded_f) / max(min(actual, recorded_f), 0.1)
        if delta >= STALE_DELTA_SECONDS and ratio >= STALE_RATIO:
            stale.append((delta, name, recorded_f, actual))
    stale.sort(key=lambda item: (-item[0], item[1]))
    return [f'{name}: recorded {rec:.1f}s vs measured {act:.1f}s' for _, name, rec, act in stale[:10]]


def summary(row, output=None, *, durations=None):
    """Keep the test names visible even if the runner returned a failure."""
    diagnostics = row.get('diagnostic_tests', {})
    failures = [test for unit in row['failed_units']
                for test in row['failed_tests'].get(unit) or diagnostics.get(unit) or [unit]]
    sites = row.get('failure_sites', {})
    lines = [f"{test} — {sites.get(test, 'Failed')}" for test in failures[:10]]
    if len(failures) > 10:
        lines[-1] += f' (and {len(failures) - 10} more)'
    for line in lines:
        escaped = line.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
        print(f'::error::{escaped}')
    skips = [f"{item['id']} — {item['reason']}" for item in row['skipped_tests']]
    times = sorted(row['tests'].items(), key=lambda pair: (-pair[1], pair[0]))[:10]
    slow = [f'{seconds:.3f}s  {test}' for test, seconds in times]
    stale = stale_durations(row, durations)
    if stale:
        print('Stale durations (tests/durations.json): ' + '; '.join(stale))
    for heading, items in [('Failures', lines), ('Skipped', skips), ('Slowest tests', slow),
                           ('Stale durations', stale)]:
        if items:
            print(f'### {heading}\n', file=output)
            print('<pre>' + html.escape('\n'.join(items)) + '</pre>\n', file=output)


def inventory(root, out, expected, attempts=None):
    check_groups(GROUPS, expected)
    out.mkdir(parents=True, exist_ok=True)
    modules, units, times = set(), set(), {}
    planned_all, started_all, skipped_rows = [], [], []
    for row in reports(root, os.environ['GITHUB_RUN_ID'], os.environ['GITHUB_SHA'], GROUPS, attempts):
        if units.intersection(row['units']) or set(times).intersection(row['tests']):
            raise SystemExit('Duplicate test or unit across groups')
        units.update(row['units'])
        times.update(row['tests'])
        modules.update(row['modules'])
        planned_all.extend(row['planned_tests'])
        started_all.extend(row['started_tests'])
        skipped_rows.extend(row['skipped_tests'])
    if modules != expected:
        raise SystemExit(f'Test inventory mismatch {sorted(modules ^ expected)}')
    skipped_ids = [item['id'] for item in skipped_rows]
    for label, ids in (('planned', planned_all), ('started', started_all), ('skipped', skipped_ids)):
        if len(ids) != len(set(ids)):
            raise SystemExit(f'Duplicate {label} test IDs in inventory')
    whole_skipped = {tid for tid in skipped_ids if '@' not in tid}
    subtest_skipped = {tid for tid in skipped_ids if '@' in tid}
    started_set = set(started_all)
    if started_set | whole_skipped != set(planned_all):
        raise SystemExit('Planned vs started/skipped test inventory mismatch')
    if not all(tid.partition('@')[0] in started_set for tid in subtest_skipped):
        raise SystemExit('Skipped subtest parent missing from started tests')
    ran_ids = sorted(tid for tid in started_all if tid not in whole_skipped)
    (out / 'tests-ran.txt').write_text('\n'.join(ran_ids) + '\n')
    (out / 'tests-planned.txt').write_text('\n'.join(sorted(planned_all)) + '\n')
    (out / 'tests-skipped.json').write_text(
        json.dumps(sorted(skipped_rows, key=lambda r: r['id']), indent=2) + '\n')
    (out / 'test-times.json').write_text(json.dumps({k: times[k] for k in sorted(times)}, indent=2) + '\n')
    print(f'{len(modules)} modules, {len(units)} units, {len(planned_all)} planned, {len(ran_ids)} ran, {len(skipped_ids)} skipped')


def main():
    if sys.argv[1] == 'inventory':
        temp = pathlib.Path(os.environ['RUNNER_TEMP'])
        expected = {p.stem for p in pathlib.Path('tests').glob('test_*.py')}
        attempts = json.loads(os.environ['TEST_ATTEMPTS'])
        if not attempts:
            raise SystemExit('Missing test job attempt numbers')
        return inventory(temp / 'reports', temp / 'inventory', expected, attempts)
    with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as out:
        summary(json.loads(pathlib.Path(sys.argv[1]).read_text()), out)


if __name__ == '__main__':
    main()
