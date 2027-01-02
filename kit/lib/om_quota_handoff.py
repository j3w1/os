"""Claude two-stage quota continuity, Antigravity pool holds and manual handoff helpers.

Claude pauses only when its weekly quota is empty.
Codex weekly usage is informational and dispatch can continue on credits at 0%.

Antigravity pauses new dispatches at a fresh exact zero (#834), independently for each
pool, with weekly precedence over five-hour windows. Timed session holds expire at reset.
Matched quota pauses clear at reset or on a fresh positive balance for that window.
OS migrates only its own matched legacy pool holds. A pool the provider refuses before its
reading says zero counts as empty until the weekly reset that Antigravity's own error log names (#1339).
Explicit manual fallback remains available.
"""
from __future__ import annotations

import datetime as dt
import errno
import html
import json
import math
import os
import pathlib
import re
import stat
import subprocess
import time

import om_core as c
from om_orca_quota import MAX_RESET_HORIZON_S

PROVIDERS = ('claude', 'codex', 'antigravity')
METERED_PROVIDERS = ('claude',)
AGY_POOLS = ('agy-gemini', 'agy-claude')
WEEKLY_RESET_POOLS = ('claude-max', 'codex', 'agy-gemini', 'agy-claude')
HOLD_TARGETS = PROVIDERS + AGY_POOLS
AGY_HOLD_OWNER = 'ce-quota'
AGY_DRAIN_REASON = 'quota drain'
AGY_PAUSE_REASON = 'quota pause'
AGY_SESSION_PAUSE_REASON = 'agy 5-hour window empty'
MAX_AGY_RESET_RECORDS = 32
RESET_JITTER_TOLERANCE_S = 120.0
# Antigravity's own error log (#1339). The wording names the pool; the reset time tells a weekly refusal from a short one.
AGY_LOG_DIR = c.HOME / '.gemini/antigravity-cli/log'
_AGY_LOG_NAME = re.compile(r'cli-[0-9A-Za-z_-]+\.log')
_AGY_LOG_REFUSAL = re.compile(
    rb'^E(\d\d)(\d\d) (\d\d):(\d\d):(\d\d)\.\d+ +\d+ errorreport\.go:\d+\] (?:agent executor error: )?generating and executing: '
    rb'transport error \(ResourceExhausted, HTTP 429\): (Individual|Third-party) quota reached\.[^\n]*? '
    rb'Resets in (?:(\d{1,4})h)?(?:(\d{1,2})m)?(\d{1,2})s\.', re.M)
_AGY_LOG_WORDING = re.compile(rb'^E\d{4} [\d:.]+ +\d+ errorreport\.go:\d+\] [^\n]*?(?:Individual|Third-party) quota reached', re.M)
_AGY_REFUSED_POOLS = {b'Individual': 'agy-gemini', b'Third-party': 'agy-claude'}
AGY_LOG_FIRST_LOOK_S = 86400
AGY_LOG_READ_LIMIT = 1024 * 1024
MAX_AGY_REFUSALS = 16
_AGY_SOURCES = frozenset(('agy-usage', 'orca'))
AGENT_LIST = re.compile(r'\[ *(?:[a-z][a-z0-9_-]*(?: *, *[a-z][a-z0-9_-]*)* *)?\]', re.ASCII)
AGENT_TOKEN = re.compile(r'[a-z][a-z0-9_-]*')
_POD_HOLD_OWNER = re.compile(r'[a-z][a-z0-9_.-]{0,63}')
_HOLD_META_REQUIRED = frozenset(('agent', 'reason', 'until', 'ttl'))
_HOLD_META_ALLOWED = _HOLD_META_REQUIRED | frozenset(('owner',))
POD_CONFIG_DEFAULT = c.HOME / '.config/pod/config.yaml'

#: A metered provider Pod holds for another reason is released only above this headroom.
AUTO_UNPAUSE_HYSTERESIS = 5.0
# Match the quota parser's upper bound for a five-hour reset.
AGY_SESSION_MAX_RESET_AHEAD_S = 2 * 86400
CHECKPOINT_GRACE_MIN_S = 60
CHECKPOINT_GRACE_MAX_S = 90
DEFAULT_CHECKPOINT_GRACE_S = 75

#: Per-objective safety cap for automatic cross-provider handoffs.
MAX_AUTO_HANDOFFS_PER_OBJECTIVE = 2


def _valid_window(window, now, *, allow_unknown_reset: bool = False, exact_remaining: bool = False):
    if not isinstance(window, dict):
        return None
    if window.get('expired') is True:
        return None
    used = window.get('used_percent') if 'used_percent' in window else window.get('used_percentage')
    if 'resets_at' not in window:
        return None
    reset = window['resets_at']
    if type(used) not in (int, float) or not math.isfinite(used) or not 0 <= used <= 100:
        return None
    if reset is None:
        if not allow_unknown_reset:
            return None
        resets_at = None
    else:
        if type(reset) not in (int, float) or not math.isfinite(reset) or reset <= now:
            return None
        resets_at = float(reset)
    remaining = 100.0 - float(used)
    if exact_remaining:
        reported = window.get('remaining_percent')
        if (type(reported) in (int, float) and 0 < reported <= 100
                and math.isclose(float(used), 100.0 - reported, rel_tol=0, abs_tol=1e-12)):
            remaining = float(reported)
    else:
        remaining = round(remaining, 2)
    return {'used_percent': float(used), 'remaining_percent': remaining, 'resets_at': resets_at}


def _claude_week(window, now):
    """The Claude weekly window; one whose reset time has passed has just reset, so the new week is full."""
    if isinstance(window, dict) and type(window.get('resets_at')) in (int, float) and window['resets_at'] <= now:
        spent = _valid_window({**window, 'expired': False, 'resets_at': None}, now, allow_unknown_reset=True)
        return spent and {'used_percent': 0.0, 'remaining_percent': 100.0, 'resets_at': None}
    return _valid_window(window, now)


def assess_claude(reading, *, now=None) -> dict:
    """Assess the Claude weekly quota: available until the provider reads it empty."""
    now = time.time() if now is None else float(now)
    empty = {'provider': 'claude', 'stage': 'unknown', 'remaining_percent': None,
             'weekly_remaining_percent': None, 'session_remaining_percent': None, 'session_resets_at': None,
             'resets_at': None, 'window': None}
    if not isinstance(reading, dict):
        return empty
    inner = reading.get('reading') if isinstance(reading.get('reading'), dict) else reading
    windows = inner.get('windows') if isinstance(inner.get('windows'), dict) else {}
    observed_at = inner.get('observed_at') if inner.get('observed_at') is not None else inner.get('received_at')
    if type(observed_at) not in (int, float) or not 0 <= now - observed_at <= 600:
        return empty
    session = _valid_window(windows.get('five_hour'), now)
    if session is not None:
        empty.update(session_remaining_percent=session['remaining_percent'], session_resets_at=session['resets_at'])
    weekly = _claude_week(windows.get('seven_day'), now)
    if weekly is None:
        return empty
    rem = weekly['remaining_percent']
    stage = 'hard_handoff' if rem <= 0 else 'healthy'
    return dict(empty, stage=stage, remaining_percent=rem, weekly_remaining_percent=rem,
                resets_at=weekly['resets_at'], window='seven_day',
                observed_at=observed_at)


def assess_codex(codex_usage, *, now=None) -> dict:
    """Report Codex weekly headroom, including zero when dispatch can continue on credits."""
    now = time.time() if now is None else float(now)
    empty = {'provider': 'codex', 'stage': 'unknown',
             'weekly_remaining_percent': None,
             'remaining_percent': None, 'resets_at': None, 'window': None}
    if not isinstance(codex_usage, dict):
        return empty
    projects = codex_usage.get('projects')
    if not isinstance(projects, list) or not projects:
        return empty
    latest = projects[0] if isinstance(projects[0], dict) else None
    if not latest:
        return empty
    windows = latest.get('windows') if isinstance(latest.get('windows'), dict) else {}
    weekly = _valid_window(windows.get('seven_day'), now)
    if weekly is None:
        return empty
    rem = weekly['remaining_percent']
    return {
        'provider': 'codex',
        'stage': 'healthy',
        'weekly_remaining_percent': rem,
        'remaining_percent': rem,
        'resets_at': weekly['resets_at'],
        'window': 'seven_day',
    }


def _assess_agy_pool(pool: str, entry, *, provider_doc=None, now: float) -> dict:
    source = None
    if isinstance(entry, dict) and entry.get('source') in _AGY_SOURCES:
        source = entry['source']
    elif isinstance(provider_doc, dict) and provider_doc.get('source') in _AGY_SOURCES:
        source = provider_doc['source']
    empty = {
        'provider': 'antigravity',
        'pool': pool,
        'stage': 'unknown',
        'remaining_percent': None,
        'weekly_remaining_percent': None,
        'resets_at': None,
        'window': None,
        'source': source,
        'session_stage': 'unknown',
        'session_remaining_percent': None,
        'session_resets_at': None,
    }
    if not isinstance(entry, dict):
        return empty
    weekly_available = entry.get('available') is True and entry.get('state') == 'ok'
    weekly_unavailable = (entry.get('state'), entry.get('code')) in (
        ('missing', 'window_missing'), ('expired', 'window_expired'),
    )
    if entry.get('stale') is True or not (weekly_available or weekly_unavailable):
        return empty
    updated_at = entry.get('updated_at')
    if type(updated_at) not in (int, float) or not math.isfinite(updated_at) or not -60 <= now - updated_at <= 600:
        return empty
    if weekly_available:
        raw_weekly = entry.get('weekly')
        window_not_started = (
            entry.get('code') == 'window_not_started'
            or (isinstance(raw_weekly, dict) and raw_weekly.get('window_not_started') is True)
        )
        weekly = _valid_window(
            raw_weekly, now,
            allow_unknown_reset=(source == 'agy-usage' or window_not_started),
            exact_remaining=True,
        )
        if weekly is not None:
            rem = weekly['remaining_percent']
            stage = 'hard_handoff' if rem == 0 else 'healthy'
            empty.update(stage=stage, remaining_percent=rem, weekly_remaining_percent=rem,
                         resets_at=weekly['resets_at'], window='weekly', observed_at=updated_at)
            if window_not_started:
                empty['window_not_started'] = True
    session = _valid_window(entry.get('session'), now, allow_unknown_reset=(source == 'agy-usage'),
                            exact_remaining=True)
    if session is not None and (
        session['resets_at'] is None or session['resets_at'] - updated_at <= AGY_SESSION_MAX_RESET_AHEAD_S
    ):
        remaining = session['remaining_percent']
        empty.update(session_stage='empty' if remaining == 0 else 'healthy',
                     session_remaining_percent=remaining, session_resets_at=session['resets_at'])
    return empty


def assess_agy(quota_snapshot, *, now=None) -> dict:
    """Assess both Antigravity pools independently using weekly and 5-hour quota windows (#752, #815)."""
    now = time.time() if now is None else float(now)
    snap = quota_snapshot if isinstance(quota_snapshot, dict) else {}
    providers = snap.get('providers') if isinstance(snap.get('providers'), dict) else {}
    provider_doc = providers.get('antigravity') if isinstance(providers.get('antigravity'), dict) else None
    pools = snap.get('pools') if snap.get('ok') is True and isinstance(snap.get('pools'), dict) else {}
    return {
        pool: _assess_agy_pool(pool, pools.get(pool), provider_doc=provider_doc, now=now)
        for pool in AGY_POOLS
    }


def _known_agy_refusals(saved, now: float) -> list[dict]:
    """The saved refusals that still count; anything malformed is dropped."""
    rows = saved.get('rows') if isinstance(saved, dict) else None
    return [row for row in (rows if isinstance(rows, list) else ())
            if isinstance(row, dict) and row.get('pool') in AGY_POOLS
            and all(type(row.get(key)) in (int, float) for key in ('at', 'resets_at')) and row['resets_at'] > now]


def _agy_log_refusals(raw: bytes, now: float) -> tuple[list[dict], bool]:
    """The refusals in this piece of Antigravity's error log, and whether one had a form not known here."""
    rows = []
    for match in _AGY_LOG_REFUSAL.finditer(raw):
        month, day, hour, minute, second = (int(value) for value in match.groups()[:5])
        year = time.localtime(now).tm_year
        try:
            at = dt.datetime(year, month, day, hour, minute, second).timestamp()
            if at > now + 86400:  # The log has no year: a line of December read in January.
                at = dt.datetime(year - 1, month, day, hour, minute, second).timestamp()
        except ValueError:
            continue
        hours, minutes, seconds = (int(value or 0) for value in match.groups()[6:9])
        rows.append({'pool': _AGY_REFUSED_POOLS[match.group(6)], 'at': at,
                     'resets_at': at + hours * 3600 + minutes * 60 + seconds})
    return rows, len(_AGY_LOG_WORDING.findall(raw)) > sum(1 for _ in _AGY_LOG_REFUSAL.finditer(raw))


def read_agy_refusals(records, log_dir, *, now: float) -> dict:
    """Note the refusals Antigravity logged since the last look (#1339); return only whether that worked.

    `unknown_wording` stays for a week: Antigravity logged a refusal in a form that is not known here.

    Only logs changed since then are opened, and only their new whole lines are read. The saved state keeps
    pool, time and reset of a refusal, never its text."""
    saved = _read_records_snapshot(records).get('agy_refusals')
    saved = saved if isinstance(saved, dict) else {}
    offsets = saved.get('files') if isinstance(saved.get('files'), dict) else {}
    rows = _known_agy_refusals(saved, now)
    files, unreadable = {}, False
    unknown_at = saved.get('unknown_at') if type(saved.get('unknown_at')) in (int, float) else None
    try:
        with os.scandir(log_dir) as entries:
            names = [entry.name for entry in entries if _AGY_LOG_NAME.fullmatch(entry.name)]
        for name in names:
            start = offsets[name] if type(offsets.get(name)) is int and offsets[name] >= 0 else 0
            try:
                if os.lstat(pathlib.Path(log_dir) / name).st_mtime < now - AGY_LOG_FIRST_LOOK_S:
                    continue
                fd = os.open(pathlib.Path(log_dir) / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            except OSError as error:
                unreadable = unreadable or error.errno not in (errno.ENOENT, errno.ELOOP)
                continue  # A log removed just now, or a link.
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or (name in offsets and info.st_size == start):
                    files[name] = start
                    continue
                if info.st_size < start:
                    start = 0
                start = max(start, info.st_size - AGY_LOG_READ_LIMIT)
                raw = os.pread(fd, AGY_LOG_READ_LIMIT, start)
            finally:
                os.close(fd)
            raw = raw[:raw.rfind(b'\n') + 1]
            files[name] = start + len(raw)
            found, unknown = _agy_log_refusals(raw, now)
            unknown_at = now if unknown else unknown_at
            for row in found:
                if row['resets_at'] > now and not any(
                        row['pool'] == old['pool'] and abs(row['resets_at'] - old['resets_at']) <= RESET_JITTER_TOLERANCE_S
                        for old in rows):
                    rows.append(row)
    except FileNotFoundError:
        return {'status': 'missing'}
    except OSError:
        return {'status': 'unreadable'}
    rows = rows[-MAX_AGY_REFUSALS:]
    unknown_at = unknown_at if unknown_at and now - unknown_at < 7 * 86400 else None
    after = {'files': files, 'rows': rows, 'unknown_at': unknown_at}
    if after != saved:
        _update_paused_providers(records, lambda data: data.__setitem__('agy_refusals', after))
    return {'status': 'unreadable' if unreadable else 'unknown_wording' if unknown_at else 'ok'}


def apply_agy_refusals(assessments: dict, records, *, now: float) -> None:
    """Count a pool as empty while its provider refused it until the same weekly reset that its reading names (#1339)."""
    for row in _known_agy_refusals(_read_records_snapshot(records).get('agy_refusals'), now):
        info = assessments.get(row['pool'])
        if (isinstance(info, dict) and info.get('stage') == 'healthy'
                and type(info.get('resets_at')) in (int, float)
                and abs(info['resets_at'] - row['resets_at']) <= RESET_JITTER_TOLERANCE_S):
            info.update(stage='hard_handoff', remaining_percent=0.0, weekly_remaining_percent=0.0, refused_at=row['at'])


def can_auto_handoff(objective_handoffs: int) -> bool:
    """Cap automatic cross-provider handoffs at MAX_AUTO_HANDOFFS_PER_OBJECTIVE (2)."""
    return type(objective_handoffs) is int and 0 <= objective_handoffs < MAX_AUTO_HANDOFFS_PER_OBJECTIVE


def _read_records_snapshot(records) -> dict:
    if records is None:
        return {}
    if isinstance(records, dict):
        return dict(records)
    return dict(records.snapshot() or {})


def _read_paused_providers(records) -> dict:
    return dict(_read_records_snapshot(records).get('paused_providers') or {})


def _update_paused_providers(records, fn) -> None:
    if records is None:
        return
    if isinstance(records, dict):
        fn(records)
    else:
        records._change(fn)


def _clean_text(value, limit: int = 400) -> str:
    from om_redact import sanitize
    raw = value.decode(errors='replace') if isinstance(value, (bytes, bytearray)) else str('' if value is None else value)
    cleaned = ''.join(ch if ch.isprintable() else ' ' for ch in raw)
    return sanitize(cleaned)[0].strip()[:limit]


def read_paused_agents(config_path: pathlib.Path | str | None = None) -> list[str]:
    """Read top-level `paused_agents` (flow list or YAML block form) from Pod's config.yaml without modifying it (FF-1)."""
    target = POD_CONFIG_DEFAULT if config_path is None else pathlib.Path(config_path)
    try:
        if target.is_symlink() or not target.is_file():
            return []
        raw = target.read_bytes()
        if len(raw) > 256 * 1024:
            return []
        text = raw.decode('utf-8')
    except (OSError, UnicodeDecodeError):
        return []
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if not line.startswith('paused_agents:'):
            continue
        value = line.split(':', 1)[1].split('#', 1)[0].strip()
        if value:
            if AGENT_LIST.fullmatch(value):
                return [agent for agent in AGENT_TOKEN.findall(value) if agent in PROVIDERS]
            return []
        found: list[str] = []
        block_indent = None
        for sub in lines[idx + 1:]:
            if not sub.strip() or sub.lstrip().startswith('#'):
                continue
            indent = len(sub) - len(sub.lstrip(' \t'))
            if indent == 0:
                break
            if block_indent is None:
                block_indent = indent
            elif indent > block_indent:
                continue
            elif indent < block_indent:
                break
            item = sub.strip()
            if item.startswith('- '):
                token = item[2:].split('#', 1)[0].strip().strip('"\'')
            elif ':' in item:
                token = item.split(':', 1)[0].strip().strip('"\'')
            else:
                return []
            if AGENT_TOKEN.fullmatch(token) and token in PROVIDERS and token not in found:
                found.append(token)
        return found
    return []


def _default_pod_runner(argv):
    proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=15)
    return proc.returncode, proc.stdout, proc.stderr


def set_agent_paused(agent: str, paused: bool, *, runner=None, pod_bin: str = 'pod') -> dict:
    """Toggle host-wide `paused_agents` for a provider or AGY pool through Pod's CLI (`pod models --pause/--unpause`)."""
    if agent not in HOLD_TARGETS:
        raise ValueError(f'Unsupported target for paused_agents: {agent!r}')
    flag = '--pause' if paused else '--unpause'
    argv = [pod_bin, 'models', flag, agent]
    rc, out, err = (runner or _default_pod_runner)(argv)
    return {'ok': rc == 0, 'agent': agent, 'paused': paused, 'argv': argv, 'rc': rc,
            'stdout': (out.decode(errors='replace') if isinstance(out, bytes) else str(out))[:400],
            'stderr': (err.decode(errors='replace') if isinstance(err, bytes) else str(err))[:400]}


def set_agent_drained(agent: str, *, runner=None, pod_bin: str = 'pod') -> dict:
    """Enter Stage 1 soft drain (no new dispatches) for a provider or AGY pool via `pod models --drain <agent>`."""
    if agent not in HOLD_TARGETS:
        raise ValueError(f'Unsupported target for drain: {agent!r}')
    argv = [pod_bin, 'models', '--drain', agent]
    rc, out, err = (runner or _default_pod_runner)(argv)
    return {'ok': rc == 0, 'agent': agent, 'drained': True, 'argv': argv, 'rc': rc,
            'stdout': (out.decode(errors='replace') if isinstance(out, bytes) else str(out))[:400],
            'stderr': (err.decode(errors='replace') if isinstance(err, bytes) else str(err))[:400]}


