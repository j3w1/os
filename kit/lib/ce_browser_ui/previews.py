"""On-request reader for the local preview registry (/var/lib/ce-preview-local, #792).

Reads only the existing local preview record files when an authorized request arrives,
with a short in-memory reuse window (5 s). No daemon, thread, timer, subprocess, sudo,
edge call or published snapshot lives here.
"""
from __future__ import annotations

import copy
import datetime as dt
import errno
import json
import math
import os
import pathlib
import re
import stat
import time

import ce_core

LOCAL_REG = ce_core.LOCAL_REG
DEFAULT_MONITOR_STORAGE_PATH = pathlib.Path('/run/ce-admin/om/monitor-storage.json')
MONITOR_STORAGE_PATH = DEFAULT_MONITOR_STORAGE_PATH
STORAGE_SCHEMA = 'ce-monitor-storage/v1'
STORAGE_MAX_BYTES = 64 * 1024
DEFAULT_CADENCE_S = 300
DEFAULT_EDGE_CADENCE_S = 600
MAX_CADENCE_S = 3600
MAX_FILES = 200
MAX_RECORD_BYTES = 64 * 1024
CACHE_TTL_S = 5.0
CLOCK = time.monotonic
PREVIEW_TYPES = frozenset({'ephemeral', 'canary'})
PREVIEW_ACCESS = frozenset({'public'})
HEALTH_STATES = frozenset({'healthy', 'failing', 'starting', 'unknown', 'stale', 'expired'})
LOCAL_STATES = frozenset({'active', 'starting', 'stopping', 'inactive', 'failed', 'unknown', 'stale'})
PROBE_STATUSES = frozenset({'ok', 'failed', 'skipped', 'unknown', 'stale'})
EDGE_STATES = frozenset({'active', 'absent', 'failing', 'expired', 'unknown', 'stale'})
ALLOWLIST_KEYS = ('id', 'project', 'type', 'hostname', 'port', 'access', 'ttl_minutes', 'expires_at')
_CONTROL = re.compile(r'[\x00-\x1f\x7f-\x9f]+')
_REASON_RE = re.compile(r'[A-Za-z0-9_.:-]{1,64}\Z')
_MAX_NAME_LEN = 160
_MAX_TIMESTAMP_LEN = 128


def _clean_name(value: str) -> str:
    text = str(value)
    try:
        safe = os.fsencode(text).decode('utf-8', errors='replace')
    except UnicodeEncodeError:
        safe = text.encode('utf-8', errors='replace').decode('utf-8')
    cleaned = _CONTROL.sub(' ', safe).strip()
    return cleaned[:_MAX_NAME_LEN] or 'unnamed'


def _unavailable(observed_iso: str, reason: str = 'not collected') -> dict:
    return {
        'status': 'unavailable',
        'available': False,
        'reason': reason,
        'observed_at': observed_iso,
        'items': [],
        'count': 0,
        'running_count': 0,
        'expired_count': 0,
        'failed': [],
        'failed_count': 0,
        'truncated': False,
        'omitted': 0,
    }


def validate_record(raw, *, now: dt.datetime) -> dict | None:
    """Extract and validate allowlisted fields from one local preview record.

    Keys outside ALLOWLIST_KEYS (including command, cwd and root) are never read out.
    Expired records remain valid so the UI can show them as awaiting cleanup rather
    than running.
    """
    if not isinstance(raw, dict):
        return None
    try:
        ident = ce_core.name(raw.get('id'), ce_core.SLUG)
        hostname = ce_core.preview_hostname(raw.get('hostname'))
        project = ce_core.name(raw.get('project'), ce_core.REPO)
    except (TypeError, ValueError):
        return None

    kind = raw.get('type')
    if not isinstance(kind, str) or kind not in PREVIEW_TYPES:
        return None

    port = raw.get('port')
    if type(port) is not int or not (ce_core.PREVIEW_PORTS[0] <= port <= ce_core.PREVIEW_PORTS[1]):
        return None

    access = raw.get('access')
    if not isinstance(access, str) or access not in PREVIEW_ACCESS:
        return None

    ttl_minutes = raw.get('ttl_minutes')
    if type(ttl_minutes) is not int or not (2 <= ttl_minutes <= ce_core.PREVIEW_MAX_TTL):
        return None

    expires_raw = raw.get('expires_at')
    if not isinstance(expires_raw, str) or not (0 < len(expires_raw) <= _MAX_TIMESTAMP_LEN):
        return None
    try:
        expires_at = ce_core.utc_parse(expires_raw)
    except (TypeError, ValueError, OverflowError):
        return None

    return {
        'id': ident,
        'project': project,
        'type': kind,
        'hostname': hostname,
        'port': port,
        'access': access,
        'ttl_minutes': ttl_minutes,
        'expires_at': expires_at.isoformat(),
        'expired': expires_at <= now,
    }


