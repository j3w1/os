"""Read-only capacity drill for coordinator tiers and normal Pod profiles."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

import om_coordinator_launch as launch
import om_core as c
import om_pod_reads as pod
import om_quota_handoff as quota
import om_roles_thin as roles
from om_shared_fmt import short_time


PROFILES = ('review-fast', 'review-deep', 'build-fast', 'build-deep',
            'scout', 'scout-fast', 'scout-deep', 'challenger')
SCENARIOS = (('codex',), ('codex', 'agy-claude'))
ROUTE_KEYS = ('agent', 'model', 'effort')
COORDINATOR_TIERS = ('standard', 'complex')

# `pod config --json` can end due overlays and flush notices. Use the installed
# parser and derive the applicable profiles in memory, as the calling owner.
POD_DRILL_CONFIG = '''
import fcntl, json, math, os, stat, sys, time
from pathlib import Path

if os.geteuid() != 0:
    _xdg = os.environ.get('XDG_DATA_HOME')
    _lp = (Path(_xdg) if _xdg and Path(_xdg).is_absolute() else Path.home() / '.local/share') / 'pod/.runtime.lock'
    try:
        _lock_fd = os.open(_lp, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except (FileNotFoundError, NotADirectoryError):
        _lock_fd = None
    except OSError as _exc:
        sys.exit(f'pod: runtime lock unsafe ({_exc})')
    if _lock_fd is not None:
        if not stat.S_ISREG(os.fstat(_lock_fd).st_mode):
            os.close(_lock_fd)
            sys.exit('pod: runtime lock unsafe (not a regular file)')
        try:
            _raw = float(os.environ.get('POD_RUNTIME_LOCK_WAIT_S') or 5.0)
            _wait = min(max(_raw, 0.05), 10.0) if math.isfinite(_raw) else 5.0
        except ValueError:
            _wait = 5.0
        _end = time.monotonic() + _wait
        while True:
            try:
                fcntl.flock(_lock_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= _end:
                    os.close(_lock_fd)
                    sys.exit('pod: Pod is being updated or repaired by OS; wait a moment and retry.')
                time.sleep(0.05)
        os.environ['POD_RUNTIME_LOCK_HELD'] = str(os.getpid())
sys.path.insert(0, sys.argv[1])
from pod import overlays, routefile

prefs = routefile.load_raw()
now = overlays.now_utc()
due = overlays._due_candidates(prefs, now=now)
if due:
    prefs = overlays._derive_ended(prefs, due, ended_at=overlays.format_utc(now))
profiles = routefile.effective_profiles(prefs)
labels = set(prefs.enabled()) | {label for profile in profiles.values() for label in profile.routes}
print(json.dumps({
    'path': str(prefs.path), 'status': prefs.status, 'enabled': prefs.enabled(),
    'preferred': prefs.preferred, 'pinned': prefs.pinned,
    'paused_agents': prefs.paused_agents, 'soft_drained_agents': prefs.soft_drained_agents,
    'paused_meta': {key: routefile.hold_as_dict(hold) for key, hold in prefs.paused_meta.items() if hold.has_metadata},
    'soft_drained_meta': {key: routefile.hold_as_dict(hold) for key, hold in prefs.soft_drained_meta.items() if hold.has_metadata},
    'role_holds': routefile.role_holds_view(prefs), 'review_agents': prefs.review_agents,
    'anthropic_routes': [label for label in labels if routefile.route_family(label) == 'Anthropic'],
    'profiles': {name: {'role': profile.role, 'routes': profile.routes}
                 for name, profile in profiles.items()},
}))
'''


def _read_pod_config():
    try:
        proc = subprocess.run(
            [sys.executable, '-IB', '-c', POD_DRILL_CONFIG, str(c.HOME / '.agents/skills')],
            cwd=c.HOME, stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return pod.successful_status(proc.returncode, proc.stdout) or {}


def _label(route):
    return '/'.join(route[key] for key in ROUTE_KEYS)


def _coordinator_chains():
    tiers = getattr(roles, 'COORDINATOR_ROUTES_BY_TIER', None)
    if tiers is not None:
        return tiers, False
    standard = roles.COORDINATOR_DEFAULT_ROUTES
    return {'standard': standard, 'complex': tuple(dict(route, effort='high') for route in standard)}, True


def _worker_profile(config, name):
    profiles = config.get('profiles')
    profile = profiles.get(name) if isinstance(profiles, dict) else None
    if not isinstance(profile, dict):
        return None, ()
    role, labels = profile.get('role'), profile.get('routes')
    if (role not in ('review', 'implement', 'investigate') or not isinstance(labels, list)
            or any(not isinstance(label, str) or not pod.LABEL.fullmatch(label) for label in labels)):
        return None, ()
    return role, tuple(dict(zip(ROUTE_KEYS, label.split('/'))) for label in labels)


def _worker_history(now):
    try:
        records, problems = pod.read_all_objective_logs(pod.pod_objectives_home(home=c.HOME),
                                                       include_launches=True)
    except pod.Problem:
        return {}, False
    latest = {}
    for record in records:
        for row in record['launches']:
            key = (row['profile'], row['route'])
            stamp = row['at']
            if stamp > latest.get(key, '') and short_time(stamp, now):
                latest[key] = stamp
    return latest, not problems


def _coordinator_history(now):
    latest = {}
    complete = True
    for path in roles.CLAUDE_STATUS_DIR.glob('*/*/*.coordinator'):
        try:
            before = path.lstat()
            record = roles.read_status_file(path)
            after = path.lstat()
            if not launch._valid_coordinator_record(record):
                complete = False
                continue
            terminal = record['terminal']
            expected = launch.coordinator_status_path(terminal['worktreePath'], terminal['handle'])
        except (OSError, ValueError, roles.RecordError, launch.Refused):
            complete = False
            continue
        if (path != expected or before.st_mtime_ns != after.st_mtime_ns
                or before.st_ino != after.st_ino or before.st_dev != after.st_dev):
            complete = False
            continue
        label = _label(record['route'])
        if short_time(after.st_mtime, now):
            key = ('coordinator-' + record.get('tier', 'standard'), label)
            latest[key] = max(after.st_mtime, latest.get(key, 0))
    return latest, complete


def _row(name, chain, unavailable, *, role, enabled, holds, snapshot, claude_reading, now, history, blocked):
    scenario_holds = dict(holds, paused_agents=set(holds['paused_agents']) | unavailable)
    first = None
    landing = None
    for route in chain:
        if unavailable.intersection(quota._coordinator_hold_targets(route)):
            continue
        label = _label(route)
        assessment = quota.assess_coordinator_step(
            route, holds=scenario_holds, quota_snapshot=snapshot, claude_reading=claude_reading, now=now,
        )
        reasons = list(blocked) + assessment['reasons']
        if label not in enabled:
            reasons.append('route_disabled')
        attempt = {'route': label, 'eligible': not reasons, 'reasons': reasons,
                   'last_launch': short_time(history.get((name, label)), now) or None}
        if first is None:
            first = attempt
        if not reasons:
            landing = attempt
            break
    return {'role': name, 'first_after_simulated_outage': first, 'landing': landing,
            'reason': None if landing else ('no_eligible_route' if first else 'no_route_in_scenario')}


def build_report(config, snapshot, *, tiers, complex_projected, history, now, claude_reading=None):
    routes = pod.routes(config)
    holds = quota.parse_pod_config_holds(config, now=now)
    enabled = routes.enabled if routes else frozenset()
    blocked = [] if routes and holds['ok'] else ['pod_config_unreadable']
    snapshot = snapshot or {}
    held_roles = {entry['role'] for entry in config.get('role_holds', [])}
    review_agents = config.get('review_agents')
    anthropic_routes = set(config.get('anthropic_routes', ()))
    coordinator_blocks = []
    if snapshot.get('ok') is not True:
        coordinator_blocks.append('coordinator_quota_unreadable')
    candidates = [(f'coordinator-{tier}', tiers[tier], 'coordinator', coordinator_blocks)
                  for tier in COORDINATOR_TIERS]
    for name in PROFILES:
        role, chain = _worker_profile(config, name)
        pin = routes.pinned if routes and role else None
        role_blocks = ['role_held'] if role in held_roles else []
        if pin:
            chain = (dict(zip(ROUTE_KEYS, pin.split('/'))),)
        if role == 'review':
            if pin and (pin in anthropic_routes or review_agents and chain[0]['agent'] not in review_agents):
                role_blocks.append('reviewer_agent_not_allowed')
            elif not pin:
                if review_agents:
                    chain = tuple(route for route in chain if route['agent'] in review_agents)
                chain = tuple(sorted(chain, key=lambda route: _label(route) in anthropic_routes))
        candidates.append((name, chain, role, role_blocks))

    codex_pool = snapshot.get('pools', {}).get('codex', {})
    codex_route = next(step for step in tiers['standard'] if step['agent'] == 'codex')
    codex_actual = quota.assess_coordinator_step(codex_route, holds=holds, quota_snapshot=snapshot, now=now)
    codex_current = 'codex_quota_unreadable' not in codex_actual['reasons']
    windows = {name: quota._valid_window(codex_pool.get(name), now) if codex_current else None
               for name in ('weekly', 'session')}
    return {
        'observed_codex': {
            **{name: value['remaining_percent'] if value else None for name, value in windows.items()},
            'credits': codex_actual['credits_state'] if codex_current else 'unknown',
            'available': codex_actual['eligible'] and holds['ok'],
            'reasons': codex_actual['reasons'] + ([] if holds['ok'] else ['pod_config_unreadable']),
        },
        'complex_projected': complex_projected,
        'scenarios': [
            {'simulated_unavailable': list(scenario), 'roles': [
                _row(name, chain, set(scenario), role=role, enabled=enabled, holds=holds,
                     snapshot=snapshot, claude_reading=claude_reading, now=now, history=history,
                     blocked=blocked + role_blocks)
                for name, chain, role, role_blocks in candidates
            ]} for scenario in SCENARIOS
        ],
    }


def _format_report(report):
    codex = report['observed_codex']
    weekly, session = ('unobserved' if codex[key] is None else f'{codex[key]}%'
                       for key in ('weekly', 'session'))
    availability = 'yes' if codex['available'] else ', '.join(codex['reasons'])
    lines = [f"Observed Codex quota (weekly, session) {weekly}, {session}. "
             f"Credits {codex['credits']}. Availability {availability}."]
    if report['complex_projected']:
        lines.append('Complex coordinator chain is projected from the Standard chain at high effort.')
    if not report['history_complete']:
        lines.append('Some launch records could not be read.')
    for scenario in report['scenarios']:
        lines.append('Simulated unavailable ' + ', '.join(scenario['simulated_unavailable']))
        for row in scenario['roles']:
            first = row['first_after_simulated_outage']
            landing = row['landing']
            if landing:
                desc = f"{landing['route']}  eligible  last confirmed launch {landing['last_launch'] or 'unobserved'}"
            else:
                desc = 'held'
            if first and first != landing:
                desc += (f"  {first['route']}  {', '.join(first['reasons'])}"
                         f"  last confirmed launch {first['last_launch'] or 'unobserved'}")
            lines.append(f"  {row['role']:<22} {desc}")
    lines.append('Read-only capacity estimate using provider quota readings and recorded launches.')
    return '\n'.join(lines)


def main(argv):
    parser = argparse.ArgumentParser(prog='om-coordinator-launch fallback-drill')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    if os.geteuid() != c.uidgid()[0]:
        parser.error(f'Run as {c.OWNER}.')
    config = _read_pod_config()
    snapshot = launch._read_coordinator_quota(refresh_expired_codex=True)
    claude_reading = None
    if quota._claude_weekly_from_sources(None, snapshot, time.time())['stage'] == 'unknown':
        claude_reading = launch._read_coordinator_claude_usage()
    now = time.time()
    tiers, projected = _coordinator_chains()
    worker_history, worker_complete = _worker_history(now)
    coordinator_history, coordinator_complete = _coordinator_history(now)
    report = build_report(config, snapshot, tiers=tiers, complex_projected=projected, now=now,
                          history=worker_history | coordinator_history, claude_reading=claude_reading)
    report['history_complete'] = worker_complete and coordinator_complete
    print(json.dumps(report, sort_keys=True) if args.json else _format_report(report))
    return 0 if pod.routes(config) and quota.parse_pod_config_holds(config, now=now)['ok'] else 1