def _parse_iso_utc(stamp: str) -> tuple[str, float]:
    if not isinstance(stamp, str) or not stamp.strip():
        raise ValueError('until must be ISO-8601 UTC')
    parsed = dt.datetime.fromisoformat(stamp.strip().replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('until missing timezone')
    try:
        utc = parsed.astimezone(dt.timezone.utc)
    except OverflowError as exc:
        raise ValueError('until out of range') from exc
    return utc.isoformat(timespec='seconds').replace('+00:00', 'Z'), utc.timestamp()


def _parse_hold_map(payload: dict, agents_key: str, meta_key: str, *, now: float) -> tuple[list[str], dict[str, dict]]:
    if agents_key not in payload:
        raise ValueError(f'missing {agents_key}')
    agents = payload[agents_key]
    if (not isinstance(agents, list) or len(agents) > 64
            or any(not isinstance(item, str) or not AGENT_TOKEN.fullmatch(item) for item in agents)
            or len(set(agents)) != len(agents)):
        raise ValueError(f'invalid {agents_key}')
    if meta_key in payload:
        raw_meta = payload[meta_key]
        if not isinstance(raw_meta, dict) or not set(raw_meta) <= set(agents):
            raise ValueError(f'invalid {meta_key}')
    else:
        raw_meta = {}
    active_agents: list[str] = []
    active_meta: dict[str, dict] = {}
    for agent in agents:
        if agent not in raw_meta:
            hold = {'agent': agent, 'owner': None, 'reason': None, 'until': None, 'ttl': None}
            until_ts = None
        else:
            entry = raw_meta[agent]
            if (not isinstance(entry, dict)
                    or not (_HOLD_META_REQUIRED <= set(entry) <= _HOLD_META_ALLOWED)
                    or entry.get('agent') != agent):
                raise ValueError(f'invalid {meta_key} entry')
            owner = entry.get('owner')
            if owner is not None and (not isinstance(owner, str) or not _POD_HOLD_OWNER.fullmatch(owner)):
                raise ValueError('invalid hold owner')
            reason = entry.get('reason')
            if reason is not None and (not isinstance(reason, str) or len(reason) > 400 or not reason.isprintable()):
                raise ValueError('invalid hold reason')
            ttl = entry.get('ttl')
            if ttl is not None and (type(ttl) is not int or ttl <= 0):
                raise ValueError('invalid hold ttl')
            raw_until = entry.get('until')
            if raw_until is None:
                until_norm, until_ts = None, None
            else:
                until_norm, until_ts = _parse_iso_utc(raw_until)
            hold = {'agent': agent, 'owner': owner, 'reason': reason, 'until': until_norm, 'ttl': ttl}
        if until_ts is not None and now >= until_ts:
            continue
        active_agents.append(agent)
        active_meta[agent] = hold
    return active_agents, active_meta


def parse_pod_config_holds(payload, *, expected_path: pathlib.Path | str | None = None,
                           now: float | None = None) -> dict:
    """Validate native `pod config --json` output for active holds and fail closed on any mismatch or error."""
    target = str(POD_CONFIG_DEFAULT if expected_path is None else pathlib.Path(expected_path))
    ts = time.time() if now is None else float(now)

    def fail(code: str) -> dict:
        return {
            'ok': False,
            'code': code,
            'path': target,
            'paused_agents': [],
            'soft_drained_agents': [],
            'paused_meta': {},
            'soft_drained_meta': {},
        }

    if not isinstance(payload, dict):
        return fail('unreadable')
    if payload.get('path') != target:
        return fail('path_mismatch')
    status = payload.get('status')
    if status == 'absent':
        return fail('absent')
    if status == 'invalid':
        return fail('invalid')
    if status != 'ok':
        return fail('malformed')
    try:
        paused_agents, paused_meta = _parse_hold_map(payload, 'paused_agents', 'paused_meta', now=ts)
        drained_agents, drained_meta = _parse_hold_map(payload, 'soft_drained_agents', 'soft_drained_meta', now=ts)
    except ValueError:
        return fail('malformed')
    return {
        'ok': True,
        'code': None,
        'path': target,
        'paused_agents': paused_agents,
        'soft_drained_agents': drained_agents,
        'paused_meta': paused_meta,
        'soft_drained_meta': drained_meta,
    }


def _default_agy_config_reader():
    """Read native `pod config --json` as j3w1 via the existing bounded owner runtime."""
    from om_admin_fam_pod import Native, RELAY_PROJECT
    return Native(RELAY_PROJECT).eligible_routes(timeout=15.0, bounded_read=True)


def _default_agy_hold_runner(action: str, pool: str, *, owner: str, reason: str | None = None,
                             ttl: int | None = None) -> dict:
    """Run one narrowed AGY pool hold command as j3w1 via the owner-confined Native runtime."""
    from om_admin_fam_pod import Native, RELAY_PROJECT
    return Native(RELAY_PROJECT).pod_pool_hold(action, pool, owner=owner, reason=reason, ttl=ttl)


def _format_iso_utc(ts: float) -> str:
    return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _reset_overlay_source_id(pool: str, old_resets_at: float, new_resets_at: float) -> str:
    return f'ce-quota-reset:{pool}:{int(old_resets_at)}:{int(new_resets_at)}'


def _is_auto_agy_episode(tracked, pool: str) -> bool:
    return (
        isinstance(tracked, dict)
        and tracked.get('trigger') == 'auto'
        and tracked.get('owner') == AGY_HOLD_OWNER
        and tracked.get('pool') == pool
        and tracked.get('stage') in ('drained', 'paused')
    )


def _tracked_agy_window(tracked) -> str:
    if isinstance(tracked, dict) and (
        tracked.get('window') == 'session' or tracked.get('reason') == AGY_SESSION_PAUSE_REASON
    ):
        return 'session'
    return 'weekly'


def _tracked_hold_until_ts(tracked) -> float | None:
    if not isinstance(tracked, dict):
        return None
    saved_hold = tracked.get('hold')
    if isinstance(saved_hold, dict) and isinstance(saved_hold.get('until'), str):
        try:
            _, until_ts = _parse_iso_utc(saved_hold['until'])
            return until_ts
        except ValueError:
            return None
    if tracked.get('has_expiry') is True:
        s_reset = tracked.get('session_resets_at')
        if type(s_reset) in (int, float) and math.isfinite(s_reset):
            return float(s_reset)
    return None


def _matches_expected_agy_hold(hold, pool: str, expected_reason: str | None, *,
                               expect_expiry: bool = False, expected_ttl: int | None = None,
                               expected_until: float | None = None) -> bool:
    if not (
        isinstance(hold, dict)
        and hold.get('agent') == pool
        and hold.get('owner') == AGY_HOLD_OWNER
        and hold.get('reason') == expected_reason
    ):
        return False
    if not expect_expiry:
        return hold.get('until') is None and hold.get('ttl') is None
    raw_until = hold.get('until')
    if not isinstance(raw_until, str):
        return False
    try:
        _, until_ts = _parse_iso_utc(raw_until)
    except ValueError:
        return False
    if expected_ttl is not None and hold.get('ttl') is not None and hold.get('ttl') != expected_ttl:
        return False
    if expected_until is not None and abs(until_ts - expected_until) > RESET_JITTER_TOLERANCE_S:
        return False
    return True


def _matches_tracked_agy_hold(tracked: dict, pool: str, paused_hold: dict | None, drained_hold: dict | None) -> bool:
    if paused_hold is not None and drained_hold is not None:
        return False
    stage = tracked.get('stage')
    actual = paused_hold if stage == 'paused' else drained_hold if stage == 'drained' else None
    other = drained_hold if stage == 'paused' else paused_hold if stage == 'drained' else None
    if actual is None or other is not None:
        return False
    saved_hold = tracked.get('hold')
    if isinstance(saved_hold, dict):
        return (actual == saved_hold and actual.get('owner') == AGY_HOLD_OWNER
                and actual.get('reason') == tracked.get('reason'))
    return _matches_expected_agy_hold(
        actual,
        pool,
        tracked.get('reason'),
        expect_expiry=bool(tracked.get('has_expiry')),
        expected_ttl=tracked.get('ttl'),
        expected_until=tracked.get('session_resets_at') if _tracked_agy_window(tracked) == 'session' else None,
    )


def _hold_diagnostic(pool: str, holds: dict) -> dict:
    return {
        'ok': bool(holds.get('ok')),
        'code': holds.get('code'),
        'path': holds.get('path'),
        'paused_agents': list(holds.get('paused_agents') or ()),
        'soft_drained_agents': list(holds.get('soft_drained_agents') or ()),
        'paused_hold': (holds.get('paused_meta') or {}).get(pool),
        'soft_drained_hold': (holds.get('soft_drained_meta') or {}).get(pool),
    }


def _confirmed_window_reset(old_resets_at, new_resets_at, now: float) -> bool:
    """Confirm a weekly reset only after the exact old boundary passed and new_resets_at advances beyond jitter tolerance."""
    return (
        type(old_resets_at) in (int, float)
        and math.isfinite(old_resets_at)
        and type(new_resets_at) in (int, float)
        and math.isfinite(new_resets_at)
        and now >= old_resets_at
        and new_resets_at > old_resets_at + RESET_JITTER_TOLERANCE_S
    )


def _bound_overlay_reset_ends(entries: list) -> list:
    if len(entries) <= MAX_AGY_RESET_RECORDS:
        return entries
    pending = [item for item in entries if isinstance(item, dict) and item.get('delivered') is not True]
    delivered = [item for item in entries if isinstance(item, dict) and item.get('delivered') is True]
    keep_delivered = max(0, MAX_AGY_RESET_RECORDS - len(pending))
    kept_delivered = delivered[-keep_delivered:] if keep_delivered else []
    keep_ids = {id(item) for item in pending} | {id(item) for item in kept_delivered}
    return [item for item in entries if id(item) in keep_ids]


def _enqueue_reset_overlay_end_in_data(data: dict, pool: str, *, old_resets_at: float,
                                       new_resets_at: float, observed_at: float) -> dict:
    source_id = _reset_overlay_source_id(pool, old_resets_at, new_resets_at)
    entries = data.get('overlay_reset_ends')
    if not isinstance(entries, list):
        entries = []
        data['overlay_reset_ends'] = entries
    for existing in entries:
        if isinstance(existing, dict) and existing.get('source_id') == source_id:
            return existing
    entry = {
        'source_id': source_id,
        'pool': pool,
        'when': f'reset:{pool}',
        'at': _format_iso_utc(observed_at),
        'old_resets_at': float(old_resets_at),
        'new_resets_at': float(new_resets_at),
        'observed_at': float(observed_at),
        'delivered': False,
        'delivered_at': None,
        'attempts': 0,
        'last_error': None,
    }
    entries.append(entry)
    data['overlay_reset_ends'] = _bound_overlay_reset_ends(entries)
    return entry


def _record_pool_window_and_reset(records, pool: str, resets_at: float, source: str, now: float,
                                  tracked_reset: float | None = None, *,
                                  observed_at: float | None = None,
                                  windows_key: str = 'pool_windows',
                                  resets_key: str = 'pool_resets') -> dict | None:
    """Track a pool's weekly window, record confirmed observed resets, and queue Pod overlay expiry (#751)."""
    if observed_at is not None and (
        type(observed_at) not in (int, float) or not math.isfinite(observed_at)
        or observed_at < now - 600 or int(observed_at) > int(now)
        or not 0 < resets_at - observed_at <= MAX_RESET_HORIZON_S
    ):
        return None
    reading_at = now if observed_at is None else observed_at
    raw_windows = _read_records_snapshot(records).get(windows_key)
    windows = dict(raw_windows) if isinstance(raw_windows, dict) else {}
    prev = windows.get(pool) if isinstance(windows.get(pool), dict) else None
    prev_reset = prev.get('resets_at') if prev and type(prev.get('resets_at')) in (int, float) else None
    baseline = prev_reset if prev_reset is not None else (
        tracked_reset if type(tracked_reset) in (int, float) else None
    )
    if _confirmed_window_reset(baseline, resets_at, reading_at):
        reset_rec = {
            'pool': pool,
            'old_resets_at': float(baseline),
            'new_resets_at': float(resets_at),
            'observed_at': float(reading_at),
            'source': source,
        }

        def apply_reset(data, p=pool, rec=reset_rec):
            resets = data.setdefault(resets_key, [])
            if not isinstance(resets, list):
                resets = []
                data[resets_key] = resets
            dup = any(
                isinstance(item, dict)
                and item.get('pool') == rec['pool']
                and item.get('old_resets_at') == rec['old_resets_at']
                and item.get('new_resets_at') == rec['new_resets_at']
                for item in resets
            )
            if not dup:
                resets.append(rec)
                if len(resets) > MAX_AGY_RESET_RECORDS:
                    del resets[:-MAX_AGY_RESET_RECORDS]
            data.setdefault(windows_key, {})[p] = {
                'resets_at': rec['new_resets_at'],
                'source': rec['source'],
                'observed_at': rec['observed_at'],
            }
            if observed_at is not None and p in WEEKLY_RESET_POOLS:
                _enqueue_reset_overlay_end_in_data(
                    data, p,
                    old_resets_at=rec['old_resets_at'],
                    new_resets_at=rec['new_resets_at'],
                    observed_at=rec['observed_at'],
                )

        _update_paused_providers(records, apply_reset)
        return reset_rec

    if baseline is not None and reading_at < baseline and resets_at > baseline + RESET_JITTER_TOLERANCE_S:
        return None
    if prev_reset is None:
        recorded_reset = (
            float(baseline)
            if baseline is not None and abs(resets_at - baseline) <= RESET_JITTER_TOLERANCE_S
            else float(resets_at)
        )
        _update_paused_providers(
            records,
            lambda data, p=pool, r=recorded_reset, s=source, at=float(reading_at), wk=windows_key: data.setdefault(
                wk, {}).__setitem__(p, {'resets_at': r, 'source': s, 'observed_at': at}),
        )
    elif abs(resets_at - prev_reset) <= RESET_JITTER_TOLERANCE_S:
        _update_paused_providers(
            records,
            lambda data, p=pool, r=float(prev_reset), s=source, at=float(reading_at), wk=windows_key: data.setdefault(
                wk, {}).__setitem__(p, {'resets_at': r, 'source': s, 'observed_at': at}),
        )
    return None


def _record_agy_window_and_reset(records, pool: str, resets_at: float, source: str, now: float,
                                 tracked_reset: float | None, *, observed_at=None) -> dict | None:
    """Track each AGY pool's weekly window, record confirmed resets, and queue Pod overlay expiry (#751)."""
    return _record_pool_window_and_reset(
        records, pool, resets_at, source, now, tracked_reset,
        observed_at=observed_at, windows_key='agy_windows', resets_key='agy_resets',
    )


def _deliver_pending_reset_overlays(records, *, overlay_runner, now: float) -> list[dict]:
    """Deliver queued confirmed weekly resets to Pod once per source_id; retry on failure without advancing delivered."""
    if not callable(overlay_runner) or records is None:
        return []
    raw_entries = _read_records_snapshot(records).get('overlay_reset_ends')
    if not isinstance(raw_entries, list):
        return []
    pending = [
        dict(item) for item in raw_entries
        if isinstance(item, dict) and item.get('delivered') is not True
    ]
    results: list[dict] = []
    for entry in pending:
        pool = entry.get('pool')
        observed_at = entry.get('observed_at')
        at_iso = entry.get('at')
        source_id = entry.get('source_id')
        if (pool not in WEEKLY_RESET_POOLS
                or type(observed_at) not in (int, float) or not math.isfinite(observed_at)
                or not isinstance(source_id, str)):
            continue
        if not isinstance(at_iso, str):
            at_iso = _format_iso_utc(float(observed_at))
        try:
            res = overlay_runner(pool, observed_at=float(observed_at), source=source_id)
            ok = bool(isinstance(res, dict) and res.get('ok') is True)
            rc = res.get('rc') if isinstance(res, dict) else None
            err_text = '' if ok else _clean_text(
                (res.get('stderr') if isinstance(res, dict) else '')
                or (res.get('error') if isinstance(res, dict) else '')
                or (res.get('code') if isinstance(res, dict) else '')
                or (f'rc={rc}' if rc is not None else 'overlay_end_failed'),
                200,
            )
        except Exception as exc:
            ok = False
            rc = None
            err_text = type(exc).__name__

        attempt_num = [int(entry.get('attempts') or 0) + 1]

        def _mark(data, sid=source_id, succeeded=ok, err=err_text, ts=float(now)):
            items = data.get('overlay_reset_ends')
            if not isinstance(items, list):
                return
            for item in items:
                if isinstance(item, dict) and item.get('source_id') == sid:
                    item['attempts'] = int(item.get('attempts') or 0) + 1
                    attempt_num[0] = item['attempts']
                    if succeeded:
                        item['delivered'] = True
                        item['delivered_at'] = ts
                        item['last_error'] = None
                    else:
                        item['delivered'] = False
                        item['last_error'] = err
                    break
            data['overlay_reset_ends'] = _bound_overlay_reset_ends(items)

        _update_paused_providers(records, _mark)
        row = {
            'pool': pool,
            'when': f'reset:{pool}',
            'observed_at': float(observed_at),
            'at': at_iso,
            'source': source_id,
            'ok': ok,
            'rc': rc,
            'attempts': attempt_num[0],
        }
        if not ok:
            row['error'] = err_text
        results.append(row)
    return results


def _extra_weekly_pools_from_snapshot(quota_snapshot, *, now: float) -> dict[str, tuple[float, str, float]]:
    """Extract fresh weekly resets_at for claude-max and codex from a quota_snapshot dict."""
    if not isinstance(quota_snapshot, dict) or quota_snapshot.get('ok') is not True:
        return {}
    pools = quota_snapshot.get('pools')
    if not isinstance(pools, dict):
        return {}
    found: dict[str, tuple[float, str, float]] = {}
    for pool_key in ('claude-max', 'codex'):
        entry = pools.get(pool_key)
        if not isinstance(entry, dict) or entry.get('stale') is True or entry.get('available') is not True:
            continue
        updated_at = entry.get('updated_at')
        if type(updated_at) not in (int, float) or not math.isfinite(updated_at) or not -60 <= now - updated_at <= 600:
            continue
        weekly = _valid_window(entry.get('weekly'), now)
        if weekly is not None and type(weekly.get('resets_at')) in (int, float) and weekly['resets_at'] > now:
            src = entry.get('source') if isinstance(entry.get('source'), str) and entry.get('source') else 'orca'
            found[pool_key] = (float(weekly['resets_at']), src, float(updated_at))
    return found


def _reconcile_agy_pools(admin, records, assessments: dict, *, now: float, hold_runner, read_holds,
                         initial_holds=None) -> dict:
    actions = []
    skipped = []
    observed_resets = []
    diagnostics = {}
    holds = initial_holds

    for pool in AGY_POOLS:
        state = _read_paused_providers(records)
        tracked = dict(state[pool]) if isinstance(state.get(pool), dict) else None
        is_auto = _is_auto_agy_episode(tracked, pool)
        tracked_kind = _tracked_agy_window(tracked) if is_auto else None
        tracked_reset = (
            float(tracked['resets_at'])
            if tracked_kind == 'weekly' and type(tracked.get('resets_at')) in (int, float)
            and math.isfinite(tracked['resets_at']) else None
        )

        info = assessments.get(pool) if isinstance(assessments, dict) else None
        stage = (info or {}).get('stage', 'unknown')
        rem = (info or {}).get('remaining_percent')
        resets_at = (info or {}).get('resets_at')
        source = (info or {}).get('source')
        known_reset = (
            type(resets_at) in (int, float)
            and math.isfinite(resets_at)
            and resets_at > now
        )
        reset_val = float(resets_at) if known_reset else None
        fresh = (
            isinstance(info, dict)
            and info.get('pool') in (None, pool)
            and stage in ('healthy', 'soft_drain', 'hard_handoff')
            and type(rem) in (int, float) and math.isfinite(rem) and 0.0 <= rem <= 100.0
            and source in _AGY_SOURCES
            and (known_reset or (resets_at is None and (source == 'agy-usage' or info.get('window_not_started') is True)))
        )
        stage = ('hard_handoff' if rem == 0 else 'healthy') if fresh else 'unknown'
        s_stage = (info or {}).get('session_stage', 'unknown')
        s_rem = (info or {}).get('session_remaining_percent')
        s_resets_at = (info or {}).get('session_resets_at')
        s_known_reset = (
            type(s_resets_at) in (int, float)
            and math.isfinite(s_resets_at)
            and 0 < s_resets_at - now <= AGY_SESSION_MAX_RESET_AHEAD_S + 60
        )
        s_reset_val = float(s_resets_at) if s_known_reset else None
        session_fresh = (
            isinstance(info, dict)
            and info.get('pool') in (None, pool)
            and source in _AGY_SOURCES
            and s_stage in ('healthy', 'empty')
            and type(s_rem) in (int, float) and math.isfinite(s_rem) and 0.0 <= s_rem <= 100.0
            and (s_known_reset or (s_resets_at is None and source == 'agy-usage'))
        )
        s_stage = ('empty' if s_rem == 0 else 'healthy') if session_fresh else 'unknown'

        if fresh and reset_val is not None:
            reset_rec = _record_agy_window_and_reset(
                records, pool, reset_val, source, now, tracked_reset, observed_at=info.get('observed_at'),
            )
            if reset_rec is not None:
                observed_resets.append(reset_rec)

        if not (fresh or session_fresh or is_auto):
            diagnostics[pool] = {'status': 'ok', 'code': 'reading_unavailable'}
            continue

        if holds is None:
            holds = read_holds()
        if not holds.get('ok'):
            code = 'pod_config_' + str(holds.get('code') or 'unreadable')
            diagnostics[pool] = {'status': 'uncertain', 'code': code, 'readback': _hold_diagnostic(pool, holds)}
            skipped.append({'pool': pool, 'code': code, 'status': 'uncertain'})
            continue

        paused_hold = (holds.get('paused_meta') or {}).get(pool)
        drained_hold = (holds.get('soft_drained_meta') or {}).get(pool)

        # Combination A: inconsistent dual hold in both maps -> leave intact.
        if paused_hold is not None and drained_hold is not None:
            diagnostics[pool] = {'status': 'uncertain', 'code': 'conflicting_holds',
                                 'readback': _hold_diagnostic(pool, holds)}
            skipped.append({'pool': pool, 'code': 'conflicting_holds', 'status': 'uncertain'})
            continue

        has_hold = paused_hold is not None or drained_hold is not None
        actual_hold = paused_hold if paused_hold is not None else drained_hold
        actual_map = 'paused_agents' if paused_hold is not None else ('soft_drained_agents' if drained_hold is not None else None)

        # Combination B: pool carries a hold OS's automation did not record -> skip & report, never clear/overwrite.
        if has_hold and not is_auto:
            if isinstance(tracked, dict) and tracked.get('trigger') == 'manual':
                code = 'manual_hold'
            elif actual_hold.get('owner') is None:
                code = 'manual_hold'
            elif actual_hold.get('owner') == AGY_HOLD_OWNER:
                code = 'unrecorded_hold'
            else:
                code = 'foreign_hold'
            diagnostics[pool] = {
                'status': 'skipped',
                'code': code,
                'map': actual_map,
                'owner': actual_hold.get('owner'),
                'reason': actual_hold.get('reason'),
                'readback': _hold_diagnostic(pool, holds),
            }
            skipped.append({'pool': pool, 'code': code, 'map': actual_map, 'owner': actual_hold.get('owner')})
            continue

        # Combination C: auto episode with hold present -> verify ownership & exact match (or recover pending write).
        _PENDING_KEYS = (
            'pending_stage', 'pending_reason', 'pending_resets_at', 'pending_source',
            'pending_action', 'unpause_cleared', 'pending_window', 'pending_ttl', 'pending_session_resets_at',
            'pending_empty_only',
        )
        if has_hold and is_auto:
            pending_stage = tracked.get('pending_stage')
            pending_reason = tracked.get('pending_reason')
            pending_window = tracked.get('pending_window') or (
                'session' if pending_reason == AGY_SESSION_PAUSE_REASON else 'weekly'
            )
            pending_ttl = tracked.get('pending_ttl')
            pending_expect_expiry = pending_ttl is not None
            pending_session_reset = (
                float(tracked['pending_session_resets_at'])
                if type(tracked.get('pending_session_resets_at')) in (int, float)
                and math.isfinite(tracked['pending_session_resets_at'])
                else None
            )
            if (tracked.get('status') in ('pending', 'uncertain')
                    and pending_stage in ('drained', 'paused')
                    and ((pending_stage == 'paused' and paused_hold is not None
                          and _matches_expected_agy_hold(
                              paused_hold, pool, pending_reason,
                              expect_expiry=pending_expect_expiry,
                              expected_ttl=pending_ttl,
                              expected_until=pending_session_reset if pending_window == 'session' else None,
                          ))
                         or (pending_stage == 'drained' and drained_hold is not None
                             and _matches_expected_agy_hold(drained_hold, pool, pending_reason)))):
                tracked['stage'] = pending_stage
                tracked['reason'] = pending_reason
                tracked['window'] = pending_window
                tracked['empty_only'] = tracked.get('pending_empty_only') is True
                if pending_window == 'session':
                    tracked['resets_at'] = None
                    tracked['session_resets_at'] = pending_session_reset
                    tracked['ttl'] = pending_ttl
                    tracked['has_expiry'] = pending_expect_expiry
                    tracked_reset = None
                else:
                    tracked.pop('session_resets_at', None)
                    tracked.pop('ttl', None)
                    tracked.pop('has_expiry', None)
                    if type(tracked.get('pending_resets_at')) in (int, float) and math.isfinite(tracked['pending_resets_at']):
                        tracked['resets_at'] = float(tracked['pending_resets_at'])
                        tracked_reset = tracked['resets_at']
                if tracked.get('pending_source') in _AGY_SOURCES:
                    tracked['source'] = tracked['pending_source']
                tracked['hold'] = dict(actual_hold)
                tracked['hold_verified'] = True
                tracked['status'] = 'active'
                for k in _PENDING_KEYS:
                    tracked.pop(k, None)
                tracked_kind = _tracked_agy_window(tracked)
                _update_paused_providers(
                    records, lambda data, p=pool, rec=dict(tracked): data.setdefault('paused_providers', {}).__setitem__(p, rec),
                )
            elif _matches_tracked_agy_hold(tracked, pool, paused_hold, drained_hold):
                if (tracked.get('hold_verified') is not True
                        or tracked.get('status') != 'active'
                        or tracked.get('pending_action') is not None
                        or tracked.get('unpause_cleared') is not None
                        or tracked.get('pending_stage') is not None):
                    tracked['hold'] = dict(actual_hold)
                    tracked['hold_verified'] = True
                    tracked['status'] = 'active'
                    for k in _PENDING_KEYS:
                        tracked.pop(k, None)
                    _update_paused_providers(
                        records, lambda data, p=pool, rec=dict(tracked): data.setdefault('paused_providers', {}).__setitem__(p, rec),
                    )
            else:
                diagnostics[pool] = {
                    'status': 'uncertain',
                    'code': 'config_changed',
                    'expected_stage': tracked.get('stage'),
                    'expected_hold': tracked.get('hold'),
                    'observed_map': actual_map,
                    'observed_hold': actual_hold,
                    'readback': _hold_diagnostic(pool, holds),
                }
                skipped.append({'pool': pool, 'code': 'config_changed', 'status': 'uncertain'})
                continue

        reset_passed_new = _confirmed_window_reset(tracked_reset, reset_val, now)
        weekly_pause_due = (
            tracked_reset is not None and now >= tracked_reset and tracked.get('stage') == 'paused'
        )
        tracked_until_ts = _tracked_hold_until_ts(tracked) if tracked_kind == 'session' else None
        hold_expired_now = tracked_until_ts is not None and now >= tracked_until_ts
        legacy_weekly_drain = bool(
            is_auto and tracked_kind == 'weekly' and tracked.get('stage') == 'drained'
            and tracked.get('reason') == AGY_DRAIN_REASON
        )
        legacy_pause = bool(
            is_auto and tracked.get('stage') == 'paused' and tracked.get('empty_only') is not True
            and tracked.get('reason') == (AGY_SESSION_PAUSE_REASON if tracked_kind == 'session' else AGY_PAUSE_REASON)
        )
        weekly_recovered = (
            tracked_kind == 'weekly' and (stage == 'healthy' or (weekly_pause_due and not fresh))
        )
        session_recovered = tracked_kind == 'session' and s_stage == 'healthy'

        # Combination D: auto episode recorded, but Pod config currently has NO hold on this pool.
        if not has_hold and is_auto:
            if tracked.get('pending_action') == 'unpause':
                if (tracked.get('unpause_cleared') is True
                        or weekly_recovered or reset_passed_new or session_recovered or hold_expired_now):
                    _update_paused_providers(records, lambda data, p=pool: (data.get('paused_providers') or {}).pop(p, None))
                    tracked = None
                    is_auto = False
                    tracked_kind = None
                    tracked_reset = None
                    diagnostics[pool] = {'status': 'ok', 'code': 'unpause_confirmed',
                                         'readback': _hold_diagnostic(pool, holds)}
                    if stage != 'hard_handoff' and s_stage != 'empty':
                        continue
                else:
                    uncertain_removed = dict(tracked, status='uncertain')
                    uncertain_removed.pop('pending_action', None)
                    uncertain_removed.pop('unpause_cleared', None)
                    _update_paused_providers(
                        records,
                        lambda data, p=pool, rec=uncertain_removed: data.setdefault('paused_providers', {}).__setitem__(p, rec),
                    )
                    diagnostics[pool] = {
                        'status': 'uncertain',
                        'code': 'config_changed_removed',
                        'readback': _hold_diagnostic(pool, holds),
                    }
                    skipped.append({'pool': pool, 'code': 'config_changed_removed', 'status': 'uncertain'})
                    continue
            if tracked is not None and tracked.get('hold_verified') is True:
                if tracked_kind == 'session':
                    if hold_expired_now:
                        _update_paused_providers(records, lambda data, p=pool: (data.get('paused_providers') or {}).pop(p, None))
                        tracked = None
                        is_auto = False
                        tracked_kind = None
                        tracked_reset = None
                        if not (fresh or session_fresh):
                            diagnostics[pool] = {'status': 'ok', 'code': 'hold_expired',
                                                 'readback': _hold_diagnostic(pool, holds)}
                            continue
                    elif session_recovered:
                        _update_paused_providers(records, lambda data, p=pool: (data.get('paused_providers') or {}).pop(p, None))
                        tracked = None
                        is_auto = False
                        tracked_kind = None
                        tracked_reset = None
                        if stage != 'hard_handoff':
                            diagnostics[pool] = {'status': 'ok', 'code': 'cleared_externally',
                                                 'readback': _hold_diagnostic(pool, holds)}
                            continue
                    else:
                        if tracked.get('status') != 'uncertain':
                            uncertain_removed = dict(tracked, status='uncertain')
                            _update_paused_providers(
                                records,
                                lambda data, p=pool, rec=uncertain_removed: data.setdefault('paused_providers', {}).__setitem__(p, rec),
                            )
                        diagnostics[pool] = {
                            'status': 'uncertain',
                            'code': 'config_changed_removed',
                            'readback': _hold_diagnostic(pool, holds),
                        }
                        skipped.append({'pool': pool, 'code': 'config_changed_removed', 'status': 'uncertain'})
                        continue
                elif weekly_recovered or reset_passed_new:
                    _update_paused_providers(records, lambda data, p=pool: (data.get('paused_providers') or {}).pop(p, None))
                    tracked = None
                    is_auto = False
                    tracked_kind = None
                    tracked_reset = None
                    if stage != 'hard_handoff' and s_stage != 'empty':
                        diagnostics[pool] = {'status': 'ok', 'code': 'cleared_externally',
                                             'readback': _hold_diagnostic(pool, holds)}
                        continue
                else:
                    if tracked.get('status') != 'uncertain':
                        uncertain_removed = dict(tracked, status='uncertain')
                        _update_paused_providers(
                            records,
                            lambda data, p=pool, rec=uncertain_removed: data.setdefault('paused_providers', {}).__setitem__(p, rec),
                        )
                    diagnostics[pool] = {
                        'status': 'uncertain',
                        'code': 'config_changed_removed',
                        'readback': _hold_diagnostic(pool, holds),
                    }
                    skipped.append({'pool': pool, 'code': 'config_changed_removed', 'status': 'uncertain'})
                    continue
            elif tracked is not None:
                # Unlanded pending intent: clean it before deciding fresh action.
                _update_paused_providers(records, lambda data, p=pool: (data.get('paused_providers') or {}).pop(p, None))
                tracked = None
                is_auto = False
                tracked_kind = None
                tracked_reset = None

        if not (fresh or session_fresh or weekly_recovered):
            diagnostics[pool] = {'status': 'ok', 'code': 'reading_unavailable',
                                 'readback': _hold_diagnostic(pool, holds)}
            continue

        # Decide target action for verified-owned or clean-slate pool.
        currently_weekly_paused = bool(is_auto and tracked and tracked_kind == 'weekly' and tracked.get('stage') == 'paused')
        currently_weekly_drained = bool(is_auto and tracked and tracked_kind == 'weekly' and tracked.get('stage') == 'drained')
        currently_session_paused = bool(is_auto and tracked and tracked_kind == 'session' and tracked.get('stage') == 'paused')
        desired = None
        desired_window = 'weekly'
        if not currently_weekly_paused and not currently_weekly_drained and not currently_session_paused:
            if stage == 'hard_handoff':
                desired = 'pause'
            elif session_fresh and s_stage == 'empty':
                desired = 'pause'
                desired_window = 'session'
        elif currently_weekly_drained:
            if legacy_weekly_drain and _matches_expected_agy_hold(drained_hold, pool, AGY_DRAIN_REASON):
                if stage == 'hard_handoff':
                    desired = 'pause'
                elif session_fresh and s_stage == 'empty':
                    desired = 'pause'
                    desired_window = 'session'
                elif fresh and stage == 'healthy':
                    desired = 'unpause'
        elif currently_weekly_paused:
            if weekly_recovered:
                if session_fresh and s_stage == 'empty':
                    desired = 'pause'
                    desired_window = 'session'
                else:
                    desired = 'unpause'
            elif stage == 'hard_handoff' and (legacy_pause or reset_passed_new
                                             or (tracked_reset is None and reset_val is not None)):
                tracked['empty_only'] = True
                if tracked_reset is None or reset_passed_new:
                    tracked['resets_at'] = reset_val
                    tracked['source'] = source
                _update_paused_providers(
                    records, lambda data, p=pool, rec=dict(tracked): data.setdefault('paused_providers', {}).__setitem__(p, rec),
                )
        elif currently_session_paused:
            if stage == 'hard_handoff':
                desired = 'pause'
                desired_window = 'weekly'
            elif session_recovered:
                desired = 'unpause'
            elif s_stage == 'empty' and tracked_until_ts is None and s_reset_val is not None:
                desired = 'pause'
                desired_window = 'session'
            elif s_stage == 'empty' and legacy_pause:
                tracked['empty_only'] = True
                _update_paused_providers(
                    records, lambda data, p=pool, rec=dict(tracked): data.setdefault('paused_providers', {}).__setitem__(p, rec),
                )

        if desired is None:
            diagnostics[pool] = {'status': 'ok', 'code': 'noop', 'stage': stage,
                                 'readback': _hold_diagnostic(pool, holds)}
            continue

        if desired == 'pause':
            target_stage = 'paused'
            if desired_window == 'session':
                expected_reason = AGY_SESSION_PAUSE_REASON
                expected_ttl = max(1, math.ceil(s_reset_val - now)) if s_reset_val is not None else None
                expect_expiry = expected_ttl is not None
                effective_reset = None
                effective_session_reset = s_reset_val
                episode_stamp = int(s_reset_val) if s_reset_val is not None else int(now)
                episode = f'agy-5h-pause:{pool}:{episode_stamp}'
            else:
                expected_reason = AGY_PAUSE_REASON
                expected_ttl = None
                expect_expiry = False
                effective_reset = reset_val if reset_val is not None else tracked_reset
                effective_session_reset = None
                episode_stamp = int(effective_reset) if effective_reset is not None else int(now)
                episode = f'agy-{desired}:{pool}:{episode_stamp}'
            prior_verified = dict(tracked) if (is_auto and tracked and tracked.get('hold_verified') is True) else None
            if prior_verified is not None:
                pending_rec = dict(
                    prior_verified,
                    status='pending',
                    pending_stage=target_stage,
                    pending_reason=expected_reason,
                    pending_window=desired_window,
                    pending_resets_at=effective_reset,
                    pending_session_resets_at=effective_session_reset,
                    pending_ttl=expected_ttl,
                    pending_source=source,
                    pending_empty_only=True,
                )
            else:
                pending_rec = {
                    'episode': episode,
                    'pool': pool,
                    'stage': target_stage,
                    'window': desired_window,
                    'owner': AGY_HOLD_OWNER,
                    'trigger': 'auto',
                    'empty_only': True,
                    'reason': expected_reason,
                    'resets_at': effective_reset,
                    'source': source,
                    'at': float(now),
                    'status': 'pending',
                    'hold_verified': False,
                }
                if desired_window == 'session':
                    pending_rec['session_resets_at'] = effective_session_reset
                    pending_rec['ttl'] = expected_ttl
                    pending_rec['has_expiry'] = expect_expiry
            _update_paused_providers(
                records, lambda data, p=pool, rec=dict(pending_rec): data.setdefault('paused_providers', {}).__setitem__(p, rec),
            )
            call_kw = {'owner': AGY_HOLD_OWNER, 'reason': expected_reason}
            if expected_ttl is not None:
                call_kw['ttl'] = expected_ttl
            pod_result = hold_runner(desired, pool, **call_kw)
            pod_ok = bool(isinstance(pod_result, dict) and pod_result.get('ok'))
            pod_rc = pod_result.get('rc') if isinstance(pod_result, dict) else None
            pod_err = _clean_text(pod_result.get('stderr', ''), 400) if isinstance(pod_result, dict) else ''
            holds = read_holds()
            diag = _hold_diagnostic(pool, holds)
            if not holds.get('ok'):
                uncertain_rec = dict(pending_rec, status='uncertain')
                _update_paused_providers(
                    records, lambda data, p=pool, rec=uncertain_rec: data.setdefault('paused_providers', {}).__setitem__(p, rec),
                )
                entry = {'action': desired, 'provider': 'antigravity', 'pool': pool, 'ok': False,
                         'verified': False, 'status': 'uncertain',
                         'code': 'readback_' + str(holds.get('code') or 'unreadable'),
                         'rc': pod_rc, 'readback': diag}
                actions.append(entry)
                diagnostics[pool] = entry
                continue

            after_paused = (holds.get('paused_meta') or {}).get(pool)
            after_drained = (holds.get('soft_drained_meta') or {}).get(pool)
            target_hold = after_paused if target_stage == 'paused' else after_drained
            other_hold = after_drained if target_stage == 'paused' else after_paused
            hold_matches = (
                other_hold is None
                and _matches_expected_agy_hold(
                    target_hold,
                    pool,
                    expected_reason,
                    expect_expiry=expect_expiry,
                    expected_ttl=expected_ttl,
                    expected_until=effective_session_reset if desired_window == 'session' else None,
                )
            )

            if pod_ok and hold_matches:
                verified_rec = {
                    'episode': episode,
                    'pool': pool,
                    'stage': target_stage,
                    'window': desired_window,
                    'owner': AGY_HOLD_OWNER,
                    'trigger': 'auto',
                    'empty_only': True,
                    'reason': expected_reason,
                    'resets_at': effective_reset,
                    'source': source,
                    'at': float(now),
                    'status': 'active',
                    'hold_verified': True,
                    'hold': dict(target_hold),
                }
                if desired_window == 'session':
                    verified_rec['session_resets_at'] = effective_session_reset
                    verified_rec['ttl'] = expected_ttl
                    verified_rec['has_expiry'] = expect_expiry
                _update_paused_providers(
                    records, lambda data, p=pool, rec=verified_rec: data.setdefault('paused_providers', {}).__setitem__(p, rec),
                )
                if desired_window == 'weekly':
                    _notify(admin, episode, f'OS paused pool {pool} (weekly quota empty; blocks new dispatches only).')
                entry = {'action': desired, 'provider': 'antigravity', 'pool': pool, 'ok': True,
                         'verified': True, 'owner': AGY_HOLD_OWNER, 'rc': pod_rc, 'readback': diag}
                if desired_window == 'session':
                    entry['window'] = 'session'
                    entry['ttl'] = expected_ttl
                actions.append(entry)
                diagnostics[pool] = entry
            else:
                if hold_matches:
                    uncertain_rec = dict(pending_rec, status='uncertain')
                    _update_paused_providers(
                        records, lambda data, p=pool, rec=uncertain_rec: data.setdefault('paused_providers', {}).__setitem__(p, rec),
                    )
                    status = 'uncertain'
                    code = 'command_failed_hold_present'
                elif prior_verified is not None and _matches_tracked_agy_hold(prior_verified, pool, after_paused, after_drained):
                    _update_paused_providers(
                        records, lambda data, p=pool, rec=dict(prior_verified): data.setdefault('paused_providers', {}).__setitem__(p, rec),
                    )
                    status = 'uncertain' if (pod_ok or pod_rc is None) else 'failed'
                    code = 'readback_mismatch' if pod_ok else 'pod_command_failed'
                elif prior_verified is None and pod_rc is not None:
                    _update_paused_providers(
                        records, lambda data, p=pool: (data.get('paused_providers') or {}).pop(p, None),
                    )
                    status = 'uncertain' if pod_ok else 'failed'
                    code = 'readback_mismatch' if pod_ok else 'pod_command_failed'
                else:
                    uncertain_rec = dict(pending_rec, status='uncertain')
                    _update_paused_providers(
                        records, lambda data, p=pool, rec=uncertain_rec: data.setdefault('paused_providers', {}).__setitem__(p, rec),
                    )
                    status = 'uncertain'
                    code = 'readback_mismatch' if pod_ok else 'pod_command_uncertain'
                entry = {'action': desired, 'provider': 'antigravity', 'pool': pool, 'ok': False,
                         'verified': False, 'status': status, 'code': code,
                         'rc': pod_rc, 'stderr': pod_err, 'readback': diag}
                actions.append(entry)
                diagnostics[pool] = entry
        else:
            # desired == 'unpause': keep tracked episode until post-op readback proves pool cleared from BOTH maps.
            if tracked_kind == 'weekly':
                unpause_stamp = (
                    int(tracked_reset) if tracked_reset is not None else
                    int(reset_val) if reset_val is not None else
                    int(tracked['at']) if type(tracked.get('at')) in (int, float) and math.isfinite(tracked['at']) else
                    int(now)
                )
                episode = f'agy-unpause:{pool}:{unpause_stamp}'
            pending_unpause = dict(tracked, status='pending', pending_action='unpause')
            pending_unpause.pop('unpause_cleared', None)
            _update_paused_providers(
                records, lambda data, p=pool, rec=pending_unpause: data.setdefault('paused_providers', {}).__setitem__(p, rec),
            )
            pod_result = hold_runner('unpause', pool, owner=AGY_HOLD_OWNER)
            pod_ok = bool(isinstance(pod_result, dict) and pod_result.get('ok'))
            pod_rc = pod_result.get('rc') if isinstance(pod_result, dict) else None
            pod_err = _clean_text(pod_result.get('stderr', ''), 400) if isinstance(pod_result, dict) else ''
            holds = read_holds()
            diag = _hold_diagnostic(pool, holds)
            if not holds.get('ok'):
                uncertain_rec = dict(tracked, status='uncertain', pending_action='unpause')
                uncertain_rec.pop('unpause_cleared', None)
                _update_paused_providers(
                    records, lambda data, p=pool, rec=uncertain_rec: data.setdefault('paused_providers', {}).__setitem__(p, rec),
                )
                entry = {'action': 'unpause', 'provider': 'antigravity', 'pool': pool, 'ok': False,
                         'verified': False, 'status': 'uncertain',
                         'code': 'readback_' + str(holds.get('code') or 'unreadable'),
                         'rc': pod_rc, 'readback': diag}
                actions.append(entry)
                diagnostics[pool] = entry
                continue

            after_paused = (holds.get('paused_meta') or {}).get(pool)
            after_drained = (holds.get('soft_drained_meta') or {}).get(pool)
            cleared = (after_paused is None and after_drained is None)
            if pod_ok and cleared:
                _update_paused_providers(
                    records, lambda data, p=pool: (data.get('paused_providers') or {}).pop(p, None),
                )
                if tracked_kind == 'weekly':
                    recovery = 'fresh positive weekly quota' if stage == 'healthy' else 'weekly reset time reached'
                    _notify(admin, episode, f'OS resumed pool {pool} ({recovery}).')
                entry = {'action': 'unpause', 'provider': 'antigravity', 'pool': pool, 'ok': True,
                         'verified': True, 'owner': AGY_HOLD_OWNER, 'rc': pod_rc, 'readback': diag}
                actions.append(entry)
                diagnostics[pool] = entry
            else:
                if _matches_tracked_agy_hold(tracked, pool, after_paused, after_drained):
                    restored = dict(tracked, status='active')
                    restored.pop('pending_action', None)
                    restored.pop('unpause_cleared', None)
                    _update_paused_providers(
                        records, lambda data, p=pool, rec=restored: data.setdefault('paused_providers', {}).__setitem__(p, rec),
                    )
                    status = 'uncertain' if (pod_ok or pod_rc is None) else 'failed'
                    code = 'readback_still_held' if pod_ok else 'pod_command_failed'
                else:
                    uncertain_rec = dict(tracked, status='uncertain', pending_action='unpause')
                    if cleared:
                        uncertain_rec['unpause_cleared'] = True
                    else:
                        uncertain_rec.pop('unpause_cleared', None)
                    _update_paused_providers(
                        records, lambda data, p=pool, rec=uncertain_rec: data.setdefault('paused_providers', {}).__setitem__(p, rec),
                    )
                    status = 'uncertain'
                    code = 'command_failed_hold_cleared' if cleared else 'readback_mismatch'
                entry = {'action': 'unpause', 'provider': 'antigravity', 'pool': pool, 'ok': False,
                         'verified': False, 'status': status, 'code': code,
                         'rc': pod_rc, 'stderr': pod_err, 'readback': diag}
                actions.append(entry)
                diagnostics[pool] = entry

    return {
        'actions': actions,
        'skipped': skipped,
        'observed_resets': observed_resets,
        'holds': diagnostics,
        'last_holds': holds,
    }


_CONDITIONAL_PAUSE_POOLS = frozenset(('claude-max', 'codex', 'agy-gemini', 'agy-claude'))
_CONDITIONAL_PAUSE_RE = re.compile(
    r'^until (claude-max|codex|agy-gemini|agy-claude) at ([1-9][0-9]?)% left$', re.ASCII,
)


def parse_conditional_pause_reason(reason) -> dict | None:
    """Parse exact whole-reason conditional pause: 'until <pool> at <1..99>% left' (weekly remainder)."""
    m = _CONDITIONAL_PAUSE_RE.fullmatch(reason) if isinstance(reason, str) else None
    if not m:
        return None
    return {'pool': m.group(1), 'threshold_percent': float(int(m.group(2))), 'reason': reason, 'window': 'weekly'}


def _default_conditional_unpause_runner(target: str, *, reason: str, owner: str | None = None) -> dict:
    from om_admin_fam_pod import Native, RELAY_PROJECT
    return Native(RELAY_PROJECT).pod_conditional_unpause(target, reason=reason, owner=owner)


def _weekly_pool_readings(assessments: dict | None, snap, now: float) -> dict[str, tuple[float, float]]:
    def _num(v, lo: float, hi: float, *, strict_lo: bool = False):
        if type(v) not in (int, float) or not math.isfinite(v):
            return None
        return float(v) if (lo < v <= hi if strict_lo else lo <= v <= hi) else None
    out: dict[str, tuple[float, float]] = {}
    pools = snap.get('pools') if isinstance(snap, dict) and snap.get('schema') == 'ce-orca-quota/v1' and snap.get('ok') is True else None
    if isinstance(pools, dict):
        for pool in _CONDITIONAL_PAUSE_POOLS:
            e = pools.get(pool)
            w = e.get('weekly') if isinstance(e, dict) and e.get('state') == 'ok' and e.get('available') is True and e.get('stale') is False else None
            reset_ok = isinstance(w, dict) and w.get('expired') is not True and (w.get('resets_at') is None or _num(w.get('resets_at'), now, math.inf, strict_lo=True) is not None)
            rem = _num(w.get('remaining_percent'), 0.0, 100.0) if reset_ok else None
            obs = _num(e.get('updated_at'), now - 600.0, now + 60.0, strict_lo=True) if rem is not None else None
            if obs is not None:
                out[pool] = (rem, obs)
    for key, pool, req_win in (('claude', 'claude-max', 'seven_day'), ('codex', 'codex', None),
                               ('agy-gemini', 'agy-gemini', 'weekly'), ('agy-claude', 'agy-claude', 'weekly')):
        info = assessments.get(key) if isinstance(assessments, dict) and pool not in out else None
        if isinstance(info, dict) and info.get('stage', 'unknown') != 'unknown' and (not req_win or info.get('window') == req_win):
            reset_ok = info.get('resets_at') is None or _num(info.get('resets_at'), now, math.inf, strict_lo=True) is not None
            rem = _num(info.get('weekly_remaining_percent'), 0.0, 100.0) if reset_ok else None
            obs = _num(info.get('observed_at'), now - 600.0, now + 60.0, strict_lo=True) if rem is not None else None
            if obs is not None:
                out[pool] = (rem, obs)
    return out


def _reconcile_conditional_pauses(admin, records, holds: dict | None, readings: dict[str, tuple[float, float]], *,
                                  read_holds, runner, now: float) -> tuple[list[dict], dict | None]:
    if not isinstance(holds, dict) or not holds.get('ok'):
        return [], holds
    raw_cp = _read_records_snapshot(records).get('conditional_pauses')
    tracked = dict(raw_cp) if isinstance(raw_cp, dict) else {}
    meta = holds.get('paused_meta') or {}
    active = {t: (meta[t], c) for t in (holds.get('paused_agents') or ())
              if t in _CONDITIONAL_PAUSE_POOLS and isinstance(meta.get(t), dict)
              and (c := parse_conditional_pause_reason(meta[t].get('reason'))) is not None}
    for old in [t for t in tracked if t not in active]:
        _update_paused_providers(records, lambda d, t=old: (d.get('conditional_pauses') or {}).pop(t, None) if isinstance(d.get('conditional_pauses'), dict) else None)
    actions, latest = [], holds
    for target, (hold, cond) in active.items():
        owner, prev = hold.get('owner'), tracked.get(target)
        seen_at = prev.get('seen_at') if isinstance(prev, dict) else None
        if not (isinstance(prev, dict) and prev.get('reason') == hold['reason'] and prev.get('owner') == owner
                and type(seen_at) in (int, float) and math.isfinite(seen_at)):
            _update_paused_providers(records, lambda d, t=target, r=hold['reason'], o=owner, ts=now:
                                     d.setdefault('conditional_pauses', {}).__setitem__(t, {'reason': r, 'owner': o, 'seen_at': ts}))
            continue
        reading = readings.get(cond['pool'])
        if reading is None or reading[1] <= float(seen_at) or reading[0] > cond['threshold_percent']:
            continue
        before = read_holds()
        live = (before.get('paused_meta') or {}).get(target) if isinstance(before, dict) and before.get('ok') else None
        if not (isinstance(before, dict) and before.get('ok') and target in before['paused_agents']
                and isinstance(live, dict) and live.get('reason') == hold['reason'] and live.get('owner') == owner):
            continue
        try:
            if callable(runner):
                ok = runner(['pod', 'models', '--unpause', target] + (['--owner', owner] if owner else []))[0] == 0
                code_hint = None
            else:
                res = _default_conditional_unpause_runner(target, reason=hold['reason'], owner=owner)
                if isinstance(res, dict) and res.get('code') == 'hold_changed':
                    continue
                ok, code_hint = bool(isinstance(res, dict) and res.get('ok')), None
        except Exception:
            ok, code_hint = False, 'unpause_failed'
        after = read_holds()
        latest = after if isinstance(after, dict) and after.get('ok') else latest
        ended = ok and isinstance(after, dict) and after.get('ok') and target not in after['paused_agents']
        if ended:
            _update_paused_providers(records, lambda d, t=target: (d.get('conditional_pauses') or {}).pop(t, None) if isinstance(d.get('conditional_pauses'), dict) else None)
        actions.append({'action': 'unpause', 'target': target, 'trigger': 'conditional_pause', 'condition': cond['reason'],
                        'pool': cond['pool'], 'ok': ended,
                        **({'remaining_percent': reading[0]} if ended else {'code': code_hint or ('unpause_failed' if not ok else 'readback_unclear')})})
        _notify(admin, f"cond-unpause:{target}:{int(now)}" if ended else f"cond-unpause-err:{target}:{hold['reason']}",
                f"Ended conditional pause on {target} ({cond['reason']} weekly; read {reading[0]:g}% left)." if ended
                else f"Could not confirm ending conditional pause on {target} ({cond['reason']} weekly); left as is for this round.")
    return actions, latest


def reconcile_paused_agents(admin, records, assessments: dict, *, paused_now=None,
                            runner=None, now=None, config_path=None,
                            pod_config_reader=None, agy_hold_runner=None,
                            overlay_end_runner=None, _extra_weekly_pools=None,
                            _quota_snapshot=None) -> dict:
    """Reconcile Claude's two-stage holds and AGY's exact-zero pauses.

    Pod readback verifies AGY ownership before transitions and after mutations.
    Codex holds are reported as read from Pod. Past quota writes left no Pod owner
    marker on Codex holds, so a historical OS record gives no authority to clear one.
    """
    now = time.time() if now is None else float(now)
    soft_drained: list[str] = []
    actions = []
    skipped = []
    observed_resets = []
    holds_diag = {}
    state = _read_paused_providers(records)
    has_agy = (
        (isinstance(assessments, dict) and any(pool in assessments for pool in AGY_POOLS))
        or any(pool in state for pool in AGY_POOLS)
    )
    cfg_reader = pod_config_reader if callable(pod_config_reader) else _default_agy_config_reader

    def _read_holds():
        try:
            payload = cfg_reader()
        except Exception:
            payload = None
        return parse_pod_config_holds(payload, expected_path=POD_CONFIG_DEFAULT, now=now)

    initial_holds = None
    metered_holds_ok = True
    if paused_now is not None:
        paused = list(paused_now)
    elif config_path is None and (has_agy or callable(pod_config_reader)):
        initial_holds = _read_holds()
        if initial_holds.get('ok'):
            paused = [a for a in initial_holds['paused_agents'] if a in HOLD_TARGETS]
            soft_drained = [a for a in initial_holds['soft_drained_agents'] if a in HOLD_TARGETS]
        else:
            metered_holds_ok = False
            paused = []
            code = 'pod_config_' + str(initial_holds.get('code') or 'unreadable')
            for provider in METERED_PROVIDERS:
                info = assessments.get(provider) if isinstance(assessments, dict) else None
                if (info or {}).get('stage', 'unknown') != 'unknown' or isinstance(state.get(provider), dict):
                    holds_diag[provider] = {
                        'status': 'uncertain',
                        'code': code,
                        'readback': _hold_diagnostic(provider, initial_holds),
                    }
                    skipped.append({'provider': provider, 'code': code, 'status': 'uncertain'})
    else:
        paused = list(read_paused_agents(config_path))

    metered_mutated = False
    if metered_holds_ok:
        for provider in METERED_PROVIDERS:
            info = assessments.get(provider) if isinstance(assessments, dict) else None
            stage = (info or {}).get('stage', 'unknown')
            if stage == 'unknown':
                continue
            rem = (info or {}).get('remaining_percent')
            resets_at = (info or {}).get('resets_at')
            is_paused = provider in paused
            tracked = state.get(provider) if isinstance(state.get(provider), dict) else None

            if stage == 'hard_handoff' and not is_paused:
                result = set_agent_paused(provider, True, runner=runner)
                actions.append({'action': 'pause', 'provider': provider, 'ok': result['ok']})
                if result['ok']:
                    metered_mutated = True
                    episode = f'pause:{provider}:{int(resets_at or now)}'
                    _update_paused_providers(
                        records,
                        lambda data, p=provider, ep=episode, r=resets_at, at=now: data.setdefault(
                            'paused_providers', {}).__setitem__(p, {'episode': ep, 'stage': 'paused',
                                                                    'paused_at': at, 'resets_at': r}),
                    )
                    _notify(admin, episode, f'OS paused provider {provider} (weekly quota is empty).')
            elif stage == 'healthy' and not is_paused and tracked and tracked.get('stage') == 'drained':
                # A drain an earlier release set at 3% remaining: lift it once. If Pod no longer holds it, or
                # the drain has an owner (OS set none), only the stale record goes.
                ours = initial_holds is None or (
                    provider in soft_drained
                    and not ((initial_holds.get('soft_drained_meta') or {}).get(provider) or {}).get('owner'))
                result = set_agent_paused(provider, False, runner=runner) if ours else {'ok': True}
                if ours:
                    actions.append({'action': 'undrain', 'provider': provider, 'ok': result['ok']})
                    metered_mutated = metered_mutated or result['ok']
                if result['ok']:
                    _update_paused_providers(
                        records,
                        lambda data, p=provider: (data.get('paused_providers') or {}).pop(p, None),
                    )
                if ours and result['ok']:
                    _notify(admin, f'undrain:{provider}:{int(resets_at or now)}', f'OS resumed provider {provider}.')
            elif is_paused:
                meta = (initial_holds.get('paused_meta') or {}).get(provider) if isinstance(initial_holds, dict) else None
                if isinstance(meta, dict) and (parse_conditional_pause_reason(meta.get('reason')) is not None
                                               or (not tracked and (meta.get('reason') or meta.get('owner')))):
                    continue
                tracked_reset = tracked.get('resets_at') if tracked else None
                reset_due = type(tracked_reset) in (int, float) and now >= tracked_reset
                own_pause = bool(tracked) and tracked.get('stage') == 'paused'
                hysteresis_cleared = (stage == 'healthy' and type(rem) in (int, float)
                                      and (own_pause or rem > AUTO_UNPAUSE_HYSTERESIS))
                if hysteresis_cleared or reset_due:
                    result = set_agent_paused(provider, False, runner=runner)
                    actions.append({'action': 'unpause', 'provider': provider, 'ok': result['ok']})
                    if result['ok']:
                        metered_mutated = True
                        episode = f'unpause:{provider}:{int(tracked_reset or now)}'
                        _update_paused_providers(
                            records,
                            lambda data, p=provider: (data.get('paused_providers') or {}).pop(p, None),
                        )
                        _notify(admin, episode, f'OS resumed provider {provider} (quota available again).')

    # Observe confirmed weekly resets for claude-max and codex (non-weekly windows and stale/missing inputs are never inferred).
    extra_pools = _extra_weekly_pools if isinstance(_extra_weekly_pools, dict) else {}
    for assess_key, pool_key, default_source in (('claude', 'claude-max', 'claude'), ('codex', 'codex', 'codex')):
        info = assessments.get(assess_key) if isinstance(assessments, dict) else None
        reset_val = None
        observed_at = None
        src = default_source
        if (pool_key == 'claude-max' and isinstance(info, dict) and info.get('window') == 'seven_day'
              and type(info.get('resets_at')) in (int, float)
              and math.isfinite(info['resets_at']) and info['resets_at'] > now):
            reset_val = float(info['resets_at'])
            observed_at = info.get('observed_at')
        elif pool_key in extra_pools:
            reset_val, src, observed_at = extra_pools[pool_key]
        if reset_val is not None and observed_at is not None:
            tracked = state.get(assess_key) if isinstance(state.get(assess_key), dict) else None
            tracked_reset = (
                float(tracked['resets_at'])
                if tracked and type(tracked.get('resets_at')) in (int, float)
                and math.isfinite(tracked['resets_at']) else None
            )
            reset_rec = _record_pool_window_and_reset(
                records, pool_key, reset_val, src, now, tracked_reset, observed_at=observed_at,
            )
            if reset_rec is not None:
                observed_resets.append(reset_rec)

    if has_agy:
        hold_runner = agy_hold_runner if callable(agy_hold_runner) else _default_agy_hold_runner
        agy_res = _reconcile_agy_pools(
            admin, records, assessments, now=now,
            hold_runner=hold_runner, read_holds=_read_holds,
            initial_holds=None if metered_mutated else initial_holds,
        )
        actions.extend(agy_res['actions'])
        skipped.extend(agy_res['skipped'])
        observed_resets.extend(agy_res['observed_resets'])
        holds_diag.update(agy_res['holds'])
        last_holds = agy_res.get('last_holds')
        if paused_now is None and isinstance(last_holds, dict) and last_holds.get('ok'):
            paused = [a for a in last_holds['paused_agents'] if a in HOLD_TARGETS]
            soft_drained = [a for a in last_holds['soft_drained_agents'] if a in HOLD_TARGETS]
    else:
        last_holds = None
    cond_holds = last_holds if isinstance(last_holds, dict) and last_holds.get('ok') else (None if metered_mutated else initial_holds)
    if cond_holds is None and paused_now is None and config_path is None and (has_agy or callable(pod_config_reader)):
        cond_holds = _read_holds()
    cond_actions, final_holds = _reconcile_conditional_pauses(
        admin, records, cond_holds, _weekly_pool_readings(assessments, _quota_snapshot, now),
        read_holds=_read_holds, runner=runner, now=now)
    actions.extend(cond_actions)
    if paused_now is None and isinstance(final_holds, dict) and final_holds.get('ok'):
        paused = [a for a in final_holds['paused_agents'] if a in HOLD_TARGETS]
        soft_drained = [a for a in final_holds['soft_drained_agents'] if a in HOLD_TARGETS]

    active_overlay_runner = overlay_end_runner if callable(overlay_end_runner) else None
    overlay_ends = _deliver_pending_reset_overlays(records, overlay_runner=active_overlay_runner, now=now)

    return {
        'paused': paused,
        'soft_drained': soft_drained,
        'actions': actions,
        'skipped': skipped,
        'observed_resets': observed_resets,
        'overlay_ends': overlay_ends,
        'holds': holds_diag,
    }


def upkeep(admin, records=None, quota=None, *, codex_usage=None, agy_usage=None, paused_now=None,
           runner=None, now=None, config_path=None, claude_reader=None, codex_reader=None,
           agy_reader=None, pod_config_reader=None, agy_hold_runner=None, overlay_end_runner=None,
           agy_log_dir=None, clock=time.time) -> dict:
    """Read and reconcile Claude and AGY quota during the monitor sweep."""
    if quota is None and callable(claude_reader):
        try:
            quota = claude_reader()
        except Exception:
            quota = None
    if codex_usage is None and callable(codex_reader):
        try:
            codex_usage = codex_reader()
        except Exception:
            codex_usage = None
    if agy_usage is None and callable(agy_reader):
        try:
            agy_usage = agy_reader()
        except Exception:
            agy_usage = None
    # The Claude reader timestamps receipt during the fetch. Assess after the readers return.
    now = clock() if now is None else now
    assessments = {'claude': assess_claude(quota, now=now)}
    if codex_usage is not None:
        assessments['codex'] = assess_codex(codex_usage, now=now)
    if agy_usage is not None or callable(agy_reader):
        assessments.update(assess_agy(agy_usage, now=now))
    agy_log = read_agy_refusals(records, agy_log_dir, now=now) if agy_log_dir is not None else None
    apply_agy_refusals(assessments, records, now=now)
    extra_weekly_pools = _extra_weekly_pools_from_snapshot(agy_usage, now=now)
    reconciled = reconcile_paused_agents(
        admin, records, assessments, paused_now=paused_now, runner=runner, now=now,
        config_path=config_path, pod_config_reader=pod_config_reader, agy_hold_runner=agy_hold_runner,
        overlay_end_runner=overlay_end_runner, _extra_weekly_pools=extra_weekly_pools,
        _quota_snapshot=agy_usage,
    )
    return {'assessments': assessments, **reconciled, **({'agy_log': agy_log} if agy_log is not None else {})}


def _notify(admin, dedupe_key: str, text: str) -> None:
    if admin is None or not hasattr(admin, 'relay'):
        return
    try:
        admin.relay({'v': 1, 'op': 'notice.send', 'dedupe_key': dedupe_key[:128], 'text_html': html.escape(text)})
    except (OSError, ValueError, AttributeError):
        pass


def handoff_commit_message(objective: str, from_agent: str, to_agent: str, *,
                           state: str = 'red', reason: str = 'quota_handoff', summary: str = '') -> str:
    """Format the non-model WIP(handoff) commit message with Handoff-State trailer (FA-17)."""
    if state not in ('red', 'green'):
        raise ValueError("Handoff-State must be 'red' or 'green'.")
    clean_obj = ' '.join(str(objective or 'work').split())[:80]
    subject = f'WIP(handoff): {clean_obj} ({from_agent} -> {to_agent})'
    lines = [subject, '']
    if summary and summary.strip():
        lines.append(summary.strip()[:400])
        lines.append('')
    lines.extend([
        f'Handoff-Reason: {reason}',
        f'Handoff-From: {from_agent}',
        f'Handoff-To: {to_agent}',
        f'Handoff-State: {state}',
    ])
    return '\n'.join(lines) + '\n'


def _default_git_runner(worktree, args):
    proc = subprocess.run(['git', '-C', str(worktree), *args], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
    return proc.returncode, proc.stdout, proc.stderr


def stop_then_commit(worktree: pathlib.Path | str, *, objective: str, from_agent: str, to_agent: str,
                     is_idle, test_runner=None, git_runner=None, cleanup_callbacks=(),
                     reason: str = 'quota_handoff', summary: str = '') -> dict:
    """Non-model stop-then-commit WIP(handoff) checkpoint (FA-17).

    1. Confirms the worker terminal is idle before touching git (prevents two writers in one worktree).
    2. Runs optional cleanup callbacks (e.g. releasing browser_lease / reaping child helpers on 0%/refused).
    3. Inspects tracked changes only (untracked scratch/secret files are never staged).
    4. Optionally runs `test_runner(worktree)` to record an honest `Handoff-State: green|red` trailer.
    5. Commits tracked changes with zero model tokens so a successor on `to_agent` can resume cleanly.
    """
    if not callable(is_idle) or not is_idle():
        return {'ok': False, 'code': 'worker_not_idle', 'committed': False}
    cleanups = []
    for callback in cleanup_callbacks or ():
        if not callable(callback):
            continue
        try:
            callback()
            cleanups.append('ok')
        except Exception as exc:
            cleanups.append('error:' + type(exc).__name__)
    git = (lambda *args: _default_git_runner(worktree, args)) if git_runner is None else (
        lambda *args: git_runner(worktree, list(args)))
    rc, status_out, err = git('status', '--porcelain', '--untracked-files=no')
    if rc != 0:
        return {'ok': False, 'code': 'git_status_failed', 'committed': False,
                'detail': err[:200], 'cleanups': cleanups}
    tracked_files = [line[3:].strip() for line in status_out.splitlines() if len(line) > 3]
    if not tracked_files:
        rc_head, head_out, _ = git('rev-parse', 'HEAD')
        return {'ok': True, 'committed': False, 'state': 'clean',
                'head': head_out.strip() if rc_head == 0 else None, 'files': [], 'cleanups': cleanups}
    handoff_state = 'red'
    if callable(test_runner):
        try:
            handoff_state = 'green' if bool(test_runner(worktree)) else 'red'
        except Exception:
            handoff_state = 'red'
    rc_add, _, err_add = git('add', '-u')
    if rc_add != 0:
        return {'ok': False, 'code': 'git_add_failed', 'committed': False,
                'detail': err_add[:200], 'cleanups': cleanups}
    message = handoff_commit_message(objective, from_agent, to_agent, state=handoff_state,
                                     reason=reason, summary=summary)
    rc_commit, _, err_commit = git('commit', '--no-verify', '-m', message)
    if rc_commit != 0:
        return {'ok': False, 'code': 'git_commit_failed', 'committed': False,
                'detail': err_commit[:200], 'cleanups': cleanups}
    rc_head, head_out, _ = git('rev-parse', 'HEAD')
    return {
        'ok': True,
        'committed': True,
        'head': head_out.strip() if rc_head == 0 else None,
        'handoff_state': handoff_state,
        'files': tracked_files,
        'cleanups': cleanups,
        'message': message,
    }


_AGY_INDIVIDUAL_QUOTA_BANNER = re.compile(
    r'^⚠\ufe0f?\s+Individual quota reached\.(?:\s|$)'
    r'|^Individual quota reached\.\s+Please upgrade your subscription\b',
    re.I,
)
_QUOTA_REFUSAL_PATTERNS = (
    _AGY_INDIVIDUAL_QUOTA_BANNER,
    re.compile(r'\b(?:insufficient[_ -]?quota|quota[_ -]?(?:exceeded|exhausted|empty|depleted|refus\w*|limit|stop)|out of quota)\b', re.I),
    re.compile(r'\b(?:rate[_ -]?(?:limit(?:ed|s)?|cap)|ratelimit|too many requests|http\s*429|status\s*429|\b429\b)\b', re.I),
    re.compile(r'\b(?:usage[_ -]?(?:limit|cap)|weekly[_ -]?(?:limit|cap)|five[- ]?hour[_ -]?(?:limit|cap)|5[- ]?hour[_ -]?(?:limit|cap)|hit your (?:usage |weekly |five[- ]?hour |5[- ]?hour |rate |spend |billing )?(?:limit|cap)|(?:limit|cap) (?:reached|exceeded))\b', re.I),
    re.compile(r'\b(?:credits?[_ -]?(?:exhausted|depleted|empty|insufficient|zero)|out of credits?|insufficient credits?|no credits? left|billing[_ -]?(?:limit|cap)|spend[_ -]?(?:limit|cap)|overage[_ -]?disabled)\b', re.I),
)

# Verified provider content-refusal banner lines observed on this host (kept separate from quota patterns).
# Codex: verified in real Orca escalation records (e.g. msg_rest_0338549228162977c264947d,
# msg_rest_42113536201bbfb3bef39a7a, msg_rest_3932ab8a1b13bb5ceea50be1) and #1078.
# Claude and Gemini/Antigravity have no verified content-refusal banners observed on this host;
# unverified wording is intentionally unsupported rather than guessed.
_CONTENT_REFUSAL_BANNER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('codex', re.compile(r"^ⓘ\s+This content can['\u2019]t be shown$")),
)
_CODEX_CONTENT_REFUSAL_DETAIL_RE = re.compile(
    r"^We take extra care with some cybersecurity requests\."
    r"(?:\s+If you['\u2019]re doing authorized security work,\s+apply for Daybreak to get broader access\.)?$",
)
_CODEX_CONTENT_REFUSAL_LINK_PATTERNS = (
    re.compile(r'^Learn more:\s+https://help\.openai\.com/en/articles/20001326$'),
    re.compile(r'^Apply for Daybreak:\s+https://chatgpt\.com/admin/status-and-access$'),
)
_CODEX_BG_TERMINALS_RE = re.compile(
    r'^\s*\d+\s+background\s+terminals?\s+running\s*·\s*/ps\s+to\s+view\s*·\s*/stop\s+to\s+close\s*$'
)
_CODEX_IDLE_PROMPT_RE = re.compile(r'^›(?:\s+Ask Codex to do anything|\s*)?$')
_CODEX_DIVIDER_RE = re.compile(r'^\s*[─━═\-]{10,}\s*$')
_CODEX_SHORTCUTS_RE = re.compile(r'^\s*\?\s+for\s+shortcuts\s*$')
_CODEX_CONTEXT_FOOTER_RE = re.compile(
    r'^\s*\d{1,3}%\s+context\s+left(?:\s*·\s*\?\s+for\s+shortcuts)?\s*$', re.I
)
_CODEX_MODEL_FOOTER_RE = re.compile(
    r'^\s*(?:gpt-\d[\w.\-]*|o\d[\w.\-]*)\s+(?:low|medium|high|xhigh|max)\s*·\s*'
    r'(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
    r'(?:\s*·\s*(?:(?:5h|weekly)\s+\d{1,3}%\s+left|\d{1,3}%\s+(?:context\s+)?left|(?:~/|/)[\w./\-~]+))*'
    r'|\d{1,3}%\s+(?:context\s+)?left(?:\s*·\s*(?:~/|/)[\w./\-~]+)?'
    r'|(?:~/|/)[\w./\-~]+)\s*$',
    re.I,
)
_CODEX_SESSION_UUID_RE = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z')
_CODEX_ROLLOUT_NAME_RE = re.compile(
    r'^rollout-[0-9T-]+-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl\Z'
)
_CODEX_CONTENT_REFUSAL_ERROR_CODES = frozenset({'cyber_policy'})
_CODEX_PRE_BANNER_UI_RE = re.compile(r'^(?:›\s+\S|•\s+\S|[└├│┌╭╰─━═])')
_CODEX_ECHO_INTRO_ENDINGS = (':', '—', '-', ',', ';', '(', '[', '{')
_CODEX_DETAIL_BODY = (
    r"We take extra care with some cybersecurity requests\."
    r"(?:\s+If you['\u2019]re doing authorized security work,\s+apply for Daybreak to get broader access\.)?"
)
# Verified verbatim from live Dec 10-14 Codex rollout JSONL task_complete.error.message (codex_error_info=cyber_policy).
_CODEX_ROLLOUT_ERROR_BODY = (
    r"This content was flagged for possible cybersecurity risk\."
    r"(?:\s+If this seems wrong,\s+try rephrasing your request\.)?"
    r"(?:\s+If you['\u2019]re doing authorized security work that requires more cyber permissive safeguards,"
    r"\s+apply for Daybreak access via https://platform\.openai\.com/settings/organization/status-and-access before retrying\.)?"
)
_CONTENT_REFUSAL_REASON_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        'codex',
        re.compile(
            rf"^(?:ⓘ\s*)?This content can['\u2019]t be shown(?:\s*[:—\-]\s*{_CODEX_DETAIL_BODY})?$",
            re.I,
        ),
    ),
    ('codex', re.compile(rf'^{_CODEX_DETAIL_BODY}$', re.I)),
    ('codex', re.compile(rf'^{_CODEX_ROLLOUT_ERROR_BODY}$', re.I)),
    ('codex', re.compile(r'^content_refusal:codex:cyber_policy$')),
)
_GENERIC_ERROR_EXCLUSION_RE = re.compile(
    r'\b(?:http\s*5\d\d|status\s*5\d\d|internal server error|bad gateway|service unavailable|'
    r'crashed|oom|out of memory|network timeout|timed out|timeout|deadline|stalled|'
    r'unauthorized|invalid token|syntax error|no refusal|not refused|did not refuse|'
    r"didn['\u2019]t refuse|false positive|expected no|expected string|example only|test fixture)\b|\?",
    re.I,
)