def _read_regular_file(dir_fd: int, filename: str) -> tuple[bytes | None, str | None]:
    return ce_core.read_regular_file(dir_fd, filename, MAX_RECORD_BYTES, not_regular_error='not a regular file')


def read_registry(root: pathlib.Path | None = None, *, now: dt.datetime | None = None) -> dict:
    """Read local preview records directly from `root` with the broker's safety caps."""
    folder = LOCAL_REG if root is None else pathlib.Path(root)
    moment = ce_core.iso_now() if now is None else now
    observed_iso = moment.isoformat()
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
    try:
        dir_fd = os.open(str(folder), dir_flags)
    except OSError:
        return _unavailable(observed_iso)

    items: list[dict] = []
    failed: list[dict] = []
    seen_ids: set[str] = set()
    truncated = False
    omitted = 0
    try:
        try:
            names = sorted(name for name in os.listdir(dir_fd) if name.endswith('.json'))
        except OSError:
            return _unavailable(observed_iso)
        if len(names) > MAX_FILES:
            truncated = True
            omitted = len(names) - MAX_FILES
            names = names[:MAX_FILES]
        for filename in names:
            raw_bytes, error = _read_regular_file(dir_fd, filename)
            if error is not None or raw_bytes is None:
                failed.append({'name': _clean_name(filename), 'reason': error or 'unreadable'})
                continue
            try:
                doc = json.loads(raw_bytes.decode('utf-8'))
            except (UnicodeDecodeError, ValueError, RecursionError):
                failed.append({'name': _clean_name(filename), 'reason': 'malformed'})
                continue
            if not isinstance(doc, dict):
                failed.append({'name': _clean_name(filename), 'reason': 'malformed'})
                continue
            record = validate_record(doc, now=moment)
            if record is None:
                failed.append({'name': _clean_name(filename), 'reason': 'invalid record'})
                continue
            if record['id'] in seen_ids:
                failed.append({'name': _clean_name(filename), 'reason': 'duplicate id'})
                continue
            seen_ids.add(record['id'])
            items.append(record)
    finally:
        os.close(dir_fd)

    items.sort(key=lambda item: item['id'])
    count = len(items)
    running_count = sum(1 for item in items if not item['expired'])
    expired_count = count - running_count
    failed_count = len(failed)
    if failed_count or truncated:
        status = 'attention'
    elif count == 0:
        status = 'none'
    else:
        status = 'ok'
    return {
        'status': status,
        'available': True,
        'reason': None,
        'observed_at': observed_iso,
        'items': items,
        'count': count,
        'running_count': running_count,
        'expired_count': expired_count,
        'failed': failed,
        'failed_count': failed_count,
        'truncated': truncated,
        'omitted': omitted,
    }


def _with_expiry(snapshot: dict, *, now: dt.datetime) -> dict:
    """Recompute per-item expiry flags and running/expired counts at request time, preserving observed_at."""
    result = copy.deepcopy(snapshot)
    if not result.get('available'):
        return result
    running = 0
    for item in result['items']:
        is_expired = ce_core.utc_parse(item['expires_at']) <= now
        item['expired'] = is_expired
        if not is_expired:
            running += 1
    count = len(result['items'])
    result['count'] = count
    result['running_count'] = running
    result['expired_count'] = count - running
    return result


def _parse_optional_iso(raw) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not (0 < len(raw) <= _MAX_TIMESTAMP_LEN):
        return None
    try:
        return ce_core.utc_parse(raw).isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


def _clean_reason(raw) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    return text if _REASON_RE.fullmatch(text) else None


def _health_unavailable(reason: str = 'not_collected') -> dict:
    return {
        'available': False,
        'status': 'unavailable',
        'reason': reason,
        'observed_at': None,
        'cadence_s': DEFAULT_CADENCE_S,
        'edge_cadence_s': DEFAULT_EDGE_CADENCE_S,
        'edge_observed_at': None,
        'items': {},
    }


