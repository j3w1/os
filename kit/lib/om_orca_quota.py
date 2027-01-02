"""Shared Orca account quota reader, short cache, and bounded hourly history (#590 item 26).

Production input is exactly one local ``orca-ide account list --json`` call run through the
existing owner-confined runtime (`om_admin_fam_pod.Native`), reading only ``result.rateLimits``
(the account CLI refuses ``--environment``). No model/provider probes, no service, and no raw
output logging. Account IDs, emails, auth fields, and tokens are never extracted or persisted.

Shared state lives under root-managed monitoring state (``/var/lib/om/monitor``) using
existing locking (`om_core.lock`) and atomic JSON read/write (`om_admin_store`) ports:
- ``orca-quota-cache.json``: short shared cache so projection and quota checks share one read.
- ``orca-quota-history.json``: small bounded rotating hourly history (at most one sample per
  China hour, max 14 days / 336 samples), with a pure per-day reader (`read_daily_usage`) that
  never invents cross-window deltas across reset boundaries.
"""
from __future__ import annotations

import argparse
import datetime as dt
from decimal import Decimal, InvalidOperation
import json
import math
import os
import pathlib
import subprocess
import sys
import time

import om_admin_store as st
import om_core as c
from om_shared_fmt import CHINA, MONTHS, TIME_FORWARD_SKEW

SCHEMA = 'ce-orca-quota/v1'
VIEW_SCHEMA = 'quota-view/v1'
CACHE_SCHEMA = 'ce-orca-quota-cache/v2'
HISTORY_SCHEMA = 'ce-orca-quota-history/v1'
SOURCE = 'orca-account-list'
ORCA_SOURCE = 'orca'
AGY_SOURCE = 'agy-usage'
_ALLOWED_AGY_SOURCES = frozenset((ORCA_SOURCE, AGY_SOURCE))
_AGY_EXACT_GROUPS = frozenset(('Gemini Models', 'Claude and GPT models'))
_AGY_BUCKET_WINDOWS = {
    'weekly': 10080,
    '5h': 300,
}

STATE_DIR = c.VAR / 'monitor'
CACHE_NAME = 'orca-quota-cache.json'
HISTORY_NAME = 'orca-quota-history.json'
LOCK_NAME = 'orca-quota.lock'

PROVIDERS = ('claude', 'codex', 'antigravity')
POOLS = ('claude-max', 'codex', 'agy-gemini', 'agy-claude')
AGY_POOLS = ('agy-gemini', 'agy-claude')
_POOL_PAUSE_TARGETS = {
    'claude-max': ('claude', 'claude-max'),
    'codex': ('codex',),
    'agy-gemini': ('antigravity', 'agy-gemini'),
    'agy-claude': ('antigravity', 'agy-claude'),
}

FRESH_WINDOW_S = 600
DEFAULT_CACHE_TTL_S = 60
DEFAULT_TIMEOUT_S = 20.0
QUOTA_CMD_ORCA_TIMEOUT_S = 10.0
QUOTA_CMD_AGY_TIMEOUT_S = 8.0
QUOTA_CMD_POD_TIMEOUT_S = 5.0
AGY_TIMEOUT_MIN_S = 0.001
AGY_TIMEOUT_MAX_S = 60.0
LOCAL_OUTPUT_MAX_BYTES = 2 * 1024 * 1024
CACHE_WRITE_GRACE_S = 5.0

HISTORY_MAX_DAYS = 14
HISTORY_MAX_SAMPLES = HISTORY_MAX_DAYS * 24
MAX_RESET_HORIZON_S = 8 * 86400
WEEKLY_WINDOW_MINUTES = 10080
SESSION_WINDOW_MINUTES = 300
RESET_MATCH_TOLERANCE_S = 5.0
# Hourly samples: two readings of one pool further apart than this are not one hourly interval; the run between
# them is unobserved (a sampler or provider outage), never summed as a single step and never shown as zero (#759).
HISTORY_INTERVAL_MAX_S = 5400.0
HISTORY_GAP_SPANS_MAX = 3
FORECAST_WINDOW_S = 6 * 3600.0
_CHINA_DOW = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')

MS_EPOCH_MIN = 1_000_000_000_000
MS_EPOCH_MAX = 10_000_000_000_000

_ALLOWED_PROVIDER_STATUSES = frozenset((
    'ok', 'error', 'unavailable', 'unauthenticated', 'rate_limited', 'timeout', 'missing', 'stale',
))
_ALLOWED_ENVELOPE_CODES = frozenset((
    'orca_error', 'runtime_unavailable', 'unavailable', 'timeout', 'unauthorized',
    'unauthenticated', 'forbidden', 'not_found', 'invalid_request', 'bad_response', 'read_failed',
))
_ALLOWED_ERROR_SNAPSHOT_CODES = _ALLOWED_ENVELOPE_CODES | frozenset(('malformed', 'missing_rate_limits'))

_AGY_CANONICAL_GROUPS = {
    'gemini models': ('agy-gemini', 'Gemini Models'),
    'claude and gpt models': ('agy-claude', 'Claude and GPT models'),
}
_AGY_POOL_GROUP_NAMES = {
    pool: canonical_group
    for pool, canonical_group in _AGY_CANONICAL_GROUPS.values()
}
WINDOW_NOT_STARTED_CODE = 'window_not_started'
_CANONICAL_WINDOW_NAMES = {
    'weekly': 'Weekly Limit',
    'session': 'Five Hour Limit',
}


def pool_of(agent: str | None, model: str | None = '') -> str:
    """Resolve the explicit quota pool id from ``(agent, model)`` (FB-4, FB-19)."""
    import om_agents

    norm = om_agents.normalize(agent)
    m = str(model or '').strip().lower()
    if norm == 'claude':
        return 'claude-max'
    if norm == 'codex':
        return 'codex'
    if norm == 'antigravity':
        if 'claude' in m or m.startswith(('opus', 'sonnet', 'haiku', 'fable')):
            return 'agy-claude'
        return 'agy-gemini'
    return ''


def validate_weekly_window(percent, reset, read_at, now) -> dict | None:
    """Validate one weekly quota reading against ``0..100`` and ``MAX_RESET_HORIZON_S``."""
    if (type(percent) in (int, float) and 0 <= percent <= 100
            and type(reset) in (int, float) and reset > 1_000_000_000
            and now < reset < read_at + MAX_RESET_HORIZON_S):
        return {'used_percent': percent, 'resets_at': reset}
    return None


def _finite_number(value) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _epoch_seconds(value) -> bool:
    return _finite_number(value) and MS_EPOCH_MIN / 1000 <= value <= MS_EPOCH_MAX / 1000


def _ms_to_seconds(value) -> float | None:
    if not _finite_number(value) or not (MS_EPOCH_MIN <= value <= MS_EPOCH_MAX):
        return None
    return float(value) / 1000.0


def _remaining_percent(used) -> float:
    try:
        rem = Decimal('100') - Decimal(str(used))
    except InvalidOperation:
        rem = Decimal('100') - Decimal(str(float(used)))
    if rem < 0:
        return 0.0
    if rem > 100:
        return 100.0
    return float(rem)


def _normalize_provider_status(value) -> str | None:
    if not isinstance(value, str):
        return None
    if value in _ALLOWED_PROVIDER_STATUSES:
        return value
    return 'other'


def _agy_group_identity(group_label) -> tuple[str | None, str | None]:
    if not isinstance(group_label, str):
        return None, None
    key = ' '.join(group_label.split()).lower()
    if key in _AGY_CANONICAL_GROUPS:
        return _AGY_CANONICAL_GROUPS[key]
    return None, None


def _window_kind(window_minutes: int) -> str:
    if window_minutes == WEEKLY_WINDOW_MINUTES:
        return 'weekly'
    if window_minutes == SESSION_WINDOW_MINUTES:
        return 'session'
    return 'other'


def _parse_window(raw, *, now: float, updated_at: float | None = None,
                  expected_minutes: int | None = None,
                  allow_unknown_reset: bool = False) -> dict | None:
    if not isinstance(raw, dict):
        return None
    used = raw.get('usedPercent')
    window_minutes = raw.get('windowMinutes')
    raw_reset = raw.get('resetsAt')
    if not _finite_number(used) or not (0 <= used <= 100):
        return None
    if type(window_minutes) is not int or window_minutes <= 0:
        return None
    if expected_minutes is not None and window_minutes != expected_minutes:
        return None
    if 'resetsAt' in raw and raw_reset is None:
        if not allow_unknown_reset:
            return None
        resets_at = None
    else:
        resets_at = _ms_to_seconds(raw_reset)
        if resets_at is None:
            return None
        if updated_at is not None:
            max_horizon = max(
                MAX_RESET_HORIZON_S if window_minutes >= WEEKLY_WINDOW_MINUTES else 2 * 86400,
                window_minutes * 60 + 86400,
            )
            if resets_at - updated_at > max_horizon:
                return None
    remaining = _remaining_percent(used)
    # Native AGY reports remaining directly. Preserve positive values that round to 100% used.
    native_remaining = raw.get('remainingPercent') if allow_unknown_reset else None
    if (_finite_number(native_remaining) and 0 < native_remaining <= 100
            and math.isclose(used, 100.0 - native_remaining, rel_tol=0, abs_tol=1e-12)):
        remaining = float(native_remaining)
    return {
        'used_percent': float(used),
        'remaining_percent': remaining,
        'window_minutes': window_minutes,
        'resets_at': resets_at,
        'expired': False if resets_at is None else resets_at <= now,
    }