def has_content_refusal_banners(agent) -> bool:
    """Return True if `agent` has at least one host-verified content-refusal banner pattern."""
    if not isinstance(agent, str) or not agent.strip():
        return False
    norm = agent.strip().lower()
    return any(prov == norm for prov, _ in _CONTENT_REFUSAL_BANNER_PATTERNS)


def content_refusal_provider(reason) -> str | None:
    """Return the provider owning a verified content-refusal reason, or None if unsupported/generic."""
    if not isinstance(reason, str):
        return None
    text = ' '.join(reason.split()).strip()
    if not text or len(text) > 1024:
        return None
    if _GENERIC_ERROR_EXCLUSION_RE.search(text) is not None:
        return None
    matched = {prov for prov, pattern in _CONTENT_REFUSAL_REASON_PATTERNS if pattern.search(text) is not None}
    return next(iter(matched)) if len(matched) == 1 else None


def is_quota_refusal(reason) -> bool:
    """Return True only when a refusal reason positively indicates provider quota, rate-limit, or credit exhaustion.

    Never conflates generic errors (timeouts, crashes, auth failures, content/policy refusals, bare 'refused')
    with provider quota loss.
    """
    if not isinstance(reason, str):
        return False
    text = ' '.join(reason.split()).strip()
    if not text or len(text) > 1024:
        return False
    return any(pattern.search(text) is not None for pattern in _QUOTA_REFUSAL_PATTERNS)