def _validate_health_identity(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    try:
        ident = ce_core.name(raw.get('id'), ce_core.SLUG)
        hostname = ce_core.preview_hostname(raw.get('hostname'))
        project = ce_core.name(raw.get('project'), ce_core.REPO)
    except (TypeError, ValueError):
        return None
    kind = raw.get('type')
    if not isinstance(kind, str) or kind not in PREVIEW_TYPES:
        return None
    port = raw.get('port')
    if type(port) is not int or not (ce_core.PREVIEW_PORTS[0] <= port <= ce_core.PREVIEW_PORTS[1]):
        return None
    if raw.get('access') != 'public':
        return None
    ttl_minutes = raw.get('ttl_minutes')
    if type(ttl_minutes) is not int or not (2 <= ttl_minutes <= ce_core.PREVIEW_MAX_TTL):
        return None
    expires_at = _parse_optional_iso(raw.get('expires_at'))
    if expires_at is None:
        return None
    return {
        'id': ident,
        'project': project,
        'type': kind,
        'hostname': hostname,
        'port': port,
        'access': 'public',
        'ttl_minutes': ttl_minutes,
        'expires_at': expires_at,
    }


def _validate_health_item(ident: str, raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    identity = _validate_health_identity(raw.get('identity'))
    if identity is None or identity['id'] != ident:
        return None
    raw_h = raw.get('health')
    raw_l = raw.get('local')
    raw_p = raw.get('probe')
    raw_e = raw.get('edge')
    if not all(isinstance(part, dict) for part in (raw_h, raw_l, raw_p, raw_e)):
        return None
    h_state = raw_h.get('state')
    l_state = raw_l.get('state')
    p_status = raw_p.get('status')
    e_state = raw_e.get('state')
    if (h_state not in HEALTH_STATES or l_state not in LOCAL_STATES
            or p_status not in PROBE_STATUSES or e_state not in EDGE_STATES):
        return None
    p_code = raw_p.get('code')
    if p_code is not None and (type(p_code) is not int or not (100 <= p_code <= 599)):
        p_code = None
    return {
        'identity': identity,
        'health': {
            'state': h_state,
            'reason': _clean_reason(raw_h.get('reason')),
            'failing_since': _parse_optional_iso(raw_h.get('failing_since')),
            'observed_at': _parse_optional_iso(raw_h.get('observed_at')),
        },
        'local': {
            'state': l_state,
            'reason': _clean_reason(raw_l.get('reason')),
            'observed_at': _parse_optional_iso(raw_l.get('observed_at')),
        },
        'probe': {
            'status': p_status,
            'code': p_code,
            'reason': _clean_reason(raw_p.get('reason')),
            'observed_at': _parse_optional_iso(raw_p.get('observed_at')),
        },
        'edge': {
            'state': e_state,
            'reason': _clean_reason(raw_e.get('reason')),
            'observed_at': _parse_optional_iso(raw_e.get('observed_at')),
        },
    }


def read_preview_health(path: pathlib.Path | None = None, *, now: dt.datetime | None = None) -> dict:
    """Read ce-monitor's published preview_health section from monitor-storage.json (no probes, no symlinks)."""
    target = MONITOR_STORAGE_PATH if path is None else pathlib.Path(path)
    moment = ce_core.iso_now() if now is None else now
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(str(target), flags)
    except FileNotFoundError:
        return _health_unavailable('not_collected')
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return _health_unavailable('symlink')
        return _health_unavailable('unreadable')
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > STORAGE_MAX_BYTES:
            return _health_unavailable('invalid')
        chunks = bytearray()
        while len(chunks) <= STORAGE_MAX_BYTES:
            piece = os.read(fd, STORAGE_MAX_BYTES + 1 - len(chunks))
            if not piece:
                break
            chunks.extend(piece)
        if len(chunks) > STORAGE_MAX_BYTES:
            return _health_unavailable('oversized')
        raw_bytes = bytes(chunks)
    except OSError:
        return _health_unavailable('unreadable')
    finally:
        os.close(fd)

    try:
        doc = json.loads(raw_bytes.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return _health_unavailable('malformed')
    if not isinstance(doc, dict) or doc.get('schema') != STORAGE_SCHEMA:
        return _health_unavailable('malformed')
    completed_at = doc.get('completed_at')
    if type(completed_at) not in (int, float) or not math.isfinite(completed_at):
        return _health_unavailable('malformed')
    now_ts = moment.timestamp()
    if float(completed_at) > now_ts + 5.0:
        return _health_unavailable('malformed')
    raw_interval = doc.get('interval_s', DEFAULT_CADENCE_S)
    if type(raw_interval) not in (int, float) or not math.isfinite(raw_interval) or raw_interval <= 0:
        return _health_unavailable('malformed')
    interval_s = min(int(raw_interval), MAX_CADENCE_S)

    ph = doc.get('preview_health')
    if not isinstance(ph, dict):
        return _health_unavailable('not_collected')
    if ph.get('available') is not True:
        return _health_unavailable(_clean_reason(ph.get('reason')) or 'unavailable')
    cadence_raw = ph.get('cadence_s', interval_s)
    edge_cadence_raw = ph.get('edge_cadence_s', interval_s * 2)
    cadence_s = min(int(cadence_raw), MAX_CADENCE_S) if type(cadence_raw) is int and cadence_raw > 0 else interval_s
    edge_cadence_s = (
        min(int(edge_cadence_raw), MAX_CADENCE_S)
        if type(edge_cadence_raw) is int and edge_cadence_raw > 0
        else interval_s * 2
    )
    obs_iso = _parse_optional_iso(ph.get('observed_at'))
    edge_obs_iso = _parse_optional_iso(ph.get('edge_observed_at'))
    raw_items = ph.get('items')
    if not isinstance(raw_items, dict):
        return _health_unavailable('malformed')
    items: dict[str, dict] = {}
    for ident, entry in list(raw_items.items())[:MAX_FILES]:
        if isinstance(ident, str):
            validated = _validate_health_item(ident, entry)
            if validated is not None:
                items[ident] = validated
    return {
        'available': True,
        'status': 'ok',
        'reason': None,
        'observed_at': obs_iso,
        'cadence_s': cadence_s,
        'edge_cadence_s': edge_cadence_s,
        'edge_observed_at': edge_obs_iso,
        'items': items,
    }


def _is_stale(obs_iso: str | None, *, now: dt.datetime, max_age_s: float) -> bool:
    if obs_iso is None:
        return False
    try:
        obs_dt = ce_core.utc_parse(obs_iso)
    except (TypeError, ValueError, OverflowError):
        return True
    age = (now - obs_dt).total_seconds()
    return age > max_age_s or age < -5.0


def _item_identity(item: dict) -> dict:
    return {
        'id': item['id'],
        'project': item['project'],
        'type': item['type'],
        'hostname': item['hostname'],
        'port': item['port'],
        'access': item['access'],
        'ttl_minutes': item['ttl_minutes'],
        'expires_at': ce_core.utc_parse(item['expires_at']).isoformat(),
    }


def _attach_health(snapshot: dict, health_doc: dict | None, *, now: dt.datetime) -> dict:
    """Recompute per-item expiry, identity-matched health, and per-part staleness at request time."""
    result = _with_expiry(snapshot, now=now)
    hdoc = health_doc if isinstance(health_doc, dict) else _health_unavailable('not_collected')
    cadence_s = float(hdoc.get('cadence_s') or DEFAULT_CADENCE_S)
    edge_cadence_s = float(hdoc.get('edge_cadence_s') or DEFAULT_EDGE_CADENCE_S)
    h_items = hdoc.get('items') if hdoc.get('available') and isinstance(hdoc.get('items'), dict) else {}

    sweep_obs = hdoc.get('observed_at')
    sweep_stale = bool(hdoc.get('available')) and _is_stale(sweep_obs, now=now, max_age_s=2.0 * cadence_s)
    result['health_observed_at'] = sweep_obs
    result['health_status'] = (
        'stale' if sweep_stale else ('ok' if hdoc.get('available') else 'unavailable')
    )

    if not result.get('available'):
        return result

    for item in result['items']:
        obs = h_items.get(item['id'])
        if not isinstance(obs, dict) or obs.get('identity') != _item_identity(item):
            item['local'] = {'state': 'unknown', 'reason': 'not_observed', 'observed_at': None}
            item['probe'] = {'status': 'unknown', 'code': None, 'reason': 'not_observed', 'observed_at': None}
            item['edge'] = {'state': 'unknown', 'reason': 'not_observed', 'observed_at': None}
            item['health'] = {
                'state': 'expired' if item['expired'] else 'unknown',
                'reason': 'expired' if item['expired'] else (hdoc.get('reason') or 'not_observed'),
                'failing_since': None,
                'observed_at': None,
            }
            continue

        local = copy.deepcopy(obs['local'])
        probe = copy.deepcopy(obs['probe'])
        edge = copy.deepcopy(obs['edge'])
        health = copy.deepcopy(obs['health'])

        if local['state'] != 'unknown' and _is_stale(local['observed_at'], now=now, max_age_s=2.0 * cadence_s):
            local['state'] = 'stale'
            local['reason'] = 'stale'
        if probe['status'] not in ('unknown', 'skipped') and _is_stale(probe['observed_at'], now=now, max_age_s=2.0 * cadence_s):
            probe['status'] = 'stale'
            probe['reason'] = 'stale'
        if edge['state'] != 'unknown' and _is_stale(edge['observed_at'], now=now, max_age_s=2.0 * edge_cadence_s):
            edge['state'] = 'stale'
            edge['reason'] = 'stale'

        if item['expired']:
            h_state, h_reason, failing_since = 'expired', 'expired', None
        elif local['state'] == 'starting':
            h_state, h_reason, failing_since = 'starting', None, None
        elif local['state'] in ('failed', 'inactive', 'stopping'):
            h_state, h_reason = 'failing', 'local_' + local['state']
            failing_since = health.get('failing_since')
        elif probe['status'] == 'failed':
            h_state, h_reason = 'failing', probe.get('reason') or 'probe_failed'
            failing_since = health.get('failing_since')
        elif edge['state'] in ('failing', 'absent'):
            h_state, h_reason = 'failing', edge.get('reason') or ('edge_' + edge['state'])
            failing_since = health.get('failing_since')
        elif local['state'] == 'active' and probe['status'] == 'ok' and edge['state'] == 'active':
            h_state, h_reason, failing_since = 'healthy', None, None
        elif 'stale' in (local['state'], probe['status'], edge['state']) or sweep_stale:
            h_state, h_reason, failing_since = 'stale', 'stale', None
        else:
            h_state = 'unknown'
            h_reason = local.get('reason') or probe.get('reason') or edge.get('reason') or 'incomplete'
            failing_since = None

        obs_parts = [
            ts for ts in (local.get('observed_at'), probe.get('observed_at'), edge.get('observed_at'))
            if isinstance(ts, str)
        ]
        item['local'] = local
        item['probe'] = probe
        item['edge'] = edge
        item['health'] = {
            'state': h_state,
            'reason': h_reason,
            'failing_since': failing_since,
            'observed_at': min(obs_parts) if obs_parts else None,
        }
    return result


class LocalPreviewsReader:
    """On-request reader for the local preview registry and ce-monitor preview health (5 s cache)."""

    def __init__(self, root: pathlib.Path | None = None, *, storage_path: pathlib.Path | None = None,
                 ttl_s: float = CACHE_TTL_S, monotonic=None, now=None):
        self.root = LOCAL_REG if root is None else pathlib.Path(root)
        if storage_path is not None:
            self.storage_path = pathlib.Path(storage_path)
        elif self.root == ce_core.LOCAL_REG or MONITOR_STORAGE_PATH != DEFAULT_MONITOR_STORAGE_PATH:
            self.storage_path = MONITOR_STORAGE_PATH
        else:
            self.storage_path = self.root / 'monitor-storage.json'
        self.ttl_s = float(ttl_s)
        self._monotonic = monotonic
        self._now = now
        self._cached_at: float | None = None
        self._cached: dict | None = None
        self._cached_health: dict | None = None

    def read(self) -> dict:
        tick = CLOCK() if self._monotonic is None else self._monotonic()
        moment = ce_core.iso_now() if self._now is None else self._now()
        if (self._cached is not None and self._cached_at is not None
                and 0.0 <= (tick - self._cached_at) < self.ttl_s):
            return _attach_health(self._cached, self._cached_health, now=moment)
        snapshot = read_registry(self.root, now=moment)
        health_doc = read_preview_health(self.storage_path, now=moment) if snapshot.get('available') else _health_unavailable('not_collected')
        self._cached = snapshot
        self._cached_health = health_doc
        self._cached_at = tick
        return _attach_health(snapshot, health_doc, now=moment)