def _parse_reset_credits(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    available = raw.get('availableCount')
    earned = raw.get('totalEarnedCount')
    if type(available) is not int or available < 0 or type(earned) is not int or earned < 0:
        return None
    expires_raw = raw.get('nextExpiresAt')
    if expires_raw is None:
        next_expires_at = None
    else:
        next_expires_at = _ms_to_seconds(expires_raw)
        if next_expires_at is None:
            return None
    return {
        'available_count': available,
        'total_earned_count': earned,
        'next_expires_at': next_expires_at,
    }


def _parse_extra_usage(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    enabled = raw.get('enabled')
    if enabled is not None and type(enabled) is not bool:
        return None
    unlimited = raw.get('unlimited')
    if unlimited is not None and type(unlimited) is not bool:
        return None
    balance = raw.get('balance')
    if balance is not None and (not _finite_number(balance) or balance < 0):
        return None
    unit = raw.get('unit')
    if unit is not None and (not isinstance(unit, str) or len(unit) > 32 or not unit.isprintable()):
        return None
    disabled_reason = raw.get('disabledReason')
    if disabled_reason is not None and (
        not isinstance(disabled_reason, str) or len(disabled_reason) > 120 or not disabled_reason.isprintable()
    ):
        return None
    resets_raw = raw.get('resetsAt')
    if resets_raw is None:
        resets_at = None
    else:
        resets_at = _ms_to_seconds(resets_raw)
        if resets_at is None:
            return None
    if enabled is None and unlimited is None and balance is None:
        return None
    return {
        'enabled': enabled,
        'unlimited': unlimited,
        'balance': float(balance) if balance is not None else None,
        'unit': unit,
        'disabled_reason': disabled_reason,
        'resets_at': resets_at,
    }


def _provider_freshness(status_raw, updated_at: float | None, *, now: float, fresh_window_s: float) -> tuple[str, bool, str | None, float | None]:
    norm_status = _normalize_provider_status(status_raw)
    if norm_status is None:
        return 'invalid', True, 'invalid_status', None
    age_s = round(now - updated_at, 3) if updated_at is not None else None
    if norm_status != 'ok':
        return 'error', True, f'provider_status:{norm_status}', age_s
    if updated_at is None:
        return 'invalid', True, 'missing_updated_at', None
    if updated_at > now + TIME_FORWARD_SKEW:
        return 'stale', True, 'future_reading', age_s
    if now >= updated_at + fresh_window_s:
        return 'stale', True, 'stale', age_s
    return 'ok', False, None, round(max(0.0, now - updated_at), 3)


def _missing_provider(name: str, *, code: str = 'missing') -> dict:
    base = {
        'provider': name,
        'state': 'missing',
        'status': None,
        'available': False,
        'stale': True,
        'code': code,
        'updated_at': None,
        'fresh_until': None,
        'age_s': None,
        'weekly': None,
    }
    if name == 'claude':
        base['session'] = None
        base['fable_weekly'] = None
    elif name == 'codex':
        base['session'] = None
        base['reset_credits'] = None
        base['extra_usage'] = None
    elif name == 'antigravity':
        base['source'] = ORCA_SOURCE
        base['session'] = None
        base['buckets'] = []
        base['groups'] = {
            pool: {'group': None, 'weekly': None, 'session': None}
            for pool in AGY_POOLS
        }
    return base


def _parse_claude(raw, *, now: float, fresh_window_s: float) -> dict:
    if not isinstance(raw, dict):
        return _missing_provider('claude')
    updated_at = _ms_to_seconds(raw.get('updatedAt'))
    status_raw = raw.get('status')
    norm_status = _normalize_provider_status(status_raw)
    state, stale, code, age_s = _provider_freshness(status_raw, updated_at, now=now, fresh_window_s=fresh_window_s)
    weekly = _parse_window(raw.get('weekly'), now=now, updated_at=updated_at, expected_minutes=WEEKLY_WINDOW_MINUTES)
    has_session_key = 'session' in raw
    raw_session = raw.get('session')
    session = _parse_window(raw_session, now=now, updated_at=updated_at, expected_minutes=SESSION_WINDOW_MINUTES) if raw_session is not None else None
    session_absent = has_session_key and raw_session is None
    fable_weekly = _parse_window(raw.get('fableWeekly'), now=now, updated_at=updated_at, expected_minutes=WEEKLY_WINDOW_MINUTES)
    available = state == 'ok' and weekly is not None and not weekly['expired']
    if state == 'ok' and weekly is None:
        state, code = 'missing', 'window_missing'
    elif state == 'ok' and weekly['expired']:
        state, code = 'expired', 'window_expired'
    doc = {
        'provider': 'claude',
        'state': state,
        'status': norm_status,
        'available': available,
        'stale': stale,
        'code': code,
        'updated_at': updated_at,
        'fresh_until': updated_at + fresh_window_s if updated_at is not None else None,
        'age_s': age_s,
        'weekly': weekly,
        'session': session,
        'fable_weekly': fable_weekly,
    }
    if session_absent:
        doc['session_absent'] = True
    return doc


def _parse_codex(raw, *, now: float, fresh_window_s: float) -> dict:
    if not isinstance(raw, dict):
        return _missing_provider('codex')
    updated_at = _ms_to_seconds(raw.get('updatedAt'))
    status_raw = raw.get('status')
    norm_status = _normalize_provider_status(status_raw)
    state, stale, code, age_s = _provider_freshness(status_raw, updated_at, now=now, fresh_window_s=fresh_window_s)
    weekly = _parse_window(raw.get('weekly'), now=now, updated_at=updated_at, expected_minutes=WEEKLY_WINDOW_MINUTES)
    has_session_key = 'session' in raw
    raw_session = raw.get('session')
    session = _parse_window(raw_session, now=now, updated_at=updated_at, expected_minutes=SESSION_WINDOW_MINUTES) if raw_session is not None else None
    session_absent = has_session_key and raw_session is None
    reset_credits = _parse_reset_credits(raw.get('rateLimitResetCredits'))
    extra_usage = _parse_extra_usage(raw.get('extraUsage'))
    available = state == 'ok' and weekly is not None and not weekly['expired']
    if state == 'ok' and weekly is None:
        state, code = 'missing', 'window_missing'
    elif state == 'ok' and weekly['expired']:
        state, code = 'expired', 'window_expired'
    doc = {
        'provider': 'codex',
        'state': state,
        'status': norm_status,
        'available': available,
        'stale': stale,
        'code': code,
        'updated_at': updated_at,
        'fresh_until': updated_at + fresh_window_s if updated_at is not None else None,
        'age_s': age_s,
        'weekly': weekly,
        'session': session,
        'reset_credits': reset_credits,
        'extra_usage': extra_usage,
    }
    if session_absent:
        doc['session_absent'] = True
    return doc


def _pick_bucket_window(existing: dict | None, candidate: dict) -> dict:
    if existing is None:
        return candidate
    if existing['expired'] and not candidate['expired']:
        return candidate
    if not existing['expired'] and candidate['expired']:
        return existing
    if candidate['remaining_percent'] != existing['remaining_percent']:
        return candidate if candidate['remaining_percent'] < existing['remaining_percent'] else existing
    if existing['resets_at'] is None and candidate['resets_at'] is not None:
        return candidate
    return existing


def _parse_antigravity(raw, *, now: float, fresh_window_s: float, source: str = ORCA_SOURCE) -> dict:
    if not isinstance(raw, dict):
        return _missing_provider('antigravity')
    prov_source = source if source in _ALLOWED_AGY_SOURCES else ORCA_SOURCE
    allow_unknown_reset = prov_source == AGY_SOURCE
    updated_at = _ms_to_seconds(raw.get('updatedAt'))
    status_raw = raw.get('status')
    norm_status = _normalize_provider_status(status_raw)
    state, stale, code, age_s = _provider_freshness(status_raw, updated_at, now=now, fresh_window_s=fresh_window_s)
    weekly = _parse_window(
        raw.get('weekly'), now=now, updated_at=updated_at,
        expected_minutes=WEEKLY_WINDOW_MINUTES, allow_unknown_reset=allow_unknown_reset,
    )
    session = _parse_window(
        raw.get('session'), now=now, updated_at=updated_at,
        expected_minutes=SESSION_WINDOW_MINUTES, allow_unknown_reset=allow_unknown_reset,
    )
    buckets = []
    groups = {
        pool: {'group': None, 'weekly': None, 'session': None}
        for pool in AGY_POOLS
    }
    raw_buckets = raw.get('buckets')
    invalid_bucket_pools: set[str] = {
        p for p in (raw.get('invalidBucketPools') or ())
        if isinstance(p, str) and p in groups
    } if isinstance(raw.get('invalidBucketPools'), list) else set()
    invalid_buckets = raw.get('invalidBuckets') is True
    if raw_buckets is not None and not isinstance(raw_buckets, list):
        invalid_buckets = True
    elif isinstance(raw_buckets, list):
        if len(raw_buckets) > 32:
            invalid_buckets = True
        for item in raw_buckets[:32]:
            if not isinstance(item, dict):
                invalid_buckets = True
                continue
            pool, canonical_group = _agy_group_identity(item.get('group'))
            win = _parse_window(item, now=now, updated_at=updated_at, allow_unknown_reset=allow_unknown_reset)
            if win is None:
                if pool in groups:
                    invalid_bucket_pools.add(pool)
                else:
                    invalid_buckets = True
                continue
            kind = _window_kind(win['window_minutes'])
            entry = {
                'group': canonical_group,
                'pool': pool,
                'window_kind': kind,
                'window_name': _CANONICAL_WINDOW_NAMES.get(kind),
                **win,
            }
            buckets.append(entry)
            if pool in groups:
                if groups[pool]['group'] is None and canonical_group:
                    groups[pool]['group'] = canonical_group
                if kind in ('weekly', 'session'):
                    groups[pool][kind] = _pick_bucket_window(groups[pool][kind], win)
    has_unexpired_window = any(
        w is not None and not w['expired']
        for w in (weekly, session, *(groups[p]['weekly'] for p in AGY_POOLS), *(groups[p]['session'] for p in AGY_POOLS))
    )
    has_any_window = any(
        w is not None
        for w in (weekly, session, *(groups[p]['weekly'] for p in AGY_POOLS), *(groups[p]['session'] for p in AGY_POOLS))
    )
    available = state == 'ok' and has_unexpired_window
    if state == 'ok' and not has_any_window:
        state, code = 'missing', 'window_missing'
    elif state == 'ok' and not has_unexpired_window:
        state, code = 'expired', 'window_expired'
    doc = {
        'provider': 'antigravity',
        'source': prov_source,
        'state': state,
        'status': norm_status,
        'available': available,
        'stale': stale,
        'code': code,
        'updated_at': updated_at,
        'fresh_until': updated_at + fresh_window_s if updated_at is not None else None,
        'age_s': age_s,
        'weekly': weekly,
        'session': session,
        'buckets': buckets,
        'groups': groups,
    }
    if invalid_buckets:
        doc['invalid_buckets'] = True
    elif isinstance(raw_buckets, list):
        doc['readable_buckets'] = True
    if invalid_bucket_pools:
        doc['invalid_bucket_pools'] = sorted(invalid_bucket_pools)
    return doc


def _pool_entry(pool: str, provider_doc: dict, *, weekly: dict | None, session: dict | None = None,
                group: str | None = None, extra: dict | None = None) -> dict:
    p_state = provider_doc['state']
    p_stale = provider_doc['stale']
    p_code = provider_doc['code']
    updated_at = provider_doc['updated_at']
    if provider_doc['status'] != 'ok' or p_stale or p_state in ('missing', 'error', 'invalid', 'stale'):
        state = p_state
        code = p_code
        available = False
    elif weekly is None:
        state = 'missing'
        code = 'window_missing'
        available = False
    elif weekly['expired']:
        state = 'expired'
        code = 'window_expired'
        available = False
    else:
        state = 'ok'
        code = WINDOW_NOT_STARTED_CODE if weekly.get('window_not_started') is True else None
        available = True
    entry = {
        'pool': pool,
        'provider': provider_doc['provider'],
        'group': group,
        'state': state,
        'available': available,
        'stale': p_stale,
        'code': code,
        'updated_at': updated_at,
        'fresh_until': provider_doc.get('fresh_until'),
        'weekly': weekly,
        'session': session,
    }
    if provider_doc.get('source') in _ALLOWED_AGY_SOURCES:
        entry['source'] = provider_doc['source']
    if extra:
        entry.update(extra)
    return entry


def _agy_pool_provider(agy: dict, pool: str) -> dict:
    fb = agy.get('native_fallback')
    if isinstance(fb, dict):
        fb_pools = fb.get('pools')
        fb_provider = fb.get('provider')
        if isinstance(fb_pools, list) and pool in fb_pools and isinstance(fb_provider, dict):
            return fb_provider
        if 'base_state' in fb:
            base = dict(agy)
            base['state'] = fb['base_state']
            base['stale'] = fb['base_stale']
            base['code'] = fb['base_code']
            if fb.get('base_source') in _ALLOWED_AGY_SOURCES:
                base['source'] = fb['base_source']
            return base
    return agy


def _build_pools(providers: dict) -> dict:
    claude = providers['claude']
    codex = providers['codex']
    agy = providers['antigravity']
    pools = {
        'claude-max': _pool_entry('claude-max', claude, weekly=claude.get('weekly'), session=claude.get('session')),
        'codex': _pool_entry(
            'codex', codex, weekly=codex.get('weekly'), session=codex.get('session'),
            extra={'reset_credits': codex.get('reset_credits'), 'extra_usage': codex.get('extra_usage')},
        ),
    }
    for pool in AGY_POOLS:
        src_doc = _agy_pool_provider(agy, pool)
        grp = (src_doc.get('groups') or {}).get(pool) or {}
        pools[pool] = _pool_entry(
            pool, src_doc, weekly=grp.get('weekly'), session=grp.get('session'),
            group=grp.get('group'),
        )
    return pools


def _error_snapshot(*, now: float, state: str, code: str) -> dict:
    providers = {name: _missing_provider(name, code=code) for name in PROVIDERS}
    return {
        'schema': SCHEMA,
        'source': SOURCE,
        'ok': False,
        'state': state,
        'code': code,
        'read_at': now,
        'stale': True,
        'missing': list(PROVIDERS),
        'providers': providers,
        'pools': _build_pools(providers),
    }


def parse_rate_limits(payload, *, now: float | None = None, fresh_window_s: float = FRESH_WINDOW_S) -> dict:
    """Parse one ``orca-ide account list --json`` envelope into the normalized quota contract.

    Reads only ``result.rateLimits``. Invalid, missing, expired, or stale fields stay explicit;
    no raw output, account IDs, emails, auth fields, or tokens are retained.
    """
    ts = time.time() if now is None else float(now)
    if not isinstance(payload, dict):
        return _error_snapshot(now=ts, state='invalid', code='malformed')
    if payload.get('ok') is False:
        err = payload.get('error')
        raw_code = payload.get('code') or (err.get('code') if isinstance(err, dict) else None) or 'orca_error'
        code = raw_code if isinstance(raw_code, str) and raw_code in _ALLOWED_ENVELOPE_CODES else 'orca_error'
        return _error_snapshot(now=ts, state='error', code=code)
    if payload.get('ok') is not True:
        return _error_snapshot(now=ts, state='invalid', code='malformed')
    result = payload.get('result')
    rate_limits = result.get('rateLimits') if isinstance(result, dict) else None
    if not isinstance(rate_limits, dict):
        return _error_snapshot(now=ts, state='invalid', code='missing_rate_limits')

    return _parse_providers(rate_limits, ts, fresh_window_s, agy_source=ORCA_SOURCE)


def _parse_agy_reset_ms(value) -> tuple[bool, float | None]:
    """Parse ``agy usage --json`` ISO ``reset_time`` into epoch ms, or ``(True, None)`` for Unix-epoch placeholders."""
    if not isinstance(value, str):
        return False, None
    text = value.strip()
    if not text or len(text) > 64:
        return False, None
    if text[-1] in ('Z', 'z'):
        text = text[:-1] + '+00:00'
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return False, None
    if parsed.tzinfo is None:
        return False, None
    ts = parsed.timestamp()
    if ts == 0.0:
        return True, None
    ms = ts * 1000.0
    if _ms_to_seconds(ms) is None:
        return False, None
    return True, ms


def _extract_agy_usage_buckets(payload) -> tuple[list[dict] | None, set[str]]:
    """Extract valid ``agy usage --json`` buckets and any pools whose buckets were malformed."""
    if not isinstance(payload, dict) or payload.get('ok') is False:
        return None, set()
    command = payload.get('command')
    if not isinstance(command, dict):
        return None, set()
    data = command.get('data')
    if not isinstance(data, dict):
        return None, set()
    groups = data.get('groups')
    if not isinstance(groups, list):
        return None, set()
    raw_buckets = []
    invalid_pools: set[str] = set()
    for group in groups[:16]:
        if not isinstance(group, dict):
            continue
        name = group.get('name')
        if name not in _AGY_EXACT_GROUPS:
            continue
        pool_id, _ = _agy_group_identity(name)
        buckets = group.get('buckets')
        if not isinstance(buckets, list):
            if pool_id:
                invalid_pools.add(pool_id)
            continue
        for bucket in buckets[:16]:
            if not isinstance(bucket, dict):
                if pool_id:
                    invalid_pools.add(pool_id)
                continue
            if bucket.get('disabled'):
                continue
            window_minutes = _AGY_BUCKET_WINDOWS.get(bucket.get('window'))
            if window_minutes is None:
                continue
            rem_frac = bucket.get('remaining_fraction')
            if not _finite_number(rem_frac) or not (0 <= rem_frac <= 1):
                if pool_id:
                    invalid_pools.add(pool_id)
                continue
            reset_ok, resets_ms = _parse_agy_reset_ms(bucket.get('reset_time'))
            if not reset_ok:
                if pool_id:
                    invalid_pools.add(pool_id)
                continue
            try:
                used_dec = (Decimal('1') - Decimal(str(rem_frac))) * Decimal('100')
            except InvalidOperation:
                if pool_id:
                    invalid_pools.add(pool_id)
                continue
            used_pct = float(max(Decimal('0'), min(Decimal('100'), used_dec)))
            raw_buckets.append({
                'group': name,
                'usedPercent': used_pct,
                'remainingPercent': float(Decimal(str(rem_frac)) * 100),
                'windowMinutes': window_minutes,
                'resetsAt': resets_ms,
            })
    return raw_buckets, invalid_pools


def _agy_usage_to_raw(payload, *, now: float) -> dict | None:
    """Convert ``agy usage --json`` output into the raw antigravity shape for ``_parse_antigravity``.

    Reads only ``command.data.groups[]`` with exact group names (``Gemini Models``,
    ``Claude and GPT models``), ``weekly``/``5h`` buckets, 0..1 ``remaining_fraction``, and
    ISO ``reset_time`` (treating Unix-epoch placeholders as unknown reset ``None``).
    Disabled buckets are omitted (never coerced to 0%).
    """
    raw_buckets, invalid_pools = _extract_agy_usage_buckets(payload)
    if not raw_buckets:
        return None
    raw_doc = {
        'status': 'ok',
        'updatedAt': float(now) * 1000.0,
        'buckets': raw_buckets,
    }
    if invalid_pools:
        raw_doc['invalidBucketPools'] = sorted(invalid_pools)
    return raw_doc


def parse_agy_usage(payload, *, now: float | None = None, fresh_window_s: float = FRESH_WINDOW_S) -> dict | None:
    """Parse one ``agy usage --json`` payload into the normalized antigravity provider contract."""
    ts = time.time() if now is None else float(now)
    raw = _agy_usage_to_raw(payload, now=ts)
    if raw is None:
        return None
    return _parse_antigravity(raw, now=ts, fresh_window_s=fresh_window_s, source=AGY_SOURCE)


def _finalize_snapshot(providers: dict, ts: float) -> dict:
    pools = _build_pools(providers)
    missing = [name for name in PROVIDERS if not providers[name]['available']]
    any_stale = any(providers[name]['stale'] for name in PROVIDERS)
    all_missing = len(missing) == len(PROVIDERS)
    if all_missing:
        top_state = 'stale' if all(providers[n]['state'] == 'stale' for n in PROVIDERS) else 'degraded'
    elif missing:
        top_state = 'partial'
    else:
        top_state = 'ok'
    return {
        'schema': SCHEMA,
        'source': SOURCE,
        'ok': True,
        'state': top_state,
        'code': None,
        'read_at': ts,
        'stale': any_stale,
        'missing': missing,
        'providers': providers,
        'pools': pools,
    }


def _parse_providers(rate_limits: dict, ts: float, fresh_window_s: float, *, agy_source: str = ORCA_SOURCE) -> dict:
    providers = {
        'claude': _parse_claude(rate_limits.get('claude'), now=ts, fresh_window_s=fresh_window_s),
        'codex': _parse_codex(rate_limits.get('codex'), now=ts, fresh_window_s=fresh_window_s),
        'antigravity': _parse_antigravity(
            rate_limits.get('antigravity'), now=ts, fresh_window_s=fresh_window_s, source=agy_source,
        ),
    }
    return _finalize_snapshot(providers, ts)


def _cached_agy_source(provider: dict) -> str:
    fb = provider.get('native_fallback')
    if isinstance(fb, dict):
        base_source = fb.get('base_source')
        if base_source in _ALLOWED_AGY_SOURCES:
            return base_source
    src = provider.get('source')
    return src if src in _ALLOWED_AGY_SOURCES else ORCA_SOURCE


def _cache_ms(value):
    return value * 1000 if _epoch_seconds(value) else None


def _cache_window(window, *, antigravity: bool = False) -> dict | None:
    if not isinstance(window, dict) or 'resets_at' not in window:
        return None
    raw_reset = window['resets_at']
    if raw_reset is None:
        resets_ms = None
    elif _epoch_seconds(raw_reset):
        resets_ms = raw_reset * 1000
    else:
        return None
    raw = {
        'usedPercent': window.get('used_percent'),
        'windowMinutes': window.get('window_minutes'),
        'resetsAt': resets_ms,
    }
    if antigravity:
        raw['remainingPercent'] = window.get('remaining_percent')
    return raw


def _cache_provider(name: str, provider: dict) -> dict | None:
    if provider.get('state') == 'missing' and provider.get('status') is None:
        return None
    raw = {
        'status': provider.get('status'),
        'updatedAt': _cache_ms(provider.get('updated_at')),
        'weekly': _cache_window(provider.get('weekly'), antigravity=name == 'antigravity'),
    }
    if provider.get('session') is not None:
        cached_session = _cache_window(provider.get('session'), antigravity=name == 'antigravity')
        if cached_session is not None:
            raw['session'] = cached_session
    elif provider.get('session_absent') is True:
        raw['session'] = None
    if name == 'claude':
        raw['fableWeekly'] = _cache_window(provider.get('fable_weekly'))
    credits = provider.get('reset_credits')
    if name == 'codex' and isinstance(credits, dict):
        expires = credits.get('next_expires_at')
        if expires is None or _epoch_seconds(expires):
            raw['rateLimitResetCredits'] = {
                'availableCount': credits.get('available_count'),
                'totalEarnedCount': credits.get('total_earned_count'),
                'nextExpiresAt': _cache_ms(expires),
            }
    extra_usage = provider.get('extra_usage')
    if name == 'codex' and isinstance(extra_usage, dict):
        resets = extra_usage.get('resets_at')
        if resets is None or _epoch_seconds(resets):
            raw['extraUsage'] = {
                'enabled': extra_usage.get('enabled'),
                'unlimited': extra_usage.get('unlimited'),
                'balance': extra_usage.get('balance'),
                'unit': extra_usage.get('unit'),
                'disabledReason': extra_usage.get('disabled_reason'),
                'resetsAt': _cache_ms(resets),
            }
    buckets = provider.get('buckets')
    if name == 'antigravity':
        invalid_pools = {
            p for p in (provider.get('invalid_bucket_pools') or ())
            if isinstance(p, str) and p in AGY_POOLS
        } if isinstance(provider.get('invalid_bucket_pools'), list) else set()
        invalid_buckets = provider.get('invalid_buckets') is True
        if isinstance(buckets, list):
            cached_buckets = []
            for bucket in buckets[:32]:
                window = _cache_window(bucket, antigravity=True)
                if window is None:
                    pool_id, _ = _agy_group_identity(bucket.get('group') if isinstance(bucket, dict) else None)
                    if pool_id in AGY_POOLS:
                        invalid_pools.add(pool_id)
                    else:
                        invalid_buckets = True
                    continue
                cached_buckets.append(dict(window, group=bucket.get('group')))
            raw['buckets'] = cached_buckets
        elif buckets is not None:
            invalid_buckets = True
        if invalid_buckets:
            raw['invalidBuckets'] = True
        if invalid_pools:
            raw['invalidBucketPools'] = sorted(invalid_pools)
    return raw


def _refresh_snapshot_clock(snapshot: dict, *, now: float, fresh_window_s: float) -> dict | None:
    """Rebuild derived fields from the same inputs and rules as the live parser."""
    if snapshot.get('schema') != SCHEMA or snapshot.get('source') != SOURCE:
        return None
    if snapshot.get('ok') is False:
        state = snapshot.get('state')
        code = snapshot.get('code')
        if state not in ('error', 'invalid') or not isinstance(code, str) or code not in _ALLOWED_ERROR_SNAPSHOT_CODES:
            return None
        return _error_snapshot(now=now, state=state, code=code)
    providers = snapshot.get('providers')
    if (snapshot.get('ok') is not True or not isinstance(providers, dict)
            or not all(isinstance(providers.get(name), dict) for name in PROVIDERS)):
        return None
    refreshed = _parse_providers(
        {name: _cache_provider(name, providers[name]) for name in PROVIDERS},
        now,
        fresh_window_s,
        agy_source=_cached_agy_source(providers['antigravity']),
    )
    fb = providers['antigravity'].get('native_fallback')
    if isinstance(fb, dict):
        raw_pools = fb.get('pools')
        raw_provider = fb.get('provider')
        selected = [p for p in AGY_POOLS if isinstance(raw_pools, list) and p in raw_pools]
        if selected and isinstance(raw_provider, dict):
            fb_raw = _cache_provider('antigravity', dict(raw_provider, native_fallback=None))
            fb_doc = _parse_antigravity(fb_raw, now=now, fresh_window_s=fresh_window_s, source=AGY_SOURCE)
            merged_agy = _apply_agy_pool_fallback(refreshed['providers']['antigravity'], fb_doc, selected)
            refreshed = _finalize_snapshot(dict(refreshed['providers'], antigravity=merged_agy), now)
    return refreshed


def _read_clock(now: float | None, *, started: float | None = None):
    if now is None:
        return time.time
    base = time.monotonic() if started is None else started
    return lambda: now + (time.monotonic() - base)


def _default_orca_read(timeout: float = DEFAULT_TIMEOUT_S) -> dict:
    """Run exactly one local ``orca-ide account list --json`` through the existing safe owner runtime."""
    from om_admin_fam_pod import Native, RELAY_PROJECT
    return Native(RELAY_PROJECT).orca('account', 'list', timeout=timeout, bounded_read=True)


def _default_agy_read(timeout: float = DEFAULT_TIMEOUT_S) -> dict:
    """Run exactly one local ``agy usage --json`` through the existing safe owner runtime."""
    from om_admin_fam_pod import Native, RELAY_PROJECT
    return Native(RELAY_PROJECT).agy_usage(timeout=timeout)


def local_orca_account_list(*, timeout: float = DEFAULT_TIMEOUT_S) -> dict:
    """Run one unprivileged sanitized local ``orca-ide account list --json`` read (for non-root seats)."""
    from om_orca_names import local_orca_env

    if not _finite_number(timeout) or not AGY_TIMEOUT_MIN_S <= timeout <= AGY_TIMEOUT_MAX_S:
        raise ValueError('local_orca_account_list timeout must be a finite number in 0.001..60 seconds.')
    try:
        proc = subprocess.run(
            ['orca-ide', 'account', 'list', '--json'],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=local_orca_env(),
            timeout=float(timeout),
        )
    except subprocess.TimeoutExpired:
        return {'ok': False, 'code': 'timeout'}
    except OSError:
        return {'ok': False, 'code': 'read_failed'}
    raw = proc.stdout
    if not isinstance(raw, (bytes, bytearray)) or not raw.strip() or len(raw) > LOCAL_OUTPUT_MAX_BYTES:
        return {'ok': False, 'code': 'bad_response' if proc.returncode == 0 else 'orca_error'}
    try:
        payload = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {'ok': False, 'code': 'bad_response' if proc.returncode == 0 else 'orca_error'}
    if not isinstance(payload, dict):
        return {'ok': False, 'code': 'bad_response'}
    if proc.returncode != 0 and payload.get('ok') is not False:
        return {'ok': False, 'code': 'orca_error'}
    return payload


def local_agy_usage(*, timeout: float = DEFAULT_TIMEOUT_S) -> dict:
    """Run one unprivileged sanitized local ``agy usage --json`` read (for non-root seats)."""
    from om_orca_names import local_orca_env
    from om_toolchain import AGY_NO_UPDATE

    if not _finite_number(timeout) or not AGY_TIMEOUT_MIN_S <= timeout <= AGY_TIMEOUT_MAX_S:
        raise ValueError('local_agy_usage timeout must be a finite number in 0.001..60 seconds.')
    env = local_orca_env()
    k, v = AGY_NO_UPDATE.split('=', 1)
    env[k] = v
    argv = [str(c.HOME / '.local/bin/agy'), 'usage', '--json']
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=float(timeout),
        )
    except subprocess.TimeoutExpired:
        return {'ok': False, 'code': 'timeout'}
    except OSError:
        return {'ok': False, 'code': 'read_failed'}
    if proc.returncode != 0:
        return {'ok': False, 'code': 'agy_error'}
    raw = proc.stdout
    if not isinstance(raw, (bytes, bytearray)) or not raw.strip() or len(raw) > LOCAL_OUTPUT_MAX_BYTES:
        return {'ok': False, 'code': 'bad_response'}
    try:
        payload = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {'ok': False, 'code': 'bad_response'}
    return payload if isinstance(payload, dict) else {'ok': False, 'code': 'bad_response'}


def _agy_pools_needing_fallback(snapshot: dict) -> list[str]:
    if not isinstance(snapshot, dict) or snapshot.get('ok') is not True:
        return []
    pools = snapshot.get('pools')
    if not isinstance(pools, dict):
        return list(AGY_POOLS)
    return [
        pool for pool in AGY_POOLS
        if not isinstance(pools.get(pool), dict) or pools[pool].get('state') in ('missing', 'stale')
    ]


def _agy_pool_usable(agy_doc: dict | None, pool: str) -> bool:
    if not isinstance(agy_doc, dict) or agy_doc.get('status') != 'ok' or agy_doc.get('stale'):
        return False
    grp = (agy_doc.get('groups') or {}).get(pool)
    if not isinstance(grp, dict):
        return False
    weekly = grp.get('weekly')
    return isinstance(weekly, dict) and weekly.get('expired') is False


def _apply_agy_pool_fallback(orca_agy: dict, agy_doc: dict | None, selected_pools: list[str]) -> dict:
    selected = [p for p in AGY_POOLS if p in selected_pools]
    if not selected or not isinstance(agy_doc, dict):
        return orca_agy
    if len(selected) == len(AGY_POOLS):
        return agy_doc
    orca_has_state = isinstance(orca_agy, dict) and not (
        orca_agy.get('state') == 'missing' and orca_agy.get('status') is None
    )
    if not orca_has_state:
        return agy_doc

    merged = dict(orca_agy)
    fb = {
        'pools': selected,
        'provider': agy_doc,
    }
    if not merged.get('available') and any(_agy_pool_usable(agy_doc, pool) for pool in selected):
        fb['base_state'] = merged['state']
        fb['base_stale'] = merged['stale']
        fb['base_code'] = merged['code']
        if merged.get('source') in _ALLOWED_AGY_SOURCES:
            fb['base_source'] = merged['source']
        merged['state'] = 'ok'
        merged['available'] = True
        merged['stale'] = False
        merged['code'] = None
        merged['source'] = AGY_SOURCE
    merged['native_fallback'] = fb
    return merged


def fetch_rate_limits(*, now: float | None = None, fresh_window_s: float = FRESH_WINDOW_S,
                      timeout: float = DEFAULT_TIMEOUT_S, native=None, runner=None,
                      agy_runner=None, history_samples: list[dict] | None = None,
                      state_dir: pathlib.Path | str | None = None) -> dict:
    """Fetch and parse one live Orca account rate-limit snapshot (with per-pool agy-usage fallback)."""
    started = time.monotonic()
    deadline = started + float(timeout)
    clock = _read_clock(now, started=started)
    try:
        if runner is not None:
            payload = runner()
        elif native is not None:
            payload = native.orca('account', 'list', timeout=timeout, bounded_read=True)
        else:
            payload = _default_orca_read(timeout=timeout)
    except TimeoutError:
        return _error_snapshot(now=clock(), state='error', code='timeout')
    except Exception:
        return _error_snapshot(now=clock(), state='error', code='read_failed')
    snapshot = parse_rate_limits(payload, now=clock(), fresh_window_s=fresh_window_s)
    needed = _agy_pools_needing_fallback(snapshot)
    if needed:
        remaining = deadline - time.monotonic()
        if remaining >= AGY_TIMEOUT_MIN_S:
            agy_timeout = min(remaining, AGY_TIMEOUT_MAX_S)
            agy_payload = None
            try:
                if agy_runner is not None:
                    agy_payload = agy_runner()
                elif native is not None:
                    agy_payload = native.agy_usage(timeout=agy_timeout)
                elif runner is None:
                    agy_payload = _default_agy_read(timeout=agy_timeout)
            except Exception:
                agy_payload = None
            agy_ts = clock()
            agy_doc = parse_agy_usage(agy_payload, now=agy_ts, fresh_window_s=fresh_window_s)
            _, agy_invalid_pools = _extract_agy_usage_buckets(agy_payload)
            fillable = [pool for pool in needed if _agy_pool_usable(agy_doc, pool)]
            if fillable:
                eval_ts = max(snapshot['read_at'], agy_ts)
                merged_agy = _apply_agy_pool_fallback(snapshot['providers']['antigravity'], agy_doc, fillable)
                if agy_invalid_pools:
                    merged_agy = dict(merged_agy)
                    merged_agy['invalid_bucket_pools'] = sorted(
                        set(merged_agy.get('invalid_bucket_pools') or ()) | agy_invalid_pools
                    )
                providers = dict(snapshot['providers'], antigravity=merged_agy)
                snapshot = _finalize_snapshot(providers, eval_ts)
            elif agy_invalid_pools:
                merged_agy = dict(snapshot['providers']['antigravity'])
                merged_agy['invalid_bucket_pools'] = sorted(
                    set(merged_agy.get('invalid_bucket_pools') or ()) | agy_invalid_pools
                )
                providers = dict(snapshot['providers'], antigravity=merged_agy)
                snapshot = _finalize_snapshot(providers, snapshot['read_at'])
    if history_samples is not None:
        snapshot = _apply_agy_post_reset_full(snapshot, history_samples, now=snapshot['read_at'])
    elif state_dir is not None:
        snapshot = _apply_agy_post_reset_from_dir(snapshot, pathlib.Path(state_dir), now=snapshot['read_at'])
    return snapshot


def _last_recorded_resets(samples: list[dict]) -> dict[str, float]:
    """Return the latest valid recorded ``resets_at`` per AGY pool from bounded history."""
    latest: dict[str, tuple[float, float]] = {}
    for row in samples:
        if not isinstance(row, dict):
            continue
        pools = row.get('pools')
        if not isinstance(pools, dict):
            continue
        for pool in AGY_POOLS:
            pt = pools.get(pool)
            if not isinstance(pt, dict):
                continue
            updated_at = pt.get('updated_at')
            resets_at = pt.get('resets_at')
            if not _epoch_seconds(updated_at) or not _epoch_seconds(resets_at):
                continue
            prev = latest.get(pool)
            if prev is None or (updated_at, resets_at) >= prev:
                latest[pool] = (float(updated_at), float(resets_at))
    return {pool: resets_at for pool, (_, resets_at) in latest.items()}


def _agy_pools_missing_bucket(snapshot: dict) -> bool:
    if not isinstance(snapshot, dict) or snapshot.get('ok') is not True:
        return False
    pools = snapshot.get('pools')
    providers = snapshot.get('providers')
    if not isinstance(pools, dict) or not isinstance(providers, dict):
        return False
    agy = providers.get('antigravity')
    has_fb = isinstance(agy, dict) and isinstance(agy.get('native_fallback'), dict)
    for pool in AGY_POOLS:
        entry = pools.get(pool)
        if not isinstance(entry, dict):
            continue
        if entry.get('state') == 'missing' and entry.get('code') == 'window_missing':
            return True
        if has_fb and entry.get('state') == 'stale':
            return True
    return False


def _apply_agy_post_reset_full(snapshot: dict, samples: list[dict], *, now: float) -> dict:
    """Report a missing AGY pool as full (window not started) once its last recorded reset has passed."""
    if not isinstance(snapshot, dict) or snapshot.get('ok') is not True or not samples:
        return snapshot
    providers = snapshot.get('providers')
    pools = snapshot.get('pools')
    if not isinstance(providers, dict) or not isinstance(pools, dict):
        return snapshot
    agy = providers.get('antigravity')
    if not isinstance(agy, dict):
        return snapshot
    last_resets = _last_recorded_resets(samples)
    if not last_resets:
        return snapshot

    fb = agy.get('native_fallback')
    fb_prov = fb.get('provider') if isinstance(fb, dict) and isinstance(fb.get('provider'), dict) else None
    fb_fresh = bool(
        fb_prov is not None
        and fb_prov.get('status') == 'ok'
        and fb_prov.get('stale') is False
        and _epoch_seconds(fb_prov.get('updated_at'))
    )

    new_agy = None
    new_fb = None
    new_fb_prov = None
    changed = False

    for pool in AGY_POOLS:
        last_reset = last_resets.get(pool)
        if last_reset is None or last_reset > now:
            continue
        pool_entry = pools.get(pool)
        if not isinstance(pool_entry, dict):
            continue
        src_doc = _agy_pool_provider(agy, pool)
        src_invalid = (
            isinstance(src_doc, dict)
            and (src_doc.get('invalid_buckets') is True
                 or pool in (src_doc.get('invalid_bucket_pools') or ()))
        )
        fb_invalid = (
            fb_prov is not None
            and (fb_prov.get('invalid_buckets') is True
                 or pool in (fb_prov.get('invalid_bucket_pools') or ()))
        )
        if src_invalid or fb_invalid:
            continue
        use_base = (
            pool_entry.get('state') == 'missing'
            and pool_entry.get('code') == 'window_missing'
            and pool_entry.get('weekly') is None
            and isinstance(src_doc, dict)
            and src_doc.get('status') == 'ok'
            and src_doc.get('stale') is False
            and _epoch_seconds(src_doc.get('updated_at'))
            and last_reset <= src_doc['updated_at']
        )
        use_fb = (
            not use_base
            and fb_fresh
            and pool_entry.get('state') in ('missing', 'stale')
            and ((fb_prov.get('groups') or {}).get(pool) or {}).get('weekly') is None
            and last_reset <= fb_prov['updated_at']
        )
        if not use_base and not use_fb:
            continue

        weekly = {
            'used_percent': 0.0,
            'remaining_percent': 100.0,
            'window_minutes': WEEKLY_WINDOW_MINUTES,
            'resets_at': None,
            'expired': False,
            'window_not_started': True,
        }
        canonical_group = _AGY_POOL_GROUP_NAMES[pool]
        if new_agy is None:
            new_agy = dict(agy)
            new_agy['groups'] = {
                p: dict((agy.get('groups') or {}).get(p) or {'group': None, 'weekly': None, 'session': None})
                for p in AGY_POOLS
            }
        if use_fb:
            if new_fb is None:
                new_fb = dict(fb)
                new_fb['pools'] = list(fb.get('pools') or [])
                new_fb_prov = dict(fb_prov)
                new_fb_prov['groups'] = {
                    p: dict((fb_prov.get('groups') or {}).get(p) or {'group': None, 'weekly': None, 'session': None})
                    for p in AGY_POOLS
                }
                new_fb['provider'] = new_fb_prov
                new_agy['native_fallback'] = new_fb
            if pool not in new_fb['pools']:
                new_fb['pools'].append(pool)
            grp = new_fb_prov['groups'][pool]
            grp['group'] = grp.get('group') or canonical_group
            grp['weekly'] = weekly
        else:
            grp = new_agy['groups'][pool]
            grp['group'] = grp.get('group') or canonical_group
            grp['weekly'] = weekly
            if new_agy.get('state') == 'missing' and new_agy.get('code') == 'window_missing':
                new_agy['state'] = 'ok'
                new_agy['available'] = True
                new_agy['stale'] = False
                new_agy['code'] = None
            cur_fb = new_agy.get('native_fallback')
            if (isinstance(cur_fb, dict)
                    and cur_fb.get('base_state') == 'missing'
                    and cur_fb.get('base_code') == 'window_missing'):
                if new_fb is None:
                    new_fb = dict(cur_fb)
                    new_agy['native_fallback'] = new_fb
                new_fb['base_state'] = 'ok'
                new_fb['base_stale'] = False
                new_fb['base_code'] = None
        changed = True

    if not changed:
        return snapshot
    return _finalize_snapshot(dict(providers, antigravity=new_agy), snapshot['read_at'])


def _apply_agy_post_reset_from_dir(snapshot: dict | None, root: pathlib.Path, *, now: float,
                                   observed_tokens: dict | None = None) -> dict | None:
    if snapshot is None or not _agy_pools_missing_bucket(snapshot):
        return snapshot
    samples, _ = _load_history(root / HISTORY_NAME, observed_tokens=observed_tokens)
    return _apply_agy_post_reset_full(snapshot, samples, now=now)


def record_token(path: pathlib.Path) -> str:
    try:
        info = path.stat()
    except OSError:
        return f'{path.name}:absent'
    return f'{path.name}:{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}:{info.st_mtime_ns}:{info.st_size}'


def _record_observed_token(observed_tokens: dict | None, name: str, token: str) -> None:
    if observed_tokens is None:
        return
    prev = observed_tokens.get(name)
    if prev is None or prev == token:
        observed_tokens[name] = token
    else:
        observed_tokens[name] = f'{prev}:changed'


def _read_record(path: pathlib.Path, observed_tokens: dict | None):
    if observed_tokens is None:
        return st.read_json(path)
    before = record_token(path)
    try:
        return st.read_json(path)
    finally:
        # A racing replacement leaves an unmatched token, prompting another build.
        after = record_token(path)
        token = before if before == after else f'{before}:changed'
        _record_observed_token(observed_tokens, path.name, token)


def _read_cache_doc(cache_path: pathlib.Path, *, observed_tokens: dict | None = None) -> dict | None:
    try:
        doc = _read_record(cache_path, observed_tokens)
    except (OSError, ValueError, st.StoreError):
        return None
    if (not isinstance(doc, dict) or doc.get('schema') != CACHE_SCHEMA
            or not _epoch_seconds(doc.get('fetched_at'))
            or not isinstance(doc.get('snapshot'), dict)):
        return None
    return doc


def merge_quota_refresh(cached: dict, live: dict) -> dict:
    """Keep live quota evidence while filling unreadable fallback pools from cache."""
    codex = live['pools']['codex']
    failure = None
    if not codex['available']:
        failure = codex['code'] or live['code'] or 'window_unreadable'
    if not live['ok']:
        return dict(cached, codex_refresh_failure=failure)

    providers = dict(live['providers'])
    pools = dict(live['pools'])
    for name in ('claude-max', *AGY_POOLS):
        pool = pools[name]
        provider = pool['provider']
        session = pool['session']
        if (providers[provider]['status'] == 'rate_limited' or pool['available']
                or (not pool['stale'] and session and not session['expired'])):
            continue
        pools[name] = cached['pools'][name]
        if not providers[provider]['available']:
            providers[provider] = cached['providers'][provider]
    return dict(live, providers=providers, pools=pools, codex_refresh_failure=failure)


def read_shared_quota(*, quota_reader=None, now: float | None = None,
                      timeout: float = DEFAULT_TIMEOUT_S,
                      refresh_expired_codex: bool = False):
    """Read shared cached quota, with an optional one-shot live refresh for route selection."""
    if callable(quota_reader):
        return quota_reader()
    cached = read_cached_quota(now=now)
    cached_ok = isinstance(cached, dict) and cached.get('ok') is True
    cached_weekly = cached['pools']['codex'].get('weekly') if cached_ok else None
    refresh_expired = refresh_expired_codex and cached_weekly and cached_weekly['expired']
    if cached_ok and cached.get('stale') is not True and not refresh_expired:
        return cached
    try:
        if os.geteuid() != 0:
            deadline = time.monotonic() + float(timeout)

            def _rem():
                return max(AGY_TIMEOUT_MIN_S, min(AGY_TIMEOUT_MAX_S, deadline - time.monotonic()))

            live = fetch_rate_limits(
                now=now,
                timeout=timeout,
                runner=lambda: local_orca_account_list(timeout=_rem()),
                agy_runner=lambda: local_agy_usage(timeout=_rem()),
                state_dir=STATE_DIR,
            )
        else:
            live = fetch_rate_limits(now=now, timeout=timeout, state_dir=STATE_DIR)
    except Exception:
        if not refresh_expired:
            return cached
        return dict(cached, codex_refresh_failure='read_failed')

    if refresh_expired:
        return merge_quota_refresh(cached, live)
    if refresh_expired_codex and live['pools']['codex']['code'] == 'window_expired':
        return dict(live, codex_refresh_failure='window_expired')
    return live


def read_cached_quota(*, now: float | None = None, state_dir: pathlib.Path | str | None = None,
                      fresh_window_s: float = FRESH_WINDOW_S,
                      observed_tokens: dict | None = None) -> dict | None:
    """Pure file read of the shared cache with live staleness/expiry recomputed (zero subprocesses)."""
    root = pathlib.Path(state_dir) if state_dir is not None else STATE_DIR
    doc = _read_cache_doc(root / CACHE_NAME, observed_tokens=observed_tokens)
    ts = time.time() if now is None else float(now)
    if doc is None or doc['fetched_at'] > ts + TIME_FORWARD_SKEW:
        return None
    eval_ts = max(ts, doc['fetched_at'])
    refreshed = _refresh_snapshot_clock(doc['snapshot'], now=eval_ts, fresh_window_s=fresh_window_s)
    if refreshed is None:
        return None
    refreshed = _apply_agy_post_reset_from_dir(refreshed, root, now=eval_ts, observed_tokens=observed_tokens)
    refreshed['cached'] = True
    refreshed['fetched_at'] = float(doc['fetched_at'])
    return refreshed


# ---------- bounded rotating hourly history ----------

def _hour_and_day(ts: float) -> tuple[str, str]:
    local = dt.datetime.fromtimestamp(ts, CHINA)
    return local.strftime('%Y-%m-%dT%H'), local.strftime('%Y-%m-%d')


def _sample_point(window: dict | None, updated_at: float | None, now: float) -> dict | None:
    if not isinstance(window, dict) or window.get('expired') is not False:
        return None
    return _valid_history_point(dict(window, updated_at=updated_at), now)


def _snapshot_to_sample(snapshot: dict, *, now: float) -> dict | None:
    if not isinstance(snapshot, dict) or snapshot.get('ok') is not True:
        return None
    pools_in = snapshot.get('pools') if isinstance(snapshot.get('pools'), dict) else {}
    pools_out = {}
    for pool in POOLS:
        entry = pools_in.get(pool)
        if not isinstance(entry, dict) or entry.get('available') is not True:
            continue
        point = _sample_point(entry.get('weekly'), entry.get('updated_at'), now)
        if point is not None:
            pools_out[pool] = point
    claude = (snapshot.get('providers') or {}).get('claude')
    fable_point = None
    if isinstance(claude, dict) and claude.get('status') == 'ok' and not claude.get('stale'):
        fable_point = _sample_point(claude.get('fable_weekly'), claude.get('updated_at'), now)
    if not pools_out and fable_point is None:
        return None
    hour_key, day_key = _hour_and_day(now)
    return {
        'hour': hour_key,
        'day': day_key,
        'sampled_at': float(now),
        'pools': pools_out,
        'fable_weekly': fable_point,
    }


def _valid_history_point(point, sampled_at: float) -> dict | None:
    if not isinstance(point, dict):
        return None
    used = point.get('used_percent')
    resets_at = point.get('resets_at')
    updated_at = point.get('updated_at')
    if (not _finite_number(used) or not 0 <= used <= 100
            or not _epoch_seconds(resets_at) or not _epoch_seconds(updated_at)):
        return None
    # A row may retain a provider from an earlier poll during the same stored hour.
    if (not sampled_at - 3600 - FRESH_WINDOW_S <= updated_at <= sampled_at + TIME_FORWARD_SKEW
            or not updated_at < resets_at <= updated_at + MAX_RESET_HORIZON_S):
        return None
    return {
        'used_percent': float(used),
        'resets_at': float(resets_at),
        'updated_at': float(updated_at),
    }


def _valid_history_sample(row) -> dict | None:
    if not isinstance(row, dict):
        return None
    hour_key = row.get('hour')
    day_key = row.get('day')
    sampled_at = row.get('sampled_at')
    if not _epoch_seconds(sampled_at) or (hour_key, day_key) != _hour_and_day(sampled_at):
        return None
    raw_pools = row.get('pools')
    if not isinstance(raw_pools, dict):
        return None
    pools_clean = {}
    for pool in POOLS:
        if pool in raw_pools:
            pt = _valid_history_point(raw_pools[pool], sampled_at)
            if pt is None:
                return None
            pools_clean[pool] = pt
    fable = row.get('fable_weekly')
    fable_clean = _valid_history_point(fable, sampled_at)
    if (fable is not None and fable_clean is None) or (not pools_clean and fable_clean is None):
        return None
    return {
        'hour': hour_key,
        'day': day_key,
        'sampled_at': float(sampled_at),
        'pools': pools_clean,
        'fable_weekly': fable_clean,
    }


def _load_history(path: pathlib.Path, *, observed_tokens: dict | None = None) -> tuple[list[dict], str | None]:
    try:
        doc = _read_record(path, observed_tokens)
    except FileNotFoundError:
        return [], 'missing'
    except (OSError, ValueError, st.StoreError):
        return [], 'invalid'
    if not isinstance(doc, dict) or doc.get('schema') != HISTORY_SCHEMA or not isinstance(doc.get('samples'), list):
        return [], 'invalid'
    by_hour = {}
    for row in doc['samples']:
        clean = _valid_history_sample(row)
        if clean is None:
            return [], 'invalid'
        prev = by_hour.get(clean['hour'])
        if prev is None or clean['sampled_at'] >= prev['sampled_at']:
            by_hour[clean['hour']] = clean
    samples = [by_hour[k] for k in sorted(by_hour)]
    return samples, None


def _rotate_samples(samples: list[dict], *, now: float, max_days: int = HISTORY_MAX_DAYS,
                    max_samples: int = HISTORY_MAX_SAMPLES) -> list[dict]:
    today = dt.datetime.fromtimestamp(now, CHINA).date()
    cutoff_day = (today - dt.timedelta(days=max(1, max_days) - 1)).isoformat()
    kept = [s for s in samples if cutoff_day <= s['day'] <= today.isoformat()]
    kept.sort(key=lambda s: s['hour'])
    if len(kept) > max_samples:
        kept = kept[-max_samples:]
    return kept


def _record_history_locked(history_path: pathlib.Path, snapshot: dict, *, now: float,
                           max_days: int = HISTORY_MAX_DAYS, max_samples: int = HISTORY_MAX_SAMPLES,
                           existing_samples: list[dict] | None = None) -> bool:
    sample = _snapshot_to_sample(snapshot, now=now)
    if sample is None:
        return False
    samples = existing_samples if existing_samples is not None else _load_history(history_path)[0]
    by_hour = {row['hour']: row for row in samples}
    existing = by_hour.get(sample['hour'])
    if existing is None:
        by_hour[sample['hour']] = sample
    elif sample['sampled_at'] >= existing['sampled_at']:
        merged_pools = dict(existing['pools'])
        for pool, pt in sample['pools'].items():
            prev_pt = merged_pools.get(pool)
            if prev_pt is None or pt['updated_at'] >= prev_pt['updated_at']:
                merged_pools[pool] = pt
        prev_fable = existing['fable_weekly']
        new_fable = sample['fable_weekly']
        if new_fable is None:
            merged_fable = prev_fable
        elif prev_fable is None or new_fable['updated_at'] >= prev_fable['updated_at']:
            merged_fable = new_fable
        else:
            merged_fable = prev_fable
        by_hour[sample['hour']] = {
            'hour': sample['hour'],
            'day': sample['day'],
            'sampled_at': sample['sampled_at'],
            'pools': merged_pools,
            'fable_weekly': merged_fable,
        }
    rotated = _rotate_samples(list(by_hour.values()), now=now, max_days=max_days, max_samples=max_samples)
    doc = {
        'schema': HISTORY_SCHEMA,
        'updated_at': float(now),
        'max_days': max_days,
        'max_samples': max_samples,
        'samples': rotated,
    }
    st.write_atomic(history_path, st.canonical(doc), mode=0o600)
    return True


def read_quota(*, now: float | None = None, state_dir: pathlib.Path | str | None = None,
               cache_ttl_s: float = DEFAULT_CACHE_TTL_S, fresh_window_s: float = FRESH_WINDOW_S,
               force_refresh: bool = False, record_history: bool = True,
               timeout: float = DEFAULT_TIMEOUT_S, native=None, runner=None,
               agy_runner=None, lock_timeout: float | None = None,
               observed_tokens: dict | None = None) -> dict:
    """Shared cached reader for Orca account quota with bounded hourly history rotation.

    Uses ``c.lock`` and ``st.write_atomic`` under root-managed monitoring state so concurrent
    callers share one local Orca call (including failed reads during the TTL) and never
    corrupt or regress cache or history files.
    """
    clock = _read_clock(now)
    root = pathlib.Path(state_dir) if state_dir is not None else STATE_DIR
    cache_path = root / CACHE_NAME
    history_path = root / HISTORY_NAME
    lock_path = root / LOCK_NAME

    def _fresh_cache() -> dict | None:
        if force_refresh or cache_ttl_s <= 0:
            return None
        doc = _read_cache_doc(cache_path, observed_tokens=observed_tokens)
        if doc is None:
            return None
        check_ts = clock()
        fetched_at = float(doc['fetched_at'])
        # Allow a caller that queued behind a slightly later caller (within TTL/skew) to reuse
        # that newer cache entry instead of rejecting it as future and overwriting fetched_at.
        max_ahead = min(float(cache_ttl_s), float(TIME_FORWARD_SKEW))
        if not (-max_ahead <= check_ts - fetched_at < cache_ttl_s):
            return None
        eval_ts = max(check_ts, fetched_at)
        refreshed = _refresh_snapshot_clock(doc['snapshot'], now=eval_ts, fresh_window_s=fresh_window_s)
        if refreshed is None:
            return None
        refreshed = _apply_agy_post_reset_from_dir(refreshed, root, now=eval_ts, observed_tokens=observed_tokens)
        refreshed['cached'] = True
        refreshed['fetched_at'] = fetched_at
        return refreshed

    cached = _fresh_cache()
    if cached is not None:
        return cached

    root.mkdir(parents=True, exist_ok=True)
    wait = timeout + CACHE_WRITE_GRACE_S if lock_timeout is None else lock_timeout
    with c.lock(str(lock_path), timeout=wait):
        cached = _fresh_cache()
        if cached is not None:
            return cached
        snapshot = fetch_rate_limits(
            now=None if now is None else clock(),
            fresh_window_s=fresh_window_s,
            timeout=timeout,
            native=native,
            runner=runner,
            agy_runner=agy_runner,
        )
        ts = snapshot['read_at']
        loaded_samples = None
        if _agy_pools_missing_bucket(snapshot):
            loaded_samples, _ = _load_history(history_path, observed_tokens=observed_tokens)
            snapshot = _apply_agy_post_reset_full(snapshot, loaded_samples, now=ts)
        cache_doc = {
            'schema': CACHE_SCHEMA,
            'fetched_at': ts,
            'snapshot': snapshot,
        }
        st.write_atomic(cache_path, st.canonical(cache_doc), mode=0o600)
        if observed_tokens is not None:
            observed_tokens[CACHE_NAME] = record_token(cache_path)
        if snapshot['ok'] and record_history:
            wrote_history = _record_history_locked(history_path, snapshot, now=ts, existing_samples=loaded_samples)
            if wrote_history and observed_tokens is not None:
                observed_tokens[HISTORY_NAME] = record_token(history_path)
        return dict(snapshot, cached=False, fetched_at=ts)


def _same_window(prev_reset: float, curr_reset: float, *, prev_at: float, curr_at: float) -> tuple[bool, str | None]:
    if prev_reset <= curr_at:
        return False, 'window_reset'
    if curr_reset <= prev_at:
        return False, 'reset_ambiguity'
    if abs(curr_reset - prev_reset) <= RESET_MATCH_TOLERANCE_S:
        return True, None
    return False, 'reset_ambiguity'


def _group_provider_point_groups(samples: list[dict], extractor) -> list[tuple[float, dict | None, list[dict]]]:
    """Group raw provider readings by `updated_at` in time order, retaining all raw readings per group."""
    grouped: dict[float, list[dict]] = {}
    for row in samples:
        point = extractor(row)
        if not isinstance(point, dict) or not _epoch_seconds(point.get('updated_at')):
            continue
        grouped.setdefault(float(point['updated_at']), []).append(point)
    entries: list[tuple[float, dict | None, list[dict]]] = []
    for at in sorted(grouped):
        readings = sorted(grouped[at], key=lambda p: (p['resets_at'], p['used_percent']))
        agree = (len({p['used_percent'] for p in readings}) == 1
                 and readings[-1]['resets_at'] - readings[0]['resets_at'] <= RESET_MATCH_TOLERANCE_S)
        entries.append((at, readings[0] if agree else None, readings))
    return entries


def _group_provider_points(samples: list[dict], extractor) -> list[tuple[float, dict | None]]:
    """One entry per provider timestamp, in time order, independent of stored row order.

    Rows can retain the same provider reading for several stored hours, so equal `updated_at` values are grouped
    before any step is calculated. Matching readings count once. Readings that disagree at one instant (a different
    value, or a reset more than the match tolerance apart) are unknown, not a choice: that entry carries no point.
    """
    return [(at, point) for at, point, _ in _group_provider_point_groups(samples, extractor)]


def _accumulate_series(samples: list[dict], extractor) -> dict[str, dict]:
    """Build per-day summaries for one pool/series using provider timestamps without delta fiction."""
    entries = _group_provider_points(samples, extractor)

    per_day: dict[str, dict] = {}
    prev_point: dict | None = None
    prev_day: str | None = None
    prev_at: float | None = None
    distrust_next = False

    for point_at, point in entries:
        day = dt.datetime.fromtimestamp(point_at, CHINA).date().isoformat()
        conflict = point is None

        bucket = per_day.get(day)
        if bucket is None:
            bucket = {
                'samples': 0,
                'start_used_percent': None,
                'end_used_percent': None,
                'delta_used_percent': None,
                'window_reset': False,
                'midnight_gap': False,
                'negative_step': False,
                'reset_ambiguity': False,
                'ambiguous': False,
                '_gap_reasons': set(),
                'resets_at': None,
                'coverage_gap': False,
                '_gap_spans': [],
                '_delta_acc': Decimal('0'),
                '_has_delta': False,
            }
            per_day[day] = bucket

        bucket['samples'] += 1
        if conflict:
            # Which of the conflicting readings is right is unknown: neither is used as a value, and both
            # intervals that touch this instant are excluded. Every other segment of the day still counts.
            bucket['reset_ambiguity'] = True
            bucket['ambiguous'] = True
            bucket['_gap_reasons'].add('reset_ambiguity')
        else:
            if bucket['start_used_percent'] is None:
                bucket['start_used_percent'] = point['used_percent']
            bucket['end_used_percent'] = point['used_percent']
            bucket['resets_at'] = point['resets_at']

        if prev_at is not None:
            same_day = prev_day == day
            if not same_day:
                bucket['midnight_gap'] = True
                bucket['_gap_reasons'].add('midnight_gap')
            skipped, distrust_next = distrust_next, False
            if point_at - prev_at > HISTORY_INTERVAL_MAX_S:
                # No reading for this pool across the run: a gap. Both ends keep their own valid segments.
                span = [prev_at, point_at]
                for gap_day in {prev_day, day}:
                    per_day[gap_day]['coverage_gap'] = True
                    per_day[gap_day]['_gap_reasons'].add('coverage_gap')
                    if len(per_day[gap_day]['_gap_spans']) < HISTORY_GAP_SPANS_MAX:
                        per_day[gap_day]['_gap_spans'].append(span)
            elif conflict or prev_point is None:
                pass
            else:
                same, reset_reason = _same_window(
                    prev_point['resets_at'], point['resets_at'], prev_at=prev_at, curr_at=point_at,
                )
                if same:
                    step = Decimal(str(point['used_percent'])) - Decimal(str(prev_point['used_percent']))
                    if step < 0:
                        # Only this drop and the recovery from it are unusable; the rest of the day still counts.
                        bucket['negative_step'] = True
                        bucket['ambiguous'] = True
                        bucket['_gap_reasons'].add('negative_step')
                        distrust_next = True
                    elif same_day and not skipped:
                        bucket['_delta_acc'] += step
                        bucket['_has_delta'] = True
                else:
                    bucket['window_reset'] = True
                    if reset_reason == 'reset_ambiguity':
                        bucket['reset_ambiguity'] = True
                        bucket['ambiguous'] = True
                        bucket['_gap_reasons'].add('reset_ambiguity')

        prev_point = point
        prev_day = day
        prev_at = point_at

    result = {}
    for day, bucket in per_day.items():
        delta = float(bucket['_delta_acc']) if bucket['_has_delta'] else None
        result[day] = {
            'samples': bucket['samples'],
            'start_used_percent': bucket['start_used_percent'],
            'end_used_percent': bucket['end_used_percent'],
            'delta_used_percent': delta,
            'window_reset': bucket['window_reset'],
            'midnight_gap': bucket['midnight_gap'],
            'negative_step': bucket['negative_step'],
            'reset_ambiguity': bucket['reset_ambiguity'],
            'ambiguous': bucket['ambiguous'],
            'gap_reasons': sorted(bucket['_gap_reasons']),
            'coverage_gap': bucket['coverage_gap'],
            'gap_spans': bucket['_gap_spans'],
            'resets_at': bucket['resets_at'],
        }
    return result


def summarize_daily_usage(samples: list[dict], *, days: int = HISTORY_MAX_DAYS,
                          now: float | None = None) -> list[dict]:
    """Pure in-memory per-day usage rollup from hourly samples (provider timestamps, no delta fiction)."""
    return _daily_rollup(samples, days=days, now=now)[0]


def _daily_rollup(samples: list[dict], *, days: int, now: float | None) -> tuple[list[dict], int]:
    ordered = sorted(samples, key=lambda s: s['hour'])
    if not ordered:
        return [], 0
    pool_series = {
        pool: _accumulate_series(ordered, lambda row, p=pool: row['pools'].get(p))
        for pool in POOLS
    }
    fable_series = _accumulate_series(ordered, lambda row: row.get('fable_weekly'))

    day_meta: dict[str, dict] = {}
    pool_hours: dict[tuple[str, str], set] = {}
    for row in ordered:
        for pool, point in (*((p, row['pools'].get(p)) for p in POOLS), ('fable', row.get('fable_weekly'))):
            if not isinstance(point, dict) or not _epoch_seconds(point.get('updated_at')):
                continue
            pt_hour, pt_day = _hour_and_day(point['updated_at'])
            meta = day_meta.setdefault(pt_day, {'sample_hours': set(), 'provider_hours': set(),
                                                'first_hour': pt_hour, 'last_hour': pt_hour})
            meta['first_hour'] = min(meta['first_hour'], pt_hour)
            meta['last_hour'] = max(meta['last_hour'], pt_hour)
            # Stored sampler hours are the day's sample count only. A row can hold an earlier provider reading
            # (a cached previous-day timestamp in the next day's first row), so coverage is measured in the
            # provider's own China hours on the provider's own date.
            meta['sample_hours'].add(row['hour'])
            if pool != 'fable':
                meta['provider_hours'].add(pt_hour)
                pool_hours.setdefault((pool, pt_day), set()).add(pt_hour)

    all_days = sorted(day_meta)
    if now is not None:
        today = dt.datetime.fromtimestamp(float(now), CHINA).date()
        today_key = today.isoformat()
        cutoff_day = (today - dt.timedelta(days=max(1, days) - 1)).isoformat()
        all_days = [d for d in all_days if cutoff_day <= d <= today_key]
    elif days > 0 and len(all_days) > days:
        all_days = all_days[-days:]

    out = []
    for day in all_days:
        meta = day_meta[day]
        # A pool read in fewer of the day's provider hours than the other pools was unobserved for the rest.
        pools_day = {
            pool: dict(pool_series[pool][day],
                       partial_coverage=bool(pool_series[pool][day]['coverage_gap']
                                             or pool_hours.get((pool, day), set()) < meta['provider_hours']))
            for pool in POOLS
            if day in pool_series[pool]
        }
        out.append({
            'day': day,
            'sample_count': len(meta['sample_hours']),
            'first_hour': meta['first_hour'],
            'last_hour': meta['last_hour'],
            'pools': pools_day,
            'fable_weekly': fable_series.get(day),
        })
    hours = {hour for day in all_days for hour in day_meta[day]['sample_hours']}
    return out, len(hours)


def _format_china_dow_clock(ts: float) -> str:
    local = dt.datetime.fromtimestamp(float(ts), CHINA)
    return f'{_CHINA_DOW[local.weekday()]} {local:%H:%M}'


def _format_forecast_before(seconds: float) -> str:
    if not _finite_number(seconds) or seconds <= 0:
        return '0m'
    mins = round(float(seconds) / 60.0)
    if mins <= 0:
        return '0m'
    hours, rem = divmod(mins, 60)
    if hours >= 24:
        return f'{round(float(seconds) / 3600.0)}h'
    if hours > 0:
        return f'{hours}h {rem}m' if rem > 0 else f'{hours}h'
    return f'{rem}m'


def _pool_provider_name(pool: str) -> str | None:
    if pool == 'claude-max':
        return 'claude'
    if pool == 'codex':
        return 'codex'
    if pool in AGY_POOLS:
        return 'antigravity'
    return None


def _current_pool_point(snapshot: dict | None, pool: str, *, now: float,
                        fresh_window_s: float = FRESH_WINDOW_S) -> dict | None:
    if not isinstance(snapshot, dict) or snapshot.get('ok') is not True:
        return None
    if not _epoch_seconds(now):
        return None
    prov_name = _pool_provider_name(pool)
    providers = snapshot.get('providers')
    pools = snapshot.get('pools')
    if prov_name is None or not isinstance(providers, dict) or not isinstance(pools, dict):
        return None
    prov = providers.get(prov_name)
    entry = pools.get(pool)
    if (not isinstance(prov, dict) or prov.get('available') is not True
            or prov.get('stale') is not False or prov.get('state') != 'ok'):
        return None
    if (not isinstance(entry, dict) or entry.get('available') is not True
            or entry.get('stale') is not False or entry.get('state') != 'ok'):
        return None
    point = _sample_point(entry.get('weekly'), entry.get('updated_at'), now)
    if point is None:
        return None
    if now >= point['updated_at'] + fresh_window_s or point['resets_at'] <= now:
        return None
    return point


def _same_window_group(prev_readings: list[dict], next_resets: list[float], *,
                       prev_at: float, curr_at: float) -> tuple[bool, str | None]:
    all_same = True
    all_rollover = True
    for r_prev in prev_readings:
        for next_reset in next_resets:
            same, reason = _same_window(
                r_prev['resets_at'], next_reset,
                prev_at=prev_at, curr_at=curr_at,
            )
            if not same:
                all_same = False
                if reason != 'window_reset':
                    all_rollover = False
            else:
                all_rollover = False
    if all_same:
        return True, None
    if all_rollover:
        return False, 'window_reset'
    return False, 'reset_ambiguity'


def _forecast_for_pool(samples: list[dict], pool: str, curr_point: dict, *, now: float) -> dict | None:
    curr_at = curr_point['updated_at']
    curr_reset = curr_point['resets_at']
    origin = max(float(now), float(curr_at))
    entries = _group_provider_point_groups(
        [*samples, {'pools': {pool: curr_point}}],
        lambda row, p=pool: row['pools'].get(p),
    )
    if any(at > curr_at for at, _, _ in entries):
        return None
    window_start = origin - FORECAST_WINDOW_S
    recent = [(at, pt, readings) for at, pt, readings in entries if window_start <= at <= curr_at]
    if len(recent) < 2 or recent[-1][0] != curr_at or recent[-1][1] is None:
        return None
    chain = [(curr_at, recent[-1][1], recent[-1][2])]
    for prev_at, prev_point, prev_readings in reversed(recent[:-1]):
        if prev_point is None:
            return None
        next_at, next_point, next_readings = chain[-1]
        same, reset_reason = _same_window_group(
            prev_readings, [r['resets_at'] for r in next_readings],
            prev_at=prev_at, curr_at=next_at,
        )
        if not same:
            if reset_reason == 'window_reset':
                break
            return None
        same_anchor, anchor_reason = _same_window_group(
            prev_readings, [curr_reset],
            prev_at=prev_at, curr_at=curr_at,
        )
        if not same_anchor:
            if anchor_reason == 'window_reset':
                break
            return None
        if next_at - prev_at > HISTORY_INTERVAL_MAX_S:
            return None
        step = Decimal(str(next_point['used_percent'])) - Decimal(str(prev_point['used_percent']))
        if step < 0:
            return None
        chain.append((prev_at, prev_point, prev_readings))
    if len(chain) < 2:
        return None
    first_at, first_point, _ = chain[-1]
    span_dec = Decimal(str(curr_at)) - Decimal(str(first_at))
    origin_dec = Decimal(str(origin))
    reset_in_dec = Decimal(str(curr_reset)) - origin_dec
    if span_dec <= 0 or reset_in_dec <= 0 or reset_in_dec > Decimal(str(MAX_RESET_HORIZON_S)):
        return None
    used_dec = Decimal(str(curr_point['used_percent']))
    delta_dec = used_dec - Decimal(str(first_point['used_percent']))
    if delta_dec < 0:
        return None
    remaining_dec = Decimal('100') - used_dec
    out_before = used_dec < Decimal('100') and delta_dec > 0 and (delta_dec * reset_in_dec > remaining_dec * span_dec)
    at_reset_dec = (
        Decimal('100') if out_before
        else min(Decimal('100'), used_dec + (delta_dec * reset_in_dec) / span_dec)
    )
    used = float(used_dec)
    at_reset = min(100.0, max(used, float(at_reset_dec)))
    rate = float((delta_dec * Decimal('3600')) / span_dec)
    reset_in = float(reset_in_dec / Decimal('3600'))
    if not (_finite_number(rate) and rate >= 0 and _finite_number(reset_in) and reset_in > 0
            and _finite_number(at_reset)):
        return None
    forecast = {
        'used': used,
        'rate': rate,
        'resetIn': reset_in,
        'reset': _format_china_dow_clock(curr_reset),
        'outBefore': out_before,
        'atReset': at_reset,
    }
    if out_before:
        seconds_to_out_dec = (remaining_dec * span_dec) / delta_dec
        out_at = float(origin_dec + seconds_to_out_dec)
        before_s = max(0.0, float(reset_in_dec - seconds_to_out_dec))
        forecast['out'] = _format_china_dow_clock(out_at)
        forecast['before'] = _format_forecast_before(before_s)
    return forecast


def _snapshot_cache_stale(quota_snapshot: dict, *, now: float) -> bool:
    if quota_snapshot.get('cached') is True:
        fetched_at = quota_snapshot.get('fetched_at')
        if not _epoch_seconds(fetched_at) or now - float(fetched_at) >= DEFAULT_CACHE_TTL_S:
            return True
    if quota_snapshot.get('stale') is True:
        providers = quota_snapshot.get('providers')
        any_provider_stale = (
            isinstance(providers, dict)
            and any(isinstance(p, dict) and p.get('stale') is True for p in providers.values())
        )
        if not any_provider_stale:
            return True
    return False


def _summarize_forecasts_validated(samples: list[dict], quota_snapshot: dict | None, *,
                                   now: float, fresh_window_s: float = FRESH_WINDOW_S) -> dict[str, dict]:
    if not samples or not isinstance(quota_snapshot, dict) or quota_snapshot.get('ok') is not True:
        return {}
    if _snapshot_cache_stale(quota_snapshot, now=now):
        return {}
    out: dict[str, dict] = {}
    for pool in POOLS:
        curr_point = _current_pool_point(quota_snapshot, pool, now=now, fresh_window_s=fresh_window_s)
        if curr_point is None:
            continue
        fc = _forecast_for_pool(samples, pool, curr_point, now=now)
        if fc is not None:
            out[pool] = fc
    return out


def read_daily_usage(*, now: float | None = None, state_dir: pathlib.Path | str | None = None,
                     days: int = HISTORY_MAX_DAYS, observed_tokens: dict | None = None,
                     quota_snapshot: dict | None = None,
                     fresh_window_s: float = FRESH_WINDOW_S) -> dict:
    """Pure file read of bounded hourly history summarized per China day with calendar bound on read."""
    ts = time.time() if now is None else float(now)
    root = pathlib.Path(state_dir) if state_dir is not None else STATE_DIR
    samples, err = _load_history(root / HISTORY_NAME, observed_tokens=observed_tokens)
    if err is None and any(row['sampled_at'] > ts + TIME_FORWARD_SKEW for row in samples):
        err = 'invalid'
    if err is not None:
        out = {
            'schema': HISTORY_SCHEMA,
            'available': False,
            'stale': False,
            'code': err,
            'sample_count': 0,
            'days': [],
        }
        if quota_snapshot is not None:
            out['forecasts'] = {}
        return out
    summarized, in_window_samples = _daily_rollup(samples, days=days, now=ts)
    if samples and not summarized:
        out = {
            'schema': HISTORY_SCHEMA,
            'available': False,
            'stale': True,
            'code': 'history_stale',
            'sample_count': 0,
            'days': [],
        }
        if quota_snapshot is not None:
            out['forecasts'] = {}
        return out
    out = {
        'schema': HISTORY_SCHEMA,
        'available': True,
        'stale': False,
        'code': None,
        'sample_count': in_window_samples,
        'days': summarized,
    }
    if quota_snapshot is not None:
        out['forecasts'] = _summarize_forecasts_validated(
            samples, quota_snapshot, now=ts, fresh_window_s=fresh_window_s,
        )
    return out


def local_pod_config(*, timeout: float = 10.0) -> dict | None:
    """Run one unprivileged local ``pod config --json`` read for pause state."""
    if os.geteuid() == 0:
        raise PermissionError('local_pod_config must not run as root.')
    if not _finite_number(timeout) or not AGY_TIMEOUT_MIN_S <= timeout <= AGY_TIMEOUT_MAX_S:
        raise ValueError('local_pod_config timeout must be a finite number in 0.001..60 seconds.')
    try:
        proc = subprocess.run(
            [c.pod_bin(), 'config', '--json'],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(c.HOME),
            timeout=float(timeout),
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    raw = proc.stdout
    if not isinstance(raw, (bytes, bytearray)) or not raw.strip() or len(raw) > LOCAL_OUTPUT_MAX_BYTES:
        return None
    try:
        payload = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


def _format_china_reset(resets_at: float | None, now: float) -> str:
    if not _epoch_seconds(resets_at):
        return 'UNKNOWN'
    try:
        at = dt.datetime.fromtimestamp(float(resets_at), CHINA)
        today = dt.datetime.fromtimestamp(float(now), CHINA)
    except (ValueError, OverflowError, OSError):
        return 'UNKNOWN'
    days = (at.date() - today.date()).days
    if days == 0:
        return at.strftime('%H:%M')
    if -7 < days < 7:
        return f'{_CHINA_DOW[at.weekday()]} {at.strftime("%H:%M")}'
    return f'{MONTHS[at.month - 1]} {at.day}'


def _format_age(age_s: float | None) -> str:
    if not _finite_number(age_s) or float(age_s) < -TIME_FORWARD_SKEW:
        return 'UNKNOWN'
    secs = int(max(0.0, float(age_s)))
    if secs < 60:
        return f'{secs}s'
    if secs < 3600:
        return f'{secs // 60}m'
    if secs < 86400:
        hours, rem = divmod(secs, 3600)
        mins = rem // 60
        return f'{hours}h {mins}m' if mins else f'{hours}h'
    days, rem = divmod(secs, 86400)
    hours = rem // 3600
    return f'{days}d {hours}h' if hours else f'{days}d'


def _format_percent(value: float) -> str:
    if abs(value - round(value)) < 1e-9:
        return f'{int(round(value))}%'
    return f'{round(value, 1):.1f}%'


def _window_summary(window: dict | None, *, fresh: bool, now: float,
                    no_limit_running: bool = False) -> dict:
    if no_limit_running and fresh and window is None:
        return {
            'status': 'no limit running',
            'remaining_percent': None,
            'reset_china': None,
            'resets_at': None,
        }
    if not fresh or not isinstance(window, dict) or window.get('expired') is True:
        return {
            'status': 'UNKNOWN',
            'remaining_percent': None,
            'reset_china': 'UNKNOWN',
            'resets_at': None,
        }
    rem = window.get('remaining_percent')
    if not _finite_number(rem) or not (0 <= float(rem) <= 100):
        return {
            'status': 'UNKNOWN',
            'remaining_percent': None,
            'reset_china': 'UNKNOWN',
            'resets_at': None,
        }
    resets_at = window.get('resets_at')
    return {
        'status': 'ok',
        'remaining_percent': float(rem),
        'reset_china': _format_china_reset(resets_at, now),
        'resets_at': float(resets_at) if _epoch_seconds(resets_at) else None,
    }


def _pool_session_explicitly_absent(snapshot: dict, pool: str) -> bool:
    providers = snapshot.get('providers')
    if not isinstance(providers, dict):
        return False
    if pool == 'claude-max':
        prov = providers.get('claude')
        return isinstance(prov, dict) and prov.get('session_absent') is True
    if pool == 'codex':
        prov = providers.get('codex')
        return isinstance(prov, dict) and prov.get('session_absent') is True
    if pool in AGY_POOLS:
        agy = providers.get('antigravity')
        if not isinstance(agy, dict):
            return False
        src_doc = _agy_pool_provider(agy, pool)
        grp = (src_doc.get('groups') or {}).get(pool) or {}
        grp_weekly = grp.get('weekly')
        return (
            src_doc.get('readable_buckets') is True
            and src_doc.get('invalid_buckets') is not True
            and pool not in (src_doc.get('invalid_bucket_pools') or ())
            and isinstance(grp_weekly, dict)
            and grp_weekly.get('expired') is not True
            and grp.get('session') is None
        )
    return False


def build_quota_report(snapshot: dict | None, holds: dict | None, *, now: float | None = None) -> dict:
    """Build the sanitized agent quota view from one ``om_orca_quota`` snapshot and Pod holds."""
    if now is not None:
        ts = float(now)
    elif isinstance(snapshot, dict) and _epoch_seconds(snapshot.get('read_at')):
        ts = float(snapshot['read_at'])
    else:
        ts = time.time()
    snap = snapshot if isinstance(snapshot, dict) else _error_snapshot(now=ts, state='error', code='read_failed')
    pools_in = snap.get('pools') if isinstance(snap.get('pools'), dict) else {}
    holds_ok = isinstance(holds, dict) and holds.get('ok') is True
    paused_set = set(holds.get('paused_agents') or ()) if holds_ok else set()

    pools_out = {}
    for pool in POOLS:
        entry = pools_in.get(pool) if isinstance(pools_in.get(pool), dict) else {}
        entry_state = entry.get('state') if isinstance(entry.get('state'), str) else 'missing'
        stale = bool(entry.get('stale', True))
        code = entry.get('code') if isinstance(entry.get('code'), str) else None
        updated_at = entry.get('updated_at')
        age_s = round(ts - float(updated_at), 3) if _epoch_seconds(updated_at) else None
        if age_s is not None and age_s < -TIME_FORWARD_SKEW:
            age_s = None
        age_text = _format_age(age_s)

        reading_fresh = not stale and (
            entry_state in ('ok', 'expired')
            or (entry_state == 'missing' and code == 'window_missing')
        )
        weekly = _window_summary(entry.get('weekly'), fresh=reading_fresh, now=ts)
        five_hour_absent = (
            not stale
            and entry_state == 'ok'
            and weekly['status'] == 'ok'
            and entry.get('session') is None
            and _pool_session_explicitly_absent(snap, pool)
        )
        five_hour = _window_summary(
            entry.get('session'),
            fresh=reading_fresh,
            now=ts,
            no_limit_running=five_hour_absent,
        )

        is_stale = entry_state == 'stale'
        if entry_state == 'ok' and not stale and weekly['status'] == 'ok':
            view_state = 'ok'
        elif is_stale and age_s is not None:
            view_state = 'stale'
        else:
            view_state = 'UNKNOWN'

        pause_condition, pause_note = None, None
        if holds_ok:
            from om_quota_handoff import parse_conditional_pause_reason
            paused_meta = holds.get('paused_meta') if isinstance(holds.get('paused_meta'), dict) else {}
            matched = [t for t in _POOL_PAUSE_TARGETS[pool] if t in paused_set]
            is_paused: bool | None = bool(matched)
            pause_state = 'paused' if is_paused else 'not_paused'
            if is_paused:
                conds = [
                    parse_conditional_pause_reason(paused_meta[t].get('reason'))
                    if t in POOLS and isinstance(paused_meta.get(t), dict) else None
                    for t in matched
                ]
                if all(c is not None for c in conds):
                    pause_condition = conds[0]
                    pause_note = f"ends when {pause_condition['pool']} weekly <= {pause_condition['threshold_percent']:g}%"
                else:
                    pause_note = 'plain pause, ends only by hand'
        else:
            is_paused, pause_state = None, 'UNKNOWN'

        pools_out[pool] = {
            'pool': pool,
            'state': view_state,
            'stale': is_stale,
            'code': code,
            'age_s': age_s,
            'age': age_text,
            'paused': is_paused,
            'pause_state': pause_state,
            'pause_note': pause_note,
            'pause_condition': pause_condition,
            'weekly': weekly,
            'five_hour': five_hour,
        }

    return {
        'schema': VIEW_SCHEMA,
        'ok': bool(snap.get('ok')) and holds_ok,
        'read_at': ts,
        'pod_holds_ok': holds_ok,
        'pools': pools_out,
    }


def read_quota_report(*, now: float | None = None, timeout: float = DEFAULT_TIMEOUT_S,
                      runner=None, agy_runner=None, pod_config_reader=None) -> dict:
    """Read live AI quotas via ``fetch_rate_limits`` and Pod pauses without sudo."""
    import om_quota_handoff as qh

    orca_timeout = max(AGY_TIMEOUT_MIN_S, min(float(timeout), QUOTA_CMD_ORCA_TIMEOUT_S))
    agy_timeout = max(AGY_TIMEOUT_MIN_S, min(float(timeout), QUOTA_CMD_AGY_TIMEOUT_S))
    pod_timeout = max(AGY_TIMEOUT_MIN_S, min(float(timeout), QUOTA_CMD_POD_TIMEOUT_S))
    fetch_timeout = max(AGY_TIMEOUT_MIN_S, min(float(timeout), orca_timeout + agy_timeout))

    if runner is not None:
        snapshot = fetch_rate_limits(now=now, timeout=fetch_timeout, runner=runner, agy_runner=agy_runner)
    elif os.geteuid() != 0:
        snapshot = fetch_rate_limits(
            now=now,
            timeout=fetch_timeout,
            runner=lambda: local_orca_account_list(timeout=orca_timeout),
            agy_runner=(
                agy_runner if agy_runner is not None
                else (lambda: local_agy_usage(timeout=agy_timeout))
            ),
        )
    else:
        snapshot = fetch_rate_limits(now=now, timeout=fetch_timeout, agy_runner=agy_runner)

    ts = float(snapshot['read_at']) if _epoch_seconds(snapshot.get('read_at')) else (
        time.time() if now is None else float(now)
    )
    if callable(pod_config_reader):
        raw_pod = pod_config_reader()
    elif os.geteuid() != 0:
        raw_pod = local_pod_config(timeout=pod_timeout)
    else:
        try:
            from om_admin_fam_pod import Native, RELAY_PROJECT
            raw_pod = Native(RELAY_PROJECT).eligible_routes(timeout=pod_timeout, bounded_read=True)
        except Exception:
            raw_pod = None
    holds = qh.parse_pod_config_holds(
        raw_pod,
        expected_path=c.HOME / '.config/pod/config.yaml',
        now=ts,
    )
    return build_quota_report(snapshot, holds, now=ts)


def format_quota_report(report: dict) -> str:
    """Render one human-readable line per pool with China reset times and explicit UNKNOWNs."""
    pools = report.get('pools') if isinstance(report.get('pools'), dict) else {}
    lines = []
    for pool in POOLS:
        p = pools.get(pool) if isinstance(pools.get(pool), dict) else {}
        weekly = p.get('weekly') if isinstance(p.get('weekly'), dict) else {}
        five_hour = p.get('five_hour') if isinstance(p.get('five_hour'), dict) else {}
        age = p.get('age') if isinstance(p.get('age'), str) and p.get('age') else 'UNKNOWN'
        stale_with_age = p.get('state') == 'stale' and age != 'UNKNOWN'

        if weekly.get('status') == 'ok' and _finite_number(weekly.get('remaining_percent')):
            w_txt = f"{_format_percent(float(weekly['remaining_percent']))} left (resets {weekly.get('reset_china') or 'UNKNOWN'})"
        else:
            w_txt = 'UNKNOWN (stale)' if stale_with_age else 'UNKNOWN'

        if five_hour.get('status') == 'ok' and _finite_number(five_hour.get('remaining_percent')):
            s_txt = f"{_format_percent(float(five_hour['remaining_percent']))} left (resets {five_hour.get('reset_china') or 'UNKNOWN'})"
        elif five_hour.get('status') == 'no limit running':
            s_txt = 'no limit running'
        else:
            s_txt = 'UNKNOWN'

        age_txt = f'{age} (stale)' if stale_with_age else age
        paused = p.get('paused')
        note = p.get('pause_note') if isinstance(p.get('pause_note'), str) and p.get('pause_note') else 'plain pause, ends only by hand'
        paused_txt = f'yes ({note})' if paused is True else 'no' if paused is False else 'UNKNOWN'
        lines.append(f'{pool:<11} weekly: {w_txt}  5h: {s_txt}  age: {age_txt}  paused: {paused_txt}')
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``omctl agents quota``."""
    parser = argparse.ArgumentParser(
        prog='omctl agents quota',
        description='Read AI plan quotas and Pod pauses for every pool.',
    )
    parser.add_argument('--json', action='store_true', dest='as_json', help='Emit machine-readable JSON.')
    args = parser.parse_args(argv)
    try:
        c.require_owner('omctl agents quota')
    except ValueError as err:
        print(str(err), file=sys.stderr)
        return 3
    report = read_quota_report()
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_quota_report(report))
    return 0