def is_content_refusal(reason, *, agent: str | None = None) -> bool:
    """Return True only when a refusal reason matches host-verified, provider-bound content-refusal wording.

    Classified separately from `is_quota_refusal`. Never matches generic errors (HTTP 500, timeouts, OOM,
    crashes, auth failures, bare 'refused') or unverified guessed provider wording.
    """
    prov = content_refusal_provider(reason)
    if prov is None:
        return False
    if agent is not None:
        norm = str(agent).strip().lower()
        return prov == norm
    return True


def classify_coordinator_refusal(reason) -> str | None:
    """Classify an auto-resumable coordinator refusal as 'quota_refusal' or 'content_refusal', else None."""
    if is_quota_refusal(reason):
        return 'quota_refusal'
    if is_content_refusal(reason):
        return 'content_refusal'
    return None


def _claude_weekly_from_sources(claude_reading, quota_snapshot, now: float) -> dict:
    assessed = assess_claude(claude_reading, now=now)
    if assessed.get('stage') != 'unknown':
        return assessed
    if not isinstance(quota_snapshot, dict) or quota_snapshot.get('ok') is not True:
        return assessed
    pools = quota_snapshot.get('pools')
    entry = pools.get('claude-max') if isinstance(pools, dict) else None
    if (not isinstance(entry, dict) or entry.get('stale') is True
            or entry.get('available') is not True and entry.get('code') != 'window_expired'):
        return assessed
    updated_at = entry.get('updated_at')
    if type(updated_at) not in (int, float) or not math.isfinite(updated_at) or not -60 <= now - updated_at <= 600:
        return assessed
    weekly = _claude_week(entry.get('weekly'), now)
    if weekly is None:
        return assessed
    rem = weekly['remaining_percent']
    stage = 'hard_handoff' if rem <= 0 else 'healthy'
    return dict(assessed, stage=stage, remaining_percent=rem, weekly_remaining_percent=rem,
                resets_at=weekly['resets_at'], window='seven_day')


def _codex_credits_state(codex_pool: dict | None) -> str:
    extra = codex_pool.get('extra_usage') if isinstance(codex_pool, dict) else None
    if not isinstance(extra, dict):
        return 'unknown'
    enabled = extra.get('enabled')
    if enabled is False:
        return 'exhausted'
    bal = extra.get('balance')
    if type(bal) in (int, float) and math.isfinite(bal) and bal <= 0:
        return 'exhausted'
    if enabled is True:
        if extra.get('unlimited') is True:
            return 'available'
        if type(bal) in (int, float) and math.isfinite(bal) and bal > 0:
            return 'available'
    return 'unknown'


def _coordinator_hold_targets(route: dict) -> tuple[str, ...]:
    agent = route.get('agent')
    model = str(route.get('model') or '')
    if agent == 'codex':
        return ('codex',)
    if agent == 'antigravity':
        pool = 'agy-claude' if model.startswith('claude-') else 'agy-gemini'
        return ('antigravity', pool)
    if agent == 'claude':
        return ('claude', 'claude-max')
    return (str(agent),) if agent else ()


def assess_coordinator_step(route: dict, *, holds=None, quota_snapshot=None, claude_reading=None,
                            refused_agents=(), refusal_kind: str | None = None,
                            skip_prior_step: bool = False, now: float | None = None) -> dict:
    """Evaluate one coordinator fallback step against Pod holds, quota/credits and last-turn refusal."""
    now = time.time() if now is None else float(now)
    agent = str(route.get('agent') or '')
    reasons: list[str] = []
    credits_state = None

    paused = set((holds or {}).get('paused_agents') or ()) if isinstance(holds, dict) else set()
    drained = set((holds or {}).get('soft_drained_agents') or ()) if isinstance(holds, dict) else set()
    targets = _coordinator_hold_targets(route)
    if any(t in paused for t in targets):
        reasons.append('pod_paused')
    if any(t in drained for t in targets):
        reasons.append('pod_drained')

    if skip_prior_step:
        reasons.append('prior_chain_step_skipped')

    refused_set = {str(a) for a in (refused_agents or ()) if a}
    if agent in refused_set:
        reasons.append('last_turn_content_refusal' if refusal_kind == 'content_refusal' else 'last_turn_quota_refusal')

    snap = quota_snapshot if isinstance(quota_snapshot, dict) else {}
    providers = snap.get('providers') if isinstance(snap.get('providers'), dict) else {}
    pools = snap.get('pools') if snap.get('ok') is True and isinstance(snap.get('pools'), dict) else {}

    if agent == 'codex':
        prov = providers.get('codex') if isinstance(providers.get('codex'), dict) else {}
        pool_entry = pools.get('codex') if isinstance(pools.get('codex'), dict) else {}
        if prov.get('status') == 'rate_limited':
            reasons.append('provider_rate_limited')
        credits_state = _codex_credits_state(pool_entry)
        updated_at = pool_entry.get('updated_at')
        fresh = (pool_entry.get('available') is True
                 and pool_entry.get('stale') is not True
                 and type(updated_at) in (int, float) and math.isfinite(updated_at)
                 and -60 <= now - updated_at <= 600)
        weekly = _valid_window(pool_entry.get('weekly'), now) if fresh else None
        session = _valid_window(pool_entry.get('session'), now) if fresh else None
        if not fresh or weekly is None:
            reasons.append('codex_quota_unreadable')
        else:
            baseline_empty = (
                weekly['remaining_percent'] <= 0
                or (session is not None and session['remaining_percent'] <= 0)
            )
            if baseline_empty:
                if credits_state == 'exhausted':
                    reasons.append('codex_quota_and_credits_exhausted')
                elif credits_state != 'available':
                    reasons.append('codex_credits_unverified')
    elif agent == 'antigravity':
        prov = providers.get('antigravity') if isinstance(providers.get('antigravity'), dict) else {}
        if prov.get('status') == 'rate_limited':
            reasons.append('provider_rate_limited')
        pool_key = 'agy-claude' if str(route.get('model') or '').startswith('claude-') else 'agy-gemini'
        agy_info = assess_agy(snap, now=now).get(pool_key) or {}
        if agy_info.get('stage') == 'hard_handoff':
            reasons.append(pool_key.replace('-', '_') + '_weekly_exhausted')
        if agy_info.get('session_stage') == 'empty':
            reasons.append(pool_key.replace('-', '_') + '_session_exhausted')
        if agy_info.get('stage') == 'unknown':
            reasons.append(pool_key.replace('-', '_') + '_quota_unreadable')
    elif agent == 'claude':
        prov = providers.get('claude') if isinstance(providers.get('claude'), dict) else {}
        if prov.get('status') == 'rate_limited':
            reasons.append('provider_rate_limited')
        claude_info = _claude_weekly_from_sources(claude_reading, snap, now)
        rem = claude_info.get('remaining_percent')
        if claude_info.get('stage') == 'unknown' or rem is None:
            reasons.append('claude_quota_unreadable')
        elif rem <= 0:
            reasons.append('claude_quota_exhausted')

    return {
        'route': dict(route),
        'agent': agent,
        'eligible': not reasons,
        'reasons': reasons,
        'credits_state': credits_state,
    }


def select_coordinator_route(chain=None, *, holds=None, quota_snapshot=None, claude_reading=None,
                             refused_agents=(), refusal_kind: str | None = None, now: float | None = None) -> dict:
    """Select the first eligible step in the permanent coordinator fallback chain (#863).

    Order: 1st antigravity/gemini-4-neon/medium -> 2nd codex/gpt-6.3-astra/medium -> 3rd claude/claude-opus-5-6/medium.
    When `refused_agents` names a step in the tier, every step up to and including that step is marked unavailable
    for this handoff while keeping the full tier and step numbers intact (never returning earlier).
    """
    from om_roles_thin import COORDINATOR_DEFAULT_ROUTES

    now = time.time() if now is None else float(now)
    steps_in = tuple(COORDINATOR_DEFAULT_ROUTES if chain is None else chain)
    if isinstance(holds, dict) and holds.get('ok') is False:
        return {
            'ok': False,
            'code': 'pod_config_' + str(holds.get('code') or 'unreadable'),
            'selected': None,
            'step_index': None,
            'fallback': False,
            'steps': [],
            'skips': [],
            'claude_weekly_remaining': None,
        }

    claude_info = _claude_weekly_from_sources(claude_reading, quota_snapshot, now)
    claude_rem = claude_info.get('remaining_percent')
    if not isinstance(quota_snapshot, dict) or quota_snapshot.get('ok') is not True:
        return {
            'ok': False,
            'code': 'coordinator_quota_unreadable',
            'selected': None,
            'step_index': None,
            'fallback': False,
            'steps': [],
            'skips': [{'route': dict(r), 'reasons': ['quota_unreadable']} for r in steps_in],
            'claude_weekly_remaining': claude_rem,
        }
    evaluated: list[dict] = []
    skips: list[dict] = []
    refused_set = {str(a) for a in (refused_agents or ()) if a}
    refused_through_idx = (
        max(
            (idx for idx, route in enumerate(steps_in) if str(route.get('agent') or '') in refused_set),
            default=None,
        )
        if refusal_kind == 'content_refusal' else None
    )
    for idx, route in enumerate(steps_in):
        step = assess_coordinator_step(
            route,
            holds=holds,
            quota_snapshot=quota_snapshot,
            claude_reading=claude_reading,
            refused_agents=refused_agents,
            refusal_kind=refusal_kind,
            skip_prior_step=(refused_through_idx is not None and idx < refused_through_idx),
            now=now,
        )
        evaluated.append(step)
        if step['eligible']:
            return {
                'ok': True,
                'code': None,
                'selected': dict(step['route']),
                'step_index': idx + 1,
                'fallback': idx > 0,
                'steps': evaluated,
                'skips': skips,
                'claude_weekly_remaining': claude_rem,
            }
        skips.append({'route': dict(step['route']), 'reasons': list(step['reasons'])})

    return {
        'ok': False,
        'code': 'coordinator_no_eligible_route',
        'selected': None,
        'step_index': None,
        'fallback': False,
        'steps': evaluated,
        'skips': skips,
        'claude_weekly_remaining': claude_rem,
    }


MAX_COORDINATOR_FALLBACK_RECORDS = 32
COORDINATOR_FALLBACK_HOP_WINDOW_S = 6 * 3600
MAX_HANDOFF_HOP_OBJECTIVES = 128
MAX_HANDOFF_EVENTS_PER_OBJECTIVE = max(MAX_AUTO_HANDOFFS_PER_OBJECTIVE * 4, 8)
_MAX_FUTURE_SKEW_S = 300.0
_HANDOFF_OBJ_PART_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z')
_HANDOFF_REPO_PART_RE = re.compile(r'^[A-Za-z0-9_.-]{1,100}(?:/[A-Za-z0-9_.-]{1,100})?\Z')


def is_valid_handoff_key(key) -> bool:
    """Return True if `key` is a valid `repo::objective` or bare `objective` hop-accounting key."""
    if not isinstance(key, str) or not key or len(key) > 256:
        return False
    if '::' in key:
        repo, obj = key.split('::', 1)
        return bool(_HANDOFF_REPO_PART_RE.fullmatch(repo) and _HANDOFF_OBJ_PART_RE.fullmatch(obj))
    return bool(_HANDOFF_OBJ_PART_RE.fullmatch(key))


def _canonical_repo_key(repository: str) -> str:
    """Canonicalize Pod `owner/name` and repository-key spellings to one key (matching om_pod_reads.key)."""
    return re.sub(r'[^a-z0-9._-]', '-', repository.strip().lower().replace('/', '--'))


def canonicalize_handoff_key(key: str) -> str:
    """Normalize a validated `repo::objective` or bare `objective` key so equivalent repo spellings match."""
    clean = key.strip()
    if '::' in clean:
        repo, obj = clean.split('::', 1)
        return f'{_canonical_repo_key(repo)}::{obj}'
    return clean


def handoff_objective_key(objective_id: str, *, repository: str | None = None, worktree: str | None = None) -> str:
    """Return a canonical repository-qualified hop-accounting key `repo_key::objective`."""
    obj = str(objective_id or '').strip()
    repo = ''
    if isinstance(repository, str) and repository.strip():
        repo = _canonical_repo_key(repository)
    elif isinstance(worktree, str) and worktree.strip():
        parts = pathlib.Path(worktree.strip()).parts
        if 'worktrees' in parts:
            idx = parts.index('worktrees')
            if idx + 1 < len(parts) and parts[idx + 1]:
                repo = _canonical_repo_key(f'{c.OWNER}/{parts[idx + 1]}')
    return f'{repo}::{obj}' if repo else obj


def _safe_finite_float(val) -> float | None:
    if type(val) not in (int, float):
        return None
    num = float(val)
    return num if math.isfinite(num) else None


def handoff_event_key(item: dict) -> tuple[str, int, str]:
    src = str(item.get('source') or 'shared').strip()[:32]
    at_ms = int(round(float(item['at']) * 1000))
    term_h = str(item.get('terminal') or '').strip()[:64]
    return (src, at_ms, term_h)


def prune_handoff_events(entries, *, now: float, strict: bool = False) -> list[dict]:
    """Return deduplicated valid handoff events inside the rolling 6-hour per-objective window."""
    if not isinstance(entries, (list, tuple)):
        if strict:
            raise ValueError('Handoff events must be a list.')
        return []
    kept: list[dict] = []
    seen: set[tuple[str, int, str]] = set()
    for item in entries:
        if not isinstance(item, dict):
            if strict:
                raise ValueError('Handoff event must be an object.')
            continue
        if strict and not set(item).issubset({'at', 'source', 'terminal'}):
            raise ValueError('Handoff event contains unexpected keys.')
        at_num = _safe_finite_float(item.get('at'))
        if at_num is None or (strict and at_num < 0):
            if strict:
                raise ValueError('Handoff event has invalid timestamp.')
            continue
        src = item.get('source')
        if src is not None and (not isinstance(src, str) or (strict and (not src.strip() or len(src.strip()) > 32))):
            if strict:
                raise ValueError('Handoff event has invalid source.')
            src = None
        term_h = item.get('terminal')
        if term_h is not None and (not isinstance(term_h, str) or (strict and len(term_h.strip()) > 64)):
            if strict:
                raise ValueError('Handoff event has invalid terminal.')
            term_h = None
        age = now - at_num
        if -_MAX_FUTURE_SKEW_S <= age <= COORDINATOR_FALLBACK_HOP_WINDOW_S:
            ev: dict = {'at': at_num}
            if isinstance(src, str) and src.strip():
                ev['source'] = src.strip()[:32]
            if isinstance(term_h, str) and term_h.strip():
                ev['terminal'] = term_h.strip()[:64]
            key = handoff_event_key(ev)
            if key not in seen:
                seen.add(key)
                kept.append(ev)
    kept.sort(key=lambda e: e['at'])
    return kept[-MAX_HANDOFF_EVENTS_PER_OBJECTIVE:]


def _counts_as_handoff_hop(entry: dict) -> bool:
    """Return True when a sweep fallback record confirmed or ambiguously attempted prompt submission."""
    if not isinstance(entry, dict):
        return False
    if entry.get('ok') is True:
        return True
    return (
        entry.get('action') == 'prompt_unconfirmed'
        or entry.get('code') == 'coordinator_prompt_unconfirmed'
    )


def active_sweep_handoff_hops(snapshot, *, now: float) -> dict[str, list[dict]]:
    """Collect active (<6h) confirmed or ambiguous live-sweep handoff hops keyed by repository-qualified objective identity."""
    if not isinstance(snapshot, dict):
        return {}
    grouped: dict[str, list[dict]] = {}
    stored = snapshot.get('coordinator_handoff_hops')
    if isinstance(stored, dict):
        for obj_key, raw_events in stored.items():
            if isinstance(obj_key, str) and obj_key.strip():
                pruned = prune_handoff_events(raw_events, now=now)
                if pruned:
                    grouped.setdefault(canonicalize_handoff_key(obj_key), []).extend(pruned)
    for entry in snapshot.get('coordinator_fallbacks') or ():
        if not _counts_as_handoff_hop(entry):
            continue
        obj_id = entry.get('objective')
        at_num = _safe_finite_float(entry.get('at'))
        if not isinstance(obj_id, str) or not obj_id.strip() or at_num is None:
            continue
        hop_key = handoff_objective_key(
            obj_id.strip(),
            repository=entry.get('repository') if isinstance(entry.get('repository'), str) else None,
            worktree=entry.get('worktree') if isinstance(entry.get('worktree'), str) else None,
        )
        ev: dict = {'at': at_num, 'source': 'sweep'}
        term_h = entry.get('terminal')
        if isinstance(term_h, str) and term_h.strip():
            ev['terminal'] = term_h.strip()[:64]
        grouped.setdefault(hop_key, []).append(ev)
    result: dict[str, list[dict]] = {}
    for obj_key, raw_events in grouped.items():
        pruned = prune_handoff_events(raw_events, now=now)
        if pruned:
            result[obj_key] = pruned
    return result

_QUOTA_BANNER_PATTERNS = (
    re.compile(r"\byou(?:['\u2019]ve| have)\s+(?:hit|reached)\s+your\s+(?:usage|weekly|five[- ]?hour|5[- ]?hour|rate|spend|billing)\s+(?:limit|cap)\b", re.I),
    re.compile(r'\b(?:usage|weekly|five[- ]?hour|5[- ]?hour)\s+(?:limit|cap)\s+(?:reached|exceeded)\b', re.I),
    re.compile(r'\b(?:out of credits?|no credits? left|credits?\s+(?:exhausted|depleted|empty)|insufficient credits?)\b', re.I),
    re.compile(r'\b(?:insufficient[_ -]?quota|quota\s+(?:exceeded|exhausted|depleted)|out of quota)\b', re.I),
    re.compile(r'\b(?:http\s*429|status\s*429|too many requests|rate\s+limit\s+exceeded)\b', re.I),
)
# A composer prompt line (Codex `›`, generic `>`), empty or holding typed text such as a wake prompt (#1284).
# Banner shapes for latest_quota_banner (#1284): durable usage-limit wording only (no transient 429 or rate-limit
# text), an agy-only "quota limit reached", and a line that opens with a provider error marker, never agent prose
# (`•`, `⏺`) or tool output (`└`, `│`). Claude prints its limit in an indented `⎿` result line.
_LATEST_BANNER_PATTERNS = _QUOTA_BANNER_PATTERNS[:4]
_AGY_QUOTA_LIMIT_RE = re.compile(r'\bquota\s+limit\s+(?:reached|exceeded)\b', re.I)
# The menu Claude Code 2.1 shows at a reached limit (#1304). Option 3 costs money: OS only ever closes this menu.
CLAUDE_LIMIT_MENU_LINE = 'Stop and wait for limit to reset'
_CLAUDE_LIMIT_MENU = tuple(re.compile(row, re.I) for row in (
    r'What do you want to do\?', r'(?:❯ )?1\. Stop and wait for limit to reset',
    r'(?:❯ )?2\. Wait here, then continue automatically\b.*', r'(?:❯ )?3\. Switch to usage credits',
    r'enter to confirm · esc to cancel'))
_BANNER_MARKER_RE = re.compile(r'^(?:■|⚠\ufe0f?|✗|✘|⎿)?\s*')
_BANNER_MAX_LEAD = 12
_PROSE_LEADS = frozenset('•⏺└│├›>-*#`"\'')
_COMPOSER_PROMPT_RE = re.compile(r'^(?:›|>)(?:\s.*)?$')
# A provider error marker at column 0 (Codex `■`): only such a banner may continue on unindented wrap lines.
_WRAPPED_BANNER_MARKER_RE = re.compile(r'^(?:■|⚠\ufe0f?|✗|✘)\s')
_RESUME_PROMPT_MARKERS = (
    'prior provider quota refusal:',
    'prior provider quota handoff',
    'prior provider content refusal',
    'prior provider content handoff',
    'permanent coordinator fallback chain',
    'pod resume --objective',
    'resume open objective ',
    'no owner card).',
)


def extract_quota_banner(preview, *, patterns=_QUOTA_BANNER_PATTERNS) -> str | None:
    """Return a provider usage-limit / out-of-credits banner line from a terminal preview, or None.

    Uses dedicated provider banner patterns (never matching bare '429' or generic quota discussion)
    and ignores OS's own continuation/resume prompt lines — including PTY-wrapped continuations —
    so a resumed coordinator never self-triggers.
    """
    if not isinstance(preview, str) or not preview.strip():
        return None
    raw_lines = preview.splitlines()[-40:]
    filtered = []
    in_wrapped_route = False
    for raw_line in raw_lines:
        cleaned = _clean_text(raw_line, limit=240)
        if not cleaned:
            in_wrapped_route = False
            continue
        low = cleaned.lower()
        if in_wrapped_route:
            if 'no owner card)' in low:
                in_wrapped_route = False
                continue
            if (low.startswith('previous step:') or low.startswith('first run:')
                    or low.startswith('read /usr/local/lib/')):
                in_wrapped_route = False
                continue
            continue
        if any(marker in low for marker in _RESUME_PROMPT_MARKERS):
            if (('route:' in low or 'permanent coordinator fallback chain' in low
                 or 'prior provider quota' in low or 'prior provider content' in low)
                    and 'no owner card)' not in low):
                in_wrapped_route = True
            continue
        filtered.append(cleaned)
    for cleaned in reversed(filtered[-20:]):
        if any(pattern.search(cleaned) is not None for pattern in patterns):
            return cleaned
    return None


_ANSI_ESCAPE_RE = re.compile(r'\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))')


def claude_limit_menu(screen) -> bool:
    """Whether a rendered screen ends in exactly Claude's limit menu. Another option or any later line: no."""
    rows = [' '.join(row.split()) for row in str(screen or '').splitlines() if row.strip()][-len(_CLAUDE_LIMIT_MENU):]
    return len(rows) == len(_CLAUDE_LIMIT_MENU) and all(map(re.Pattern.fullmatch, _CLAUDE_LIMIT_MENU, rows))


def claude_has_quota(assessed) -> bool:
    """The weekly limit was read and has something left, and no running five-hour period is used up.

    Claude names no five-hour period when none runs, as right after a reset. A malformed one voids the whole reading."""
    return (assessed or {}).get('stage') == 'healthy' and assessed.get('session_remaining_percent') != 0


def latest_quota_banner(preview, *, agent: str | None = None) -> str | None:
    """Return a provider usage-limit banner only when it is the pane's latest provider output (#1284).

    Below the banner only footer chrome and one composer prompt may follow; the composer may hold
    typed text (a wake prompt typed into the dead pane does not make it active). Any other output
    below the banner, or a banner inside quoted, fenced or OS resume-prompt text, returns None.
    """
    if not isinstance(preview, str) or not preview.strip():
        return None
    patterns = _LATEST_BANNER_PATTERNS + ((_AGY_QUOTA_LIMIT_RE,) if agent == 'antigravity' else ())
    raw_lines, skip_mask, _ = _strip_screen_and_mask(preview)
    idx = len(raw_lines) - 1
    while idx >= 0 and _is_codex_post_prompt_chrome(raw_lines[idx]):
        idx -= 1
    top = idx
    while top >= 0 and top > idx - 12 and raw_lines[top].startswith('  '):
        top -= 1
    if top >= 0 and not skip_mask[top] and _COMPOSER_PROMPT_RE.fullmatch(raw_lines[top]) is not None:
        idx = top - 1
    while idx >= 0 and _is_codex_pre_prompt_chrome(raw_lines[idx]):
        idx -= 1
    # The banner line itself, or the banner followed by at most three wrap lines. Codex hard-wraps its
    # `■` error line at column 0 (#1286), so an unindented wrap counts only below such a marked banner.
    wrapped = False
    for k in range(idx, max(idx - 4, -1), -1):
        if skip_mask[k]:
            return None
        line = raw_lines[k]
        if (agent == 'antigravity' and not wrapped
                and _AGY_INDIVIDUAL_QUOTA_BANNER.search(line.strip()) is not None):
            return _clean_text(line, limit=240) or None
        indented = line.startswith(' ')
        if (not indented or (agent == 'claude' and line.lstrip().startswith('⎿'))) and line.lstrip()[:1] not in _PROSE_LEADS:
            content = _BANNER_MARKER_RE.sub('', line.lstrip(), count=1)
            if any((m := pattern.search(content)) is not None and m.start() <= _BANNER_MAX_LEAD for pattern in patterns):
                if wrapped and _WRAPPED_BANNER_MARKER_RE.match(line) is None:
                    return None
                return _clean_text(line, limit=240) or None
        if not indented:
            # Review a1 advisory: only Codex hard-wraps this way, never across a blank line, at most twice.
            if (agent != 'codex' or not line.strip() or k <= idx - 2
                    or line.lstrip()[:1] in _PROSE_LEADS or _WRAPPED_BANNER_MARKER_RE.match(line) is not None):
                return None
            wrapped = True
    return None


_FENCE_OPEN_RE = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')
_FENCE_CLOSE_RE = re.compile(r'^ {0,3}(`{3,}|~{3,})$')


def _is_codex_post_prompt_chrome(raw_line: str) -> bool:
    if not raw_line.strip():
        return True
    return any(
        pattern.fullmatch(raw_line) is not None
        for pattern in (
            _CODEX_DIVIDER_RE,
            _CODEX_SHORTCUTS_RE,
            _CODEX_CONTEXT_FOOTER_RE,
            _CODEX_MODEL_FOOTER_RE,
            _CODEX_BG_TERMINALS_RE,
        )
    )


def _is_codex_pre_prompt_chrome(raw_line: str) -> bool:
    if not raw_line.strip():
        return True
    return (
        _CODEX_DIVIDER_RE.fullmatch(raw_line) is not None
        or _CODEX_BG_TERMINALS_RE.fullmatch(raw_line) is not None
    )


_ANTIGRAVITY_REFUSAL_SHAPE_RE = re.compile(
    r'(?:^content_refusal:antigravity:[a-z0-9_.-]+$'
    r'|\b(?:blocked by safety|safety filter|safety policy|safety settings|'
    r'harmful content|prohibited content|content policy|policy violation|'
    r'cybersecurity risk|request was blocked|response was blocked|flagged for possible|'
    r'PROHIBITED_CONTENT|RECITATION|BLOCKLIST|SPII)\b'
    r'|finishReason\s*[:=]\s*["\']?(?:SAFETY|PROHIBITED_CONTENT|BLOCKLIST|SPII|RECITATION)\b'
    r"|This content can['\u2019]t be shown"
    r"|\b(?:cannot|can['\u2019]t)\s+(?:assist with|help with|comply|fulfill this request)\b"
    r'|\bunable to fulfill this request\b)',
    re.I,
)


def _strip_screen_and_mask(preview: str) -> tuple[list[str], list[bool], list[bool]]:
    """Strip ANSI escapes and mark fenced-code, triple-quoted, and OS resume-prompt lines."""
    all_lines = preview.splitlines()
    if len(all_lines) > 4096:
        all_lines = all_lines[-4096:]
    raw_lines = [
        ''.join(
            ch if ch.isprintable() else ' '
            for ch in _ANSI_ESCAPE_RE.sub('', line).expandtabs(4)
        ).rstrip()
        for line in all_lines
    ]
    in_wrapped_route = False
    fence_char: str | None = None
    fence_len = 0
    triple_quote: str | None = None
    skip_mask = [False] * len(raw_lines)
    resume_mask = [False] * len(raw_lines)
    for idx, raw_line in enumerate(raw_lines):
        cleaned = raw_line.strip()
        if not cleaned:
            in_wrapped_route = False
            if fence_char is not None or triple_quote is not None:
                skip_mask[idx] = True
            continue
        if fence_char is not None:
            skip_mask[idx] = True
            close_match = _FENCE_CLOSE_RE.match(raw_line)
            if close_match is not None:
                close_delim = close_match.group(1)
                if close_delim[0] == fence_char and len(close_delim) >= fence_len:
                    fence_char = None
                    fence_len = 0
            continue
        if triple_quote is not None:
            skip_mask[idx] = True
            if cleaned.count(triple_quote) % 2 == 1:
                triple_quote = None
            continue
        fence_match = _FENCE_OPEN_RE.match(raw_line)
        if fence_match is not None:
            delim, info = fence_match.group(1), fence_match.group(2)
            if delim[0] == '~' or '`' not in info:
                fence_char = delim[0]
                fence_len = len(delim)
                skip_mask[idx] = True
                continue
        for tq in ('"""', "'''"):
            if cleaned.count(tq) % 2 == 1:
                triple_quote = tq
                skip_mask[idx] = True
                break
        if skip_mask[idx]:
            continue
        low = cleaned.lower()
        if in_wrapped_route:
            skip_mask[idx] = True
            resume_mask[idx] = True
            if 'no owner card)' in low or (
                low.startswith('previous step:') or low.startswith('first run:')
                or low.startswith('read /usr/local/lib/')
            ):
                in_wrapped_route = False
            continue
        if any(marker in low for marker in _RESUME_PROMPT_MARKERS):
            skip_mask[idx] = True
            resume_mask[idx] = True
            if (('route:' in low or 'permanent coordinator fallback chain' in low
                 or 'prior provider quota' in low or 'prior provider content' in low)
                    and 'no owner card)' not in low):
                in_wrapped_route = True
    return raw_lines, skip_mask, resume_mask


def _redacted_bounded(value, limit: int) -> str:
    import om_redact

    if not isinstance(value, str):
        return ''
    cleaned, _ = om_redact.sanitize(value)
    collapsed = ' '.join(cleaned.split()).strip()
    return collapsed[:limit]


def build_unclassified_antigravity_refusal_finding(
    *,
    objective: str,
    worktree: str,
    run_id: str | None,
    terminal: dict,
    route: dict | None,
    screen_text: str | None = None,
    preview: str | None = None,
    refusal_reason: str | None = None,
    pane: dict | None = None,
    now: float | None = None,
) -> dict | None:
    """Capture a bounded, redacted finding for an unclassified Antigravity/Neon refusal-shaped stop.

    Observation only: never enables auto-continue (`classify_coordinator_refusal` stays None for antigravity).
    """
    import om_redact

    def _extract_known_refusal_pattern(line: str) -> str | None:
        compact = ' '.join(line.split()).strip()
        if not compact or len(compact) > 1024:
            return None
        if _GENERIC_ERROR_EXCLUSION_RE.search(compact) is not None:
            return None
        if is_quota_refusal(compact):
            return None
        spans: list[str] = []
        seen: set[str] = set()
        for match in _ANTIGRAVITY_REFUSAL_SHAPE_RE.finditer(compact):
            token = ' '.join(match.group(0).split()).strip()
            norm = token.lower()
            if token and norm not in seen:
                seen.add(norm)
                spans.append(token)
        if not spans:
            return None
        return '; '.join(spans)

    matched_source = None
    excerpt = None
    if isinstance(refusal_reason, str) and refusal_reason.strip():
        extracted = _extract_known_refusal_pattern(refusal_reason)
        if extracted:
            matched_source = 'pod_refusal'
            excerpt = extracted
    if matched_source is None:
        for source_name, text in (('screen', screen_text), ('preview', preview)):
            if not isinstance(text, str) or not text.strip():
                continue
            raw_lines, skip_mask, _ = _strip_screen_and_mask(text)
            tail = [
                raw_lines[i].strip()
                for i in range(len(raw_lines))
                if not skip_mask[i] and raw_lines[i].strip()
            ][-16:]
            for line in reversed(tail):
                extracted = _extract_known_refusal_pattern(line)
                if extracted:
                    matched_source = source_name
                    excerpt = extracted
                    break
            if matched_source is not None:
                break

    if matched_source is None or not excerpt:
        return None

    ts = round(float(time.time() if now is None else now), 3)
    term = terminal if isinstance(terminal, dict) else {}
    handle = term.get('handle') if isinstance(term.get('handle'), str) else ''
    clean_route = None
    model = None
    if isinstance(route, dict):
        clean_route = {
            k: _redacted_bounded(route[k], 64)
            for k in ('agent', 'model', 'effort')
            if isinstance(route.get(k), str) and route[k].strip()
        } or None
        if clean_route:
            model = clean_route.get('model')

    rollout_meta = None
    for src in (pane if isinstance(pane, dict) else {}, term):
        for key in ('rollout', 'session', 'sessionMeta', 'metadata'):
            val = src.get(key)
            if isinstance(val, dict):
                rollout_meta = {
                    'source_key': key,
                    'keys': sorted(str(k)[:48] for k in val.keys())[:24],
                }
                break
        if rollout_meta is not None:
            break

    finding = {
        'observed_at': ts,
        'last_seen_at': ts,
        'observations': 1,
        'objective': _redacted_bounded(objective, 128),
        'worktree': _redacted_bounded(worktree, 256),
        'run': _redacted_bounded(run_id, 96) if isinstance(run_id, str) and run_id.strip() else None,
        'terminal': _redacted_bounded(handle, 96),
        'agent': 'antigravity',
        'model': model,
        'route': clean_route,
        'matched_source': matched_source,
        'banner_excerpt': _redacted_bounded(excerpt, 600),
        'session_metadata': {
            'terminal_agent_identity': (
                _redacted_bounded(term['agentIdentity'], 64)
                if isinstance(term.get('agentIdentity'), str) and term['agentIdentity'].strip() else None
            ),
            'orca_session_id': (
                _redacted_bounded(term['orcaSessionId'], 96)
                if isinstance(term.get('orcaSessionId'), str) and term['orcaSessionId'].strip() else None
            ),
            'agent_session_id': (
                _redacted_bounded(term['agentSessionId'], 96)
                if isinstance(term.get('agentSessionId'), str) and term['agentSessionId'].strip() else None
            ),
            'has_screen_text': isinstance(screen_text, str) and bool(screen_text.strip()),
            'screen_line_count': len(screen_text.splitlines()) if isinstance(screen_text, str) else 0,
            'preview_line_count': len(preview.splitlines()) if isinstance(preview, str) else 0,
            'terminal_keys': sorted(k for k in term.keys() if isinstance(k, str) and len(k) <= 48)[:32],
            'rollout_shape': rollout_meta,
        },
    }
    return om_redact.scrub_json(finding)


def extract_content_refusal_banner(preview, *, agent: str | None = None,
                                   require_idle_prompt: bool = True) -> str | None:
    """Return a verified provider content-refusal banner only when it is the pane's latest provider output.

    Enforces current-evidence rules:
    - Provider must match a verified pattern in `_CONTENT_REFUSAL_BANNER_PATTERNS` (unverified Claude/Gemini
      wording is unsupported and returns None).
    - Banner line must appear unindented at column 0, outside fenced code blocks and OS resume prompts,
      followed by its verified provider detail block and only idle TUI chrome afterward (when
      `require_idle_prompt=False`, a worker pane cut mid tool call may omit the trailing `›` prompt line
      while still requiring the verified banner block to be the latest output on screen).
    - Quoted, wrapped, stale, or mismatched-provider text returns None.
    """
    if not isinstance(preview, str) or not preview.strip():
        return None
    norm_agent = str(agent).strip().lower() if isinstance(agent, str) and agent.strip() else None
    patterns = tuple(
        (prov, pat) for prov, pat in _CONTENT_REFUSAL_BANNER_PATTERNS
        if norm_agent is None or prov == norm_agent
    )
    if not patterns:
        return None

    raw_lines, skip_mask, resume_mask = _strip_screen_and_mask(preview)

    # Find the trailing Codex idle prompt + footer chrome at the end of the pane.
    # Model/context footer rows are ONLY valid below the `›` idle composer prompt (or directly below a
    # mid-tool-call refusal banner when `require_idle_prompt=False`); arbitrary text below the banner rejects detection.
    cursor = len(raw_lines) - 1
    while cursor >= 0 and _is_codex_post_prompt_chrome(raw_lines[cursor]):
        cursor -= 1
    if cursor < 0:
        return None
    if _CODEX_IDLE_PROMPT_RE.fullmatch(raw_lines[cursor]) is not None:
        last_output_idx = cursor - 1
    elif not require_idle_prompt:
        last_output_idx = cursor
    else:
        return None
    while last_output_idx >= 0 and _is_codex_pre_prompt_chrome(raw_lines[last_output_idx]):
        last_output_idx -= 1
    if last_output_idx < 0:
        return None

    # Walk up through at most 6 indented Codex detail/link lines to reach the column-0 banner header.
    header_idx = last_output_idx
    detail_lines: list[str] = []
    while header_idx > 0 and len(detail_lines) < 6 and raw_lines[header_idx].startswith('  '):
        if skip_mask[header_idx]:
            return None
        detail_lines.append(raw_lines[header_idx][2:].strip())
        header_idx -= 1
    detail_lines.reverse()

    if skip_mask[header_idx]:
        return None
    header_raw = raw_lines[header_idx]
    if not header_raw or header_raw[0].isspace():
        return None
    matched_provider = next(
        (prov for prov, pat in patterns if pat.fullmatch(header_raw) is not None),
        None,
    )
    if matched_provider != 'codex':
        return None
    if not detail_lines:
        return None

    # Tie detection to start-of-screen, an OS resume prompt, or identifiable Codex UI framing above the banner;
    # reject arbitrary prose / echo introductions (e.g. "The prior refusal text was:") and quoted/fenced blocks.
    prev_idx = header_idx - 1
    while prev_idx >= 0 and not raw_lines[prev_idx].strip():
        prev_idx -= 1
    if prev_idx >= 0:
        if skip_mask[prev_idx]:
            if not resume_mask[prev_idx]:
                return None
        else:
            prev_stripped = raw_lines[prev_idx].strip()
            if (prev_stripped.startswith('>')
                    or prev_stripped.count('"') % 2 == 1
                    or prev_stripped.count('`') % 2 == 1
                    or prev_stripped.endswith(_CODEX_ECHO_INTRO_ENDINGS)
                    or _CODEX_PRE_BANNER_UI_RE.match(prev_stripped) is None):
                return None

    # Separate verified trailing link lines from the verified cybersecurity notice sentence(s).
    prose_lines: list[str] = []
    seen_link = False
    for dline in detail_lines:
        if any(lpat.fullmatch(dline) is not None for lpat in _CODEX_CONTENT_REFUSAL_LINK_PATTERNS):
            seen_link = True
            continue
        if seen_link:
            return None
        prose_lines.append(dline)
    if not prose_lines:
        return None
    prose = ' '.join(prose_lines).strip()
    if _CODEX_CONTENT_REFUSAL_DETAIL_RE.fullmatch(prose) is None:
        return None

    summary = _clean_text(f'{header_raw}: {prose}', limit=240)
    return summary or None


def extract_codex_screen_session_id(screen_text) -> str | None:
    """Extract the Codex session UUID from the rendered screen's footer row via om_roles_thin.codex_footer."""
    if not isinstance(screen_text, str) or not screen_text.strip():
        return None
    from om_roles_thin import codex_footer

    clean_lines = [_ANSI_ESCAPE_RE.sub('', line) for line in screen_text.splitlines()[-100:]]
    _, session_id = codex_footer(clean_lines)
    if isinstance(session_id, str) and _CODEX_SESSION_UUID_RE.fullmatch(session_id.lower()):
        return session_id.lower()
    return None


def _codex_rollout_roots(home=None) -> tuple[pathlib.Path, ...]:
    base = pathlib.Path(c.HOME if home is None else home)
    return (
        base / '.config/orca/codex-runtime-home/home/sessions',
        base / '.local/state/codex/sessions',
    )


def read_codex_rollout_latest_turn(session_id: str, *, worktree=None, rollout_roots=None) -> dict:
    """Read-only verification of a Codex session rollout's latest turn (no new store).

    Returns:
      - {'status': 'cyber_policy', 'session_id', 'turn_id', 'error_code', 'message', 'size', 'mtime_ns'}
      - {'status': 'not_refusal', 'session_id', 'turn_id'}
      - {'status': 'unproved', 'reason'}
    """
    if not isinstance(session_id, str) or not _CODEX_SESSION_UUID_RE.fullmatch(session_id.strip().lower()):
        return {'status': 'unproved', 'reason': 'invalid_session_id'}
    norm_session = session_id.strip().lower()
    roots = tuple(pathlib.Path(r) for r in rollout_roots) if rollout_roots is not None else _codex_rollout_roots()
    matches: list[tuple[tuple[int, int], pathlib.Path]] = []
    seen_ids: set[tuple[int, int]] = set()
    for root in roots:
        if not root.exists() or not root.is_dir() or root.is_symlink():
            continue
        try:
            candidates = list(root.rglob(f'rollout-*-{norm_session}.jsonl'))
        except OSError:
            continue
        for cand in candidates:
            m = _CODEX_ROLLOUT_NAME_RE.fullmatch(cand.name)
            if m is None or m.group(1) != norm_session or cand.is_symlink():
                continue
            try:
                st = cand.stat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            key = (st.st_dev, st.st_ino)
            if key not in seen_ids:
                seen_ids.add(key)
                matches.append((key, cand))
    if not matches:
        return {'status': 'unproved', 'reason': 'rollout_missing'}
    if len(matches) > 1:
        return {'status': 'unproved', 'reason': 'rollout_ambiguous'}

    rollout_path = matches[0][1]
    try:
        fd = os.open(str(rollout_path), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return {'status': 'unproved', 'reason': 'rollout_unreadable'}
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            return {'status': 'unproved', 'reason': 'rollout_empty'}
        head_bytes = os.pread(fd, min(65536, st.st_size), 0)
        first_line_raw = head_bytes.split(b'\n', 1)[0].strip()
        if not first_line_raw:
            return {'status': 'unproved', 'reason': 'rollout_meta_missing'}
        meta = json.loads(first_line_raw.decode('utf-8'))
        meta_payload = meta.get('payload') if isinstance(meta, dict) else None
        if (not isinstance(meta, dict) or meta.get('type') != 'session_meta'
                or not isinstance(meta_payload, dict)):
            return {'status': 'unproved', 'reason': 'rollout_meta_invalid'}
        meta_id = meta_payload.get('id') or meta_payload.get('session_id')
        if not isinstance(meta_id, str) or meta_id.strip().lower() != norm_session:
            return {'status': 'unproved', 'reason': 'rollout_session_mismatch'}
        if worktree is not None:
            meta_cwd = meta_payload.get('cwd')
            if not isinstance(meta_cwd, str) or not meta_cwd.strip():
                return {'status': 'unproved', 'reason': 'rollout_worktree_missing'}
            if str(pathlib.Path(meta_cwd.strip())) != str(pathlib.Path(worktree)):
                return {'status': 'unproved', 'reason': 'rollout_worktree_mismatch'}

        tail_len = min(65536, st.st_size)
        tail_offset = st.st_size - tail_len
        tail_bytes = os.pread(fd, tail_len, tail_offset)
        st_after = os.fstat(fd)
        if (st_after.st_size, st_after.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
            return {'status': 'unproved', 'reason': 'rollout_changed_during_read'}
        stripped_tail = tail_bytes.rstrip(b'\r\n ')
        if not stripped_tail:
            return {'status': 'unproved', 'reason': 'rollout_tail_empty'}
        if tail_offset > 0 and b'\n' not in stripped_tail:
            return {'status': 'unproved', 'reason': 'rollout_tail_line_too_large'}
        last_line_raw = stripped_tail.rsplit(b'\n', 1)[-1].strip()
        last_obj = json.loads(last_line_raw.decode('utf-8'))
    except (OSError, UnicodeDecodeError, ValueError):
        return {'status': 'unproved', 'reason': 'rollout_corrupt'}
    finally:
        os.close(fd)

    if not isinstance(last_obj, dict):
        return {'status': 'unproved', 'reason': 'rollout_tail_invalid'}
    payload = last_obj.get('payload')
    if (last_obj.get('type') != 'event_msg'
            or not isinstance(payload, dict)
            or payload.get('type') != 'task_complete'
            or 'last_agent_message' not in payload):
        return {'status': 'unproved', 'reason': 'rollout_turn_incomplete'}
    turn_id = payload.get('turn_id')
    if not isinstance(turn_id, str) or not turn_id.strip():
        return {'status': 'unproved', 'reason': 'rollout_turn_id_missing'}
    err = payload.get('error')
    if payload['last_agent_message'] is None and isinstance(err, dict):
        err_code = err.get('codex_error_info')
        if isinstance(err_code, str) and err_code in _CODEX_CONTENT_REFUSAL_ERROR_CODES:
            return {
                'status': 'cyber_policy',
                'session_id': norm_session,
                'turn_id': turn_id.strip(),
                'error_code': err_code,
                'message': _clean_text(str(err.get('message') or ''), limit=240),
                'size': st.st_size,
                'mtime_ns': st.st_mtime_ns,
            }
    if err is None or (isinstance(err, dict) and err.get('codex_error_info') not in _CODEX_CONTENT_REFUSAL_ERROR_CODES):
        return {
            'status': 'not_refusal',
            'session_id': norm_session,
            'turn_id': turn_id.strip(),
        }
    return {'status': 'unproved', 'reason': 'rollout_error_invalid'}


def verify_coordinator_content_refusal(agent: str | None, *, screen_text=None, worktree=None,
                                       rollout_roots=None) -> dict:
    """Verify a live coordinator content refusal using BOTH rendered screen AND Codex rollout proof.

    Returns:
      - {'status': 'none'} (checked screen lacks refusal banner, OR rollout proves latest completed turn was not cyber_policy)
      - {'status': 'confirmed', 'trigger': 'pane_content_refusal', 'reason': str,
         'session_id': str, 'turn_id': str, 'size': int, 'mtime_ns': int}
      - {'status': 'unproved', 'reason': str, ...}
        (rendered screen missing/rejected OR verified banner lacks valid rollout proof -> typed hold)
    """
    norm_agent = str(agent).strip().lower() if isinstance(agent, str) and agent.strip() else None
    if not norm_agent or not has_content_refusal_banners(norm_agent):
        return {'status': 'none'}
    if not isinstance(screen_text, str):
        return {'status': 'unproved', 'reason': 'screen_unreadable'}
    banner = extract_content_refusal_banner(screen_text, agent=norm_agent)
    if banner is None:
        return {'status': 'none'}
    if norm_agent == 'codex':
        session_id = extract_codex_screen_session_id(screen_text)
        if not session_id:
            return {'status': 'unproved', 'reason': 'footer_session_id_missing', 'banner': banner}
        rollout = read_codex_rollout_latest_turn(session_id, worktree=worktree, rollout_roots=rollout_roots)
        if rollout.get('status') == 'cyber_policy':
            return {
                'status': 'confirmed',
                'trigger': 'pane_content_refusal',
                'reason': banner,
                'session_id': rollout['session_id'],
                'turn_id': rollout['turn_id'],
                'size': rollout['size'],
                'mtime_ns': rollout['mtime_ns'],
            }
        if rollout.get('status') == 'not_refusal':
            return {'status': 'none'}
        return {'status': 'unproved', 'reason': str(rollout.get('reason') or 'rollout_unproved'), 'banner': banner}
    return {'status': 'unproved', 'reason': 'unsupported_provider', 'banner': banner}


def codex_quota_exhausted_reason(quota_snapshot, *, now: float | None = None) -> str | None:
    """Return a quota-exhaustion reason when a fresh Codex reading shows 0% with no credits (or rate-limited)."""
    now = time.time() if now is None else float(now)
    snap = quota_snapshot if isinstance(quota_snapshot, dict) else {}
    if snap.get('ok') is not True:
        return None
    providers = snap.get('providers') if isinstance(snap.get('providers'), dict) else {}
    pools = snap.get('pools') if isinstance(snap.get('pools'), dict) else {}
    prov = providers.get('codex') if isinstance(providers.get('codex'), dict) else {}
    pool_entry = pools.get('codex') if isinstance(pools.get('codex'), dict) else {}
    updated_at = pool_entry.get('updated_at')
    fresh = (
        pool_entry.get('available') is True
        and pool_entry.get('stale') is not True
        and type(updated_at) in (int, float) and math.isfinite(updated_at)
        and -60 <= now - updated_at <= 600
    )
    if not fresh:
        return None
    if prov.get('status') == 'rate_limited':
        return 'codex provider rate limited'
    weekly = _valid_window(pool_entry.get('weekly'), now)
    session = _valid_window(pool_entry.get('session'), now)
    if weekly is None:
        return None
    baseline_empty = (
        weekly['remaining_percent'] <= 0
        or (session is not None and session['remaining_percent'] <= 0)
    )
    if baseline_empty and _codex_credits_state(pool_entry) == 'exhausted':
        return 'codex quota and credits exhausted'
    return None


def detect_coordinator_quota_exhaustion(agent: str | None, *, preview=None, screen_text=None, quota_snapshot=None,
                                        refusal_reason=None, model: str | None = None,
                                        now: float | None = None) -> tuple[str, str] | None:
    """Detect whether an idle coordinator pane is in provider usage-limit or out-of-credits state (#915)."""
    patterns = _QUOTA_BANNER_PATTERNS
    if agent == 'antigravity':
        patterns = (_AGY_INDIVIDUAL_QUOTA_BANNER, *patterns)
    banner = extract_quota_banner(preview, patterns=patterns)
    if banner is None and agent == 'antigravity':
        # The preview may show only the survey while the rendered frame still shows the quota error.
        banner = extract_quota_banner(screen_text, patterns=(_AGY_INDIVIDUAL_QUOTA_BANNER,))
    if banner is not None:
        return 'pane_banner', banner
    if isinstance(refusal_reason, str) and refusal_reason.strip():
        cleaned = _clean_text(refusal_reason, limit=240)
        if cleaned and is_quota_refusal(cleaned):
            return 'recorded_refusal', cleaned
    if agent == 'codex':
        codex_reason = codex_quota_exhausted_reason(quota_snapshot, now=now)
        if codex_reason is not None:
            return 'codex_quota_exhausted', codex_reason
    elif agent == 'antigravity':
        pool_key = 'agy-claude' if str(model or '').startswith('claude-') else 'agy-gemini'
        agy_info = assess_agy(quota_snapshot, now=now).get(pool_key) or {}
        if agy_info.get('stage') == 'hard_handoff' or agy_info.get('session_stage') == 'empty':
            return 'agy_quota_exhausted', f'{pool_key} quota exhausted'
    return None


def sweep_coordinator_quota_fallbacks(admin, records, *, quota_snapshot=None, claude_reading=None,
                                      pod_config_reader=None, objectives_reader=None,
                                      panes_reader=None, resumer=None,
                                      shared_handoff_reader=None,
                                      unclassified_refusal_observer=None,
                                      candidates_reader=None, woken=(),
                                      now: float | None = None) -> dict:
    """Automatically resume quota-exhausted or content-refused idle coordinators on the next #863 step (#915, #1086).

    `woken` names the tabs that Watch freed from Claude's limit menu; an old limit line there is no reason to move the seat.

    `candidates_reader` reads all seats at once from shared lists: [(worktree, run)] -> panes or an Exception for
    each. It only finds candidates; `panes_reader` reads a seat again before anything is done to it (#1293).
    """
    now = time.time() if now is None else float(now)
    summary: dict = {
        'checked': 0,
        'triggered': 0,
        'resumed': [],
        'skipped': [],
        'errors': [],
    }
    if not callable(objectives_reader) or not callable(panes_reader) or not callable(resumer):
        return summary

    try:
        snapshot = objectives_reader()
    except Exception as exc:
        summary['errors'].append({'code': 'objectives_unreadable', 'error': type(exc).__name__})
        return summary
    if not isinstance(snapshot, dict):
        return summary
    objectives = snapshot.get('objectives') if isinstance(snapshot.get('objectives'), list) else []
    refusals = snapshot.get('coordinator_refusals') if isinstance(snapshot.get('coordinator_refusals'), list) else []

    rec_snap = _read_records_snapshot(records)
    existing = list(rec_snap.get('coordinator_fallbacks') or ())
    attempted_pairs = {
        (
            handoff_objective_key(
                entry['objective'],
                repository=entry.get('repository') if isinstance(entry.get('repository'), str) else None,
                worktree=entry.get('worktree') if isinstance(entry.get('worktree'), str) else None,
            ),
            entry.get('prior_terminal'),
        )
        for entry in existing
        if isinstance(entry, dict) and entry.get('objective') and entry.get('prior_terminal')
    }
    sweep_active_hops = active_sweep_handoff_hops(rec_snap, now=now)
    sweep_active_buckets: set[str] = set(sweep_active_hops)
    recent_keys: dict[str, set[tuple[str, int, str]]] = {
        obj_key: {handoff_event_key(ev) for ev in events}
        for obj_key, events in sweep_active_hops.items()
    }
    if callable(shared_handoff_reader):
        try:
            shared_history = shared_handoff_reader()
        except Exception as exc:
            summary['errors'].append({
                'code': 'handoff_history_unreadable',
                'error': type(exc).__name__,
                'detail': str(exc),
            })
            return summary
        if not isinstance(shared_history, dict):
            summary['errors'].append({'code': 'handoff_history_unreadable', 'error': 'invalid_type'})
            return summary
        for obj_key, raw_events in shared_history.items():
            if not is_valid_handoff_key(obj_key):
                summary['errors'].append({'code': 'handoff_history_unreadable', 'error': 'invalid_objective_key'})
                return summary
            try:
                pruned = prune_handoff_events(raw_events, now=now, strict=True)
            except ValueError as exc:
                summary['errors'].append({'code': 'handoff_history_unreadable', 'error': 'ValueError', 'detail': str(exc)})
                return summary
            for ev in pruned:
                recent_keys.setdefault(canonicalize_handoff_key(obj_key), set()).add(handoff_event_key(ev))
    recent_hops: dict[str, int] = {obj_key: len(keys) for obj_key, keys in recent_keys.items()}

    def _record_fallback(entry: dict) -> None:
        def _mutate(data):
            hops = active_sweep_handoff_hops(data, now=now)
            history = list(data.get('coordinator_fallbacks') or ())
            history.append(entry)
            data['coordinator_fallbacks'] = history[-MAX_COORDINATOR_FALLBACK_RECORDS:]
            if _counts_as_handoff_hop(entry) and isinstance(entry.get('objective'), str) and entry['objective'].strip():
                hop_k = handoff_objective_key(
                    entry['objective'].strip(),
                    repository=entry.get('repository') if isinstance(entry.get('repository'), str) else None,
                    worktree=entry.get('worktree') if isinstance(entry.get('worktree'), str) else None,
                )
                ev: dict = {'at': float(entry['at']), 'source': 'sweep'}
                term_h = entry.get('terminal')
                if isinstance(term_h, str) and term_h.strip():
                    ev['terminal'] = term_h.strip()[:64]
                hops[hop_k] = prune_handoff_events([*(hops.get(hop_k) or ()), ev], now=now)
            if hops:
                data['coordinator_handoff_hops'] = hops
            else:
                data.pop('coordinator_handoff_hops', None)

        _update_paused_providers(records, _mutate)

    def _reserve_sweep_hop(hop_k: str, terminal_handle: str | None) -> None:
        ev: dict = {'at': float(now), 'source': 'sweep'}
        if isinstance(terminal_handle, str) and terminal_handle.strip():
            ev['terminal'] = terminal_handle.strip()[:64]

        def _mutate(data):
            hops = active_sweep_handoff_hops(data, now=now)
            hops[hop_k] = prune_handoff_events([*(hops.get(hop_k) or ()), ev], now=now)
            data['coordinator_handoff_hops'] = hops

        _update_paused_providers(records, _mutate)

    def _release_sweep_hop(hop_k: str, terminal_handle: str | None) -> None:
        ev: dict = {'at': float(now), 'source': 'sweep'}
        if isinstance(terminal_handle, str) and terminal_handle.strip():
            ev['terminal'] = terminal_handle.strip()[:64]
        target_key = handoff_event_key(ev)

        def _mutate(data):
            hops = active_sweep_handoff_hops(data, now=now)
            remaining = [item for item in (hops.get(hop_k) or ()) if handoff_event_key(item) != target_key]
            if remaining:
                hops[hop_k] = remaining
            else:
                hops.pop(hop_k, None)
            if hops:
                data['coordinator_handoff_hops'] = hops
            else:
                data.pop('coordinator_handoff_hops', None)

        _update_paused_providers(records, _mutate)

    wt_counts: dict[str, int] = {}
    for obj in objectives:
        if isinstance(obj, dict) and obj.get('state') in (None, 'open'):
            w = obj.get('worktree')
            if isinstance(w, str) and w.strip():
                key = w.strip()
                wt_counts[key] = wt_counts.get(key, 0) + 1

    def inspect_seat(panes, objective_id, worktree, run_id, multi_obj_wt):
        """The refused idle pane of one seat with its trigger and reason, else None."""
        if not isinstance(panes, list) or len(panes) != 1:
            return None
        pane = panes[0]
        if not isinstance(pane, dict):
            return None
        if multi_obj_wt and pane.get('is_holder') is not True:
            summary['skipped'].append({'objective': objective_id, 'reason': 'not_objective_run_holder'})
            return None
        if pane.get('booting') or not pane.get('idle'):
            return None
        term = pane.get('terminal') if isinstance(pane.get('terminal'), dict) else {}
        prior_handle = term.get('handle')
        prior_agent = pane.get('agent')
        prior_route = pane.get('route') if isinstance(pane.get('route'), dict) else None
        if not isinstance(prior_handle, str) or not prior_handle or not isinstance(prior_agent, str) or not prior_agent:
            return None
        if (prior_agent == 'claude' and claude_has_quota(assess_claude(claude_reading, now=now))
                and (prior_handle in woken or claude_limit_menu(pane.get('screen_text') or term.get('preview')))):
            return None         # Its limit was reset: Watch closes the menu and wakes it (#1304).

        ref_why = None
        matched_refs = [
            r for r in refusals
            if isinstance(r, dict)
            and r.get('objective') == objective_id
            and (run_id is None or r.get('run') == run_id)
            and r.get('terminal') == prior_handle
        ]
        if matched_refs:
            matched_refs.sort(key=lambda item: (item.get('at') or 0, item.get('fact') or 0))
            raw_why = matched_refs[-1].get('why')
            if isinstance(raw_why, str) and raw_why.strip():
                ref_why = raw_why.strip()

        detected = detect_coordinator_quota_exhaustion(
            prior_agent,
            preview=term.get('preview'),
            screen_text=pane.get('screen_text') if pane.get('is_holder') is True else None,
            quota_snapshot=quota_snapshot,
            refusal_reason=ref_why,
            model=(prior_route.get('model') if isinstance(prior_route, dict) else None),
            now=now,
        )
        if detected is None and run_id is not None and pane.get('is_holder') is True:
            import om_agents
            term_identity = term.get('agentIdentity')
            norm_term_agent = (
                om_agents.normalize(term_identity.strip())
                if isinstance(term_identity, str) and term_identity.strip() else None
            )
            if norm_term_agent is None or not om_agents.is_agent(norm_term_agent) or norm_term_agent == prior_agent:
                screen_source = pane.get('screen_text') if isinstance(pane.get('screen_text'), str) else None
                content_check = verify_coordinator_content_refusal(
                    prior_agent,
                    screen_text=screen_source,
                    worktree=worktree,
                )
                if content_check.get('status') == 'confirmed':
                    detected = (content_check['trigger'], content_check['reason'])
                elif content_check.get('status') == 'unproved':
                    summary['skipped'].append({
                        'objective': objective_id,
                        'prior_terminal': prior_handle,
                        'reason': 'content_refusal_rollout_unproved',
                        'detail': content_check.get('reason'),
                    })
                    return None
                elif prior_agent == 'antigravity' and callable(unclassified_refusal_observer):
                    finding = build_unclassified_antigravity_refusal_finding(
                        objective=objective_id,
                        worktree=worktree,
                        run_id=run_id,
                        terminal=term,
                        route=prior_route,
                        screen_text=screen_source,
                        preview=term.get('preview'),
                        refusal_reason=ref_why,
                        pane=pane,
                        now=now,
                    )
                    if finding is not None:
                        try:
                            unclassified_refusal_observer(finding)
                        except Exception:
                            pass
        if detected is None:
            return None
        return pane, detected

    seats = []
    for obj in objectives:
        if not isinstance(obj, dict):
            continue
        if obj.get('state') not in (None, 'open'):
            continue
        objective_id = obj.get('objective')
        worktree = obj.get('worktree')
        repository = obj.get('repository') if isinstance(obj.get('repository'), str) and obj.get('repository').strip() else None
        run_id = obj.get('run') if isinstance(obj.get('run'), str) and obj.get('run').strip() else None
        if not isinstance(objective_id, str) or not objective_id.strip() or not isinstance(worktree, str) or not worktree.strip():
            continue
        objective_id = objective_id.strip()
        worktree = worktree.strip()
        hop_key = handoff_objective_key(objective_id, repository=repository, worktree=worktree)
        multi_obj_wt = wt_counts.get(worktree, 0) > 1
        if multi_obj_wt and run_id is None:
            summary['skipped'].append({'objective': objective_id, 'reason': 'ambiguous_worktree_no_run'})
            continue
        seats.append((objective_id, worktree, repository, run_id, hop_key, multi_obj_wt))

    found = None
    if callable(candidates_reader) and seats:
        try:
            found = list(candidates_reader([(seat[1], seat[3]) for seat in seats]))
            if len(found) != len(seats):
                raise ValueError('candidates')
        except Exception as exc:
            summary['errors'].append({'code': 'panes_unreadable', 'error': type(exc).__name__})
            return summary

    for index, (objective_id, worktree, repository, run_id, hop_key, multi_obj_wt) in enumerate(seats):
        summary['checked'] += 1
        try:
            panes = panes_reader(worktree, run_id=run_id) if found is None else found[index]
            if isinstance(panes, Exception):
                raise panes
        except Exception as exc:
            summary['errors'].append({'objective': objective_id, 'code': 'panes_unreadable', 'error': type(exc).__name__})
            continue
        seen = inspect_seat(panes, objective_id, worktree, run_id, multi_obj_wt)
        if seen is None:
            continue
        pane, detected = seen
        prior_handle, prior_agent = pane['terminal']['handle'], pane['agent']
        prior_route = pane.get('route') if isinstance(pane.get('route'), dict) else None
        trigger, reason = detected
        if (hop_key, prior_handle) in attempted_pairs:
            summary['skipped'].append({
                'objective': objective_id, 'prior_terminal': prior_handle, 'reason': 'already_attempted',
            })
            continue
        obj_hop_keys = set(recent_keys.get(hop_key) or ())
        if hop_key != objective_id and objective_id in recent_keys:
            obj_hop_keys |= recent_keys[objective_id]
        if not can_auto_handoff(len(obj_hop_keys)):
            summary['skipped'].append({
                'objective': objective_id, 'prior_terminal': prior_handle, 'reason': 'max_auto_handoffs_reached',
            })
            continue
        if hop_key not in sweep_active_buckets and len(sweep_active_buckets) >= MAX_HANDOFF_HOP_OBJECTIVES:
            summary['skipped'].append({
                'objective': objective_id, 'prior_terminal': prior_handle, 'reason': 'handoff_history_cap_reached',
            })
            continue

        if found is not None:
            try:
                panes = panes_reader(worktree, run_id=run_id)
            except Exception as exc:
                summary['errors'].append({'objective': objective_id, 'code': 'panes_unreadable', 'error': type(exc).__name__})
                continue
            seen = inspect_seat(panes, objective_id, worktree, run_id, multi_obj_wt)
            if seen is None or seen[0]['terminal']['handle'] != prior_handle:
                continue            # it changed since the shared read; the next sweep looks again
            pane, (trigger, reason) = seen
            prior_agent = pane['agent']
            prior_route = pane.get('route') if isinstance(pane.get('route'), dict) else None

        summary['triggered'] += 1
        attempted_pairs.add((hop_key, prior_handle))
        resumer_kwargs = {
            'objective': objective_id,
            'refused_reason': reason,
            'refused_agent': prior_agent,
            'prior_handle': prior_handle,
            'prior_route': prior_route,
            'pod_config_reader': pod_config_reader,
            'quota_snapshot': quota_snapshot,
            'claude_reading': claude_reading,
            'now': now,
        }
        try:
            import inspect
            params = inspect.signature(resumer).parameters
            has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
            if 'trigger' in params or has_varkw:
                resumer_kwargs['trigger'] = trigger
            if 'run_id' in params or has_varkw:
                resumer_kwargs['run_id'] = run_id
            if 'before_send' in params or has_varkw:
                resumer_kwargs['before_send'] = lambda h, hk=hop_key: _reserve_sweep_hop(hk, h)
            if 'release_send' in params or has_varkw:
                resumer_kwargs['release_send'] = lambda h, hk=hop_key: _release_sweep_hop(hk, h)
        except (TypeError, ValueError):
            pass
        _PRE_CLOSE_CONTENT_ABORT_CODES = frozenset({
            'coordinator_active',
            'coordinator_objective_missing',
            'coordinator_content_refusal_unproved',
        })
        try:
            res = resumer(worktree, **resumer_kwargs)
        except Exception as exc:
            code = str(getattr(exc, 'code', None) or type(exc).__name__)
            entry = {
                'objective': objective_id,
                'worktree': worktree,
                'trigger': trigger,
                'reason': reason,
                'from_agent': prior_agent,
                'from_route': dict(prior_route) if isinstance(prior_route, dict) else None,
                'to_route': None,
                'prior_terminal': prior_handle,
                'terminal': None,
                'action': 'refused',
                'ok': False,
                'code': code,
                'at': now,
            }
            if repository:
                entry['repository'] = repository
            if not (trigger == 'pane_content_refusal' and code in _PRE_CLOSE_CONTENT_ABORT_CODES):
                _record_fallback(entry)
            summary['errors'].append(entry)
            continue

        ok = isinstance(res, dict) and res.get('ok') is True
        to_route = dict(res['route']) if isinstance(res, dict) and isinstance(res.get('route'), dict) else None
        new_term = res.get('terminal') if isinstance(res, dict) else None
        new_handle = new_term.get('handle') if isinstance(new_term, dict) else (new_term if isinstance(new_term, str) else None)
        err_code = None if ok else str((res.get('code') if isinstance(res, dict) else None) or 'resume_failed')
        entry = {
            'objective': objective_id,
            'worktree': worktree,
            'trigger': trigger,
            'reason': reason,
            'from_agent': prior_agent,
            'from_route': dict(prior_route) if isinstance(prior_route, dict) else None,
            'to_route': to_route,
            'prior_terminal': prior_handle,
            'terminal': new_handle,
            'action': res.get('action') if isinstance(res, dict) else None,
            'ok': ok,
            'code': err_code,
            'at': now,
            **({'detail': res['detail']} if err_code == 'coordinator_old_tab_open' and res.get('detail') else {}),
        }
        if repository:
            entry['repository'] = repository
        if ok or not (isinstance(res, dict) and res.get('nothing_started') is True      # The next sweep tries again.
                      or trigger == 'pane_content_refusal' and err_code in _PRE_CLOSE_CONTENT_ABORT_CODES):
            _record_fallback(entry)
        if _counts_as_handoff_hop(entry):
            ev_done: dict = {'at': now, 'source': 'sweep'}
            if isinstance(new_handle, str) and new_handle.strip():
                ev_done['terminal'] = new_handle.strip()[:64]
            recent_keys.setdefault(hop_key, set()).add(handoff_event_key(ev_done))
            recent_hops[hop_key] = len(recent_keys[hop_key])
            sweep_active_buckets.add(hop_key)
        if ok:
            summary['resumed'].append(entry)
            to_label = (
                f"{to_route['agent']}/{to_route['model']}/{to_route['effort']}"
                if isinstance(to_route, dict) and all(k in to_route for k in ('agent', 'model', 'effort'))
                else 'next step'
            )
            _notify(
                admin,
                f'coord-quota-fallback:{objective_id}:{prior_handle}',
                f'OS automatically resumed coordinator {objective_id} on {to_label} '
                f'(from {prior_agent}; trigger: {trigger}; reason: {reason[:120]}; no card).',
            )
        else:
            summary['errors'].append(entry)

    return summary
