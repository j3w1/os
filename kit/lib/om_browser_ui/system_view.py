"""On-request local system, tailnet, om.json, monitor-findings and preview-registry reads for /system (#791).

No collector, no daemon, no timer, no background work, no elevation and no remote host call.
Every source is read only when /api/system is requested, coalesced per source with a 5 s reuse window.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import errno
import inspect
import ipaddress
import json
import logging
import math
import os
import pathlib
import re
import stat
import time

import om_core
import om_tailnet
from om_work import status as work_status

from . import settings as ui_settings

log = logging.getLogger(__name__)

CACHE_TTL_S = 5.0
TAILSCALE_TIMEOUT_S = 10.0
TAILSCALE_MAX_BYTES = 1024 * 1024
TAILSCALE_STDERR_MAX_BYTES = 64 * 1024
TAILSCALE_CLEANUP_TIMEOUT_S = 1.0
PROC_MAX_BYTES = 64 * 1024
MOUNTINFO_MAX_BYTES = 256 * 1024

DISK_WARN_PERCENT = 80
DISK_FAIL_PERCENT = 95
HOME_BIND_PATH = pathlib.Path('/home/j3w1/dev')
HOME_OWN_FS_ROOT = '/j3w1/dev'
HOME_ON_ROOT_ROOT = '/home/j3w1/dev'

MONITOR_FINDINGS_PATH = pathlib.Path('/run/om-admin/om/monitor-findings.json')
FINDINGS_SCHEMA = 'ce-monitor-findings/v1'
FINDINGS_MAX_BYTES = 16 * 1024
FINDINGS_DEFAULT_INTERVAL_S = 300.0
FINDINGS_MAX_INTERVAL_S = 300.0
MONITOR_FINDINGS_MAX_ITEMS = 128
MONITOR_STORAGE_PATH = pathlib.Path('/run/om-admin/om/monitor-storage.json')
STORAGE_SCHEMA = 'ce-monitor-storage/v1'
STORAGE_MAX_BYTES = 64 * 1024
SPACE_SCAN_STALE_S = 36 * 3600
STORAGE_MAX_FOLDERS = 16
STORAGE_MAX_FILES = 16
MEMORY_SERVICES_MAX_ITEMS = 16
MEMORY_TOOLS_MAX_ITEMS = 16
VALID_FORECAST_STATUSES = frozenset({
    'ok', 'steady', 'warn', 'insufficient_history', 'part_of_root', 'shared_mount', 'unavailable',
})
STORAGE_MOUNTS = ('/', '/home', '/boot')
# Same identifier grammar as om_monitor.KEY (32 + 1 + 151 ASCII characters).
MONITOR_FINDING_KEY = re.compile(r'[a-z][a-z0-9-]{0,31}/[a-z0-9][A-Za-z0-9._:@+/\\-]{0,150}\Z')
VALID_FINDING_LEVELS = frozenset({'PASS', 'INFO', 'WARN', 'FAIL', 'UNKNOWN', 'PAUSED', 'MAINTENANCE', 'DEFERRED'})
OWNER_HINT_KEYS = frozenset({'relay/custody', 'relay/identity', 'relay/token', 'dev/release', 'admin/store'})

WORKSTATION_NAMES = om_core.WORKSTATIONS
GATEWAY_ENABLED = bool(om_core._DEPLOY['gateway']['enabled'])
GATEWAY_KEYS = ('edge',) if (GATEWAY_ENABLED and om_core.EDGE_HOST) else ()
NODE_KEYS = ('dev', *GATEWAY_KEYS, *WORKSTATION_NAMES, 'fold')
LINK_PEER_KEYS = (*WORKSTATION_NAMES, 'fold', *GATEWAY_KEYS)
LINK_PEER_LABELS = {
    **{name: name for name in WORKSTATION_NAMES},
    'fold': 'phone',
    **{key: om_core.EDGE_HOST for key in GATEWAY_KEYS},
}
_TAILSCALE_IPV4_NET = ipaddress.IPv4Network('100.64.0.0/10')
_TAILSCALE_IPV6_NET = ipaddress.IPv6Network('fd7a:115c:a1e0::/48')
RELEASE_VERSION_RE = re.compile(work_status.RELEASE_VERSION + r'\Z')
_OCTAL_ESC = re.compile(r'\\([0-7]{3})')


def _read_bounded(path: pathlib.Path, max_bytes: int = PROC_MAX_BYTES) -> str | None:
    try:
        with open(path, 'rb') as handle:
            raw = handle.read(max_bytes + 1)
    except OSError:
        return None
    if len(raw) > max_bytes:
        return None
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return None


def _fields(text: str, separator: str | None = None) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for line in text.splitlines():
        words = line.split(separator, 1)
        if len(words) == 2:
            result[words[0]] = words[1].split()
    return result


def _counter(words: list[str] | None) -> int | None:
    return int(words[0]) if words and words[0].isascii() and words[0].isdigit() else None


def _parse_iso_epoch(value) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            epoch = float(value)
        except OverflowError:
            return None
        return epoch if math.isfinite(epoch) and epoch > 0 else None
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    text = value.strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    # Tailscale emits nanosecond fractions; Python's fromisoformat handles up to 6 fractional digits.
    match = re.match(r'^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\.(\d+)([+-]\d{2}:\d{2})?$', text)
    if match:
        frac = match.group(2)[:6].ljust(6, '0')
        text = f'{match.group(1)}.{frac}{match.group(3) or ""}'
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.year <= 1:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    epoch = parsed.timestamp()
    return epoch if math.isfinite(epoch) and epoch > 0 else None


def _clean_text(value, limit: int = 240) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', value).strip()
    if not cleaned:
        return None
    return cleaned[:limit]


def _valid_release_version(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if RELEASE_VERSION_RE.fullmatch(text) else None


# ---------- local machine reads (/proc and statvfs) ----------

def read_memory(proc: pathlib.Path = pathlib.Path('/proc')) -> dict:
    """Read RAM breakdown from /proc/meminfo without ever reading or exposing swap (D28)."""
    text = _read_bounded(proc / 'meminfo', PROC_MAX_BYTES)
    if not text:
        return {'checked': False, 'memory_bytes': None}
    parsed = _fields(text, ':')
    kib = {name: _counter(parsed.get(name)) for name in ('MemTotal', 'MemAvailable', 'MemFree', 'Cached', 'Buffers')}
    total = kib.get('MemTotal')
    if total is None or total <= 0 or (kib.get('MemAvailable') is None and kib.get('MemFree') is None):
        return {'checked': False, 'memory_bytes': None}
    return {
        'checked': True,
        'memory_bytes': {name: count * 1024 for name, count in kib.items() if count is not None},
    }


def read_pressure(proc: pathlib.Path = pathlib.Path('/proc')) -> dict:
    """Read /proc/pressure/{cpu,memory,io} avg60 values independently; a missing file marks only itself."""
    out: dict[str, dict] = {}
    for resource in ('cpu', 'memory', 'io'):
        text = _read_bounded(proc / 'pressure' / resource, 4096)
        if not text:
            out[resource] = {'checked': False, 'some_avg60': None, 'full_avg60': None}
            continue
        levels = _fields(text)
        some = full = None
        for level in ('some', 'full'):
            for word in levels.get(level, ()):
                if word.startswith('avg60='):
                    try:
                        value = float(word[6:])
                    except ValueError:
                        continue
                    if math.isfinite(value) and 0.0 <= value <= 100.0:
                        if level == 'some':
                            some = round(value, 2)
                        else:
                            full = round(value, 2)
        if some is None and full is None:
            out[resource] = {'checked': False, 'some_avg60': None, 'full_avg60': None}
        else:
            out[resource] = {'checked': True, 'some_avg60': some, 'full_avg60': full}
    return out


def read_load(proc: pathlib.Path = pathlib.Path('/proc')) -> dict:
    """Read 1/5/15 min load averages from /proc/loadavg."""
    text = _read_bounded(proc / 'loadavg', 4096)
    if not text:
        return {'checked': False, 'values': None}
    parts = text.split()[:3]
    if len(parts) != 3:
        return {'checked': False, 'values': None}
    values = []
    for word in parts:
        try:
            num = float(word)
        except ValueError:
            return {'checked': False, 'values': None}
        if not math.isfinite(num) or num < 0.0:
            return {'checked': False, 'values': None}
        values.append(round(num, 2))
    return {'checked': True, 'values': values}


def _unescape_mountinfo(field: str) -> str:
    return _OCTAL_ESC.sub(lambda m: chr(int(m.group(1), 8)), field)


def parse_mountinfo(text: str) -> dict[str, dict[str, str]]:
    """Parse Linux /proc/self/mountinfo keyed by mount point (last entry wins per mount stack)."""
    mounts: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        left, sep, right = line.partition(' - ')
        if not sep:
            continue
        left_parts = left.split()
        right_parts = right.split()
        if len(left_parts) < 5 or not right_parts:
            continue
        mount_point = _unescape_mountinfo(left_parts[4])
        mounts[mount_point] = {
            'dev': left_parts[2],
            'root': _unescape_mountinfo(left_parts[3]),
            'mount_point': mount_point,
            'fstype': _unescape_mountinfo(right_parts[0]),
        }
    return mounts


def classify_home_bind(
    mountinfo_text: str | None,
    *,
    bind_point: str = str(HOME_BIND_PATH),
    own_root: str = HOME_OWN_FS_ROOT,
    on_root: str = HOME_ON_ROOT_ROOT,
) -> str:
    """R3 /home mountinfo gate: classify the pre-existing /home/j3w1/dev bind dynamically without hardcoding devices.

    Returns:
      - 'own_fs': non-tmpfs mount at bind_point whose root field is /j3w1/dev (host's separate /home filesystem)
      - 'part_of_root': non-tmpfs mount at bind_point with root /home/j3w1/dev and the same major:minor device as /
      - 'not_collected': missing bind, tmpfs, unreadable mountinfo, or any other root/device
    """
    if not mountinfo_text:
        return 'not_collected'
    mounts = parse_mountinfo(mountinfo_text)
    bind = mounts.get(bind_point)
    root = mounts.get('/')
    if bind is None or bind['fstype'] == 'tmpfs':
        return 'not_collected'
    if bind['root'] == own_root:
        return 'own_fs'
    if bind['root'] == on_root and root is not None and bind['dev'] == root['dev']:
        return 'part_of_root'
    return 'not_collected'


def _statvfs_disk(mount_label: str, path: str, *, statvfs=os.statvfs) -> dict:
    try:
        st_vfs = statvfs(path)
        blocks = getattr(st_vfs, 'f_blocks', 0)
        bavail = getattr(st_vfs, 'f_bavail', 0)
        frsize = getattr(st_vfs, 'f_frsize', 0)
        if not blocks or blocks <= 0 or frsize <= 0:
            return {'status': 'not_checked', 'mount': mount_label}
        used_blocks = max(0, min(blocks, blocks - bavail))
        total_bytes = int(blocks * frsize)
        free_bytes = int(max(0, bavail) * frsize)
        used_bytes = max(0, total_bytes - free_bytes)
    except OSError:
        return {'status': 'not_checked', 'mount': mount_label}
    if mount_label == '/boot':
        # Match the monitor's raw /boot thresholds and keep rounding below the next mark.
        raw_used_percent = used_blocks * 100.0 / blocks
        used_percent = round(raw_used_percent, 1)
        level = ('FAIL' if used_blocks * 100 >= blocks * DISK_FAIL_PERCENT
                 else 'WARN' if used_blocks * 100 >= blocks * DISK_WARN_PERCENT else 'PASS')
        if ((level == 'PASS' and used_percent >= DISK_WARN_PERCENT)
                or (level == 'WARN' and used_percent >= DISK_FAIL_PERCENT)):
            used_percent = math.floor(raw_used_percent * 10) / 10
    else:
        used_percent = round(max(0.0, min(100.0, (1.0 - (bavail / blocks)) * 100.0)), 1)
        level = 'FAIL' if used_percent >= DISK_FAIL_PERCENT else ('WARN' if used_percent >= DISK_WARN_PERCENT else 'PASS')
    return {
        'status': 'ok',
        'mount': mount_label,
        'total_bytes': total_bytes,
        'used_bytes': used_bytes,
        'free_bytes': free_bytes,
        'used_percent': used_percent,
        'level': level,
    }


def read_disks(
    proc: pathlib.Path = pathlib.Path('/proc'),
    *,
    home_bind: pathlib.Path = HOME_BIND_PATH,
    statvfs=os.statvfs,
) -> dict[str, dict]:
    """Read /, /home (only via R3 mountinfo-verified bind, never /home tmpfs) and /boot."""
    disks: dict[str, dict] = {
        '/': _statvfs_disk('/', '/', statvfs=statvfs),
        '/boot': _statvfs_disk('/boot', '/boot', statvfs=statvfs),
    }
    mountinfo = _read_bounded(proc / 'self' / 'mountinfo', MOUNTINFO_MAX_BYTES)
    kind = classify_home_bind(mountinfo, bind_point=str(home_bind))
    if kind == 'own_fs':
        disks['/home'] = _statvfs_disk('/home', str(home_bind), statvfs=statvfs)
    elif kind == 'part_of_root':
        disks['/home'] = {'status': 'part_of_root', 'mount': '/home'}
    else:
        disks['/home'] = {'status': 'not_collected', 'mount': '/home'}
    return disks


# ---------- Tailscale status (on request, bounded cleanup) ----------

def _empty_tailnet() -> dict:
    return {
        'checked': False,
        'nodes': {key: {'checked': False, 'online': None, 'last_seen': None} for key in NODE_KEYS},
    }


def _node_record(entry) -> dict:
    if not isinstance(entry, dict) or not isinstance(entry.get('Online'), bool):
        return {'checked': False, 'online': None, 'last_seen': None}
    return {
        'checked': True,
        'online': entry['Online'],
        'last_seen': _parse_iso_epoch(entry.get('LastSeen')),
    }


def _match_peer_by_name(peers: list[dict], target: str) -> dict | None:
    wanted = target.lower()
    for peer in peers:
        hostname = str(peer.get('HostName') or '').split('.')[0].lower()
        dns_label = str(peer.get('DNSName') or '').split('.')[0].lower()
        if hostname == wanted or dns_label == wanted:
            return peer
    return None


def _match_peer_by_address(peers: list[dict], target_address: str) -> dict | None:
    wanted = ui_settings.address(target_address)
    if wanted is None:
        return None
    wanted_str = str(wanted)
    for peer in peers:
        for raw_ip in peer.get('TailscaleIPs') or ():
            ip = ui_settings.address(raw_ip)
            if ip is not None and str(ip) == wanted_str:
                return peer
    return None


def parse_tailscale_nodes(
    doc,
    *,
    peer_names: dict[str, str] | None = None,
    fold_address: str | None = None,
    fold_names: tuple[str, ...] = (),
) -> dict:
    """Extract online/last_seen for managed nodes from `tailscale status --json`."""
    if not isinstance(doc, dict):
        return _empty_tailnet()
    raw_peers = doc.get('Peer')
    peers = [p for p in raw_peers.values() if isinstance(p, dict)] if isinstance(raw_peers, dict) else []
    names = peer_names if peer_names is not None else LINK_PEER_LABELS
    nodes: dict[str, dict] = {
        'dev': _node_record(doc.get('Self')),
    }
    for key in (*GATEWAY_KEYS, *WORKSTATION_NAMES):
        target = names.get(key)
        peer = _match_peer_by_name(peers, target) if isinstance(target, str) and target else None
        nodes[key] = _node_record(peer)
    fold_peer = _match_peer_by_address(peers, fold_address) if fold_address else None
    if fold_peer is None:
        for fname in fold_names:
            fold_peer = _match_peer_by_name(peers, fname)
            if fold_peer is not None:
                break
    nodes['fold'] = _node_record(fold_peer)
    return {'checked': True, 'nodes': nodes}


def _valid_tailscale_ip(raw) -> str | None:
    ip = ui_settings.address(raw)
    if ip is None:
        return None
    if isinstance(ip, ipaddress.IPv4Address) and ip in _TAILSCALE_IPV4_NET:
        return str(ip)
    if isinstance(ip, ipaddress.IPv6Address) and ip in _TAILSCALE_IPV6_NET:
        return str(ip)
    return None


def _peer_tailscale_ip(entry, *, self_ips: frozenset[str] = frozenset()) -> str | None:
    if not isinstance(entry, dict):
        return None
    ipv6_fallback: str | None = None
    for raw_ip in entry.get('TailscaleIPs') or ():
        valid = _valid_tailscale_ip(raw_ip)
        if valid is None or valid in self_ips:
            continue
        if '.' in valid:
            return valid
        if ipv6_fallback is None:
            ipv6_fallback = valid
    return ipv6_fallback


def resolve_tailscale_peer_targets(
    doc,
    *,
    peer_names: dict[str, str] | None = None,
    fold_address: str | None = None,
    fold_names: tuple[str, ...] = (),
) -> dict[str, dict]:
    """Resolve the four fixed System/Phone peer identities to validated tailnet IPs."""
    empty = {
        key: {
            'key': key,
            'label': LINK_PEER_LABELS[key],
            'found': False,
            'online': None,
            'last_seen': None,
            'ip': None,
        }
        for key in LINK_PEER_KEYS
    }
    if not isinstance(doc, dict):
        return empty
    raw_peers = doc.get('Peer')
    peers = [p for p in raw_peers.values() if isinstance(p, dict)] if isinstance(raw_peers, dict) else []
    self_entry = doc.get('Self') if isinstance(doc.get('Self'), dict) else {}
    self_ips = frozenset(
        valid for raw_ip in (self_entry.get('TailscaleIPs') or ())
        if (valid := _valid_tailscale_ip(raw_ip)) is not None
    )
    names = peer_names if peer_names is not None else LINK_PEER_LABELS
    matched: dict[str, dict | None] = {}
    for key in (*WORKSTATION_NAMES, *GATEWAY_KEYS):
        target = names.get(key)
        matched[key] = _match_peer_by_name(peers, target) if isinstance(target, str) and target else None
    fold_peer = _match_peer_by_address(peers, fold_address) if fold_address else None
    if fold_peer is None:
        for fname in fold_names:
            fold_peer = _match_peer_by_name(peers, fname)
            if fold_peer is not None:
                break
    matched['fold'] = fold_peer

    targets: dict[str, dict] = {}
    for key in LINK_PEER_KEYS:
        peer = matched.get(key)
        rec = _node_record(peer)
        targets[key] = {
            'key': key,
            'label': LINK_PEER_LABELS[key],
            'found': peer is not None,
            'online': rec['online'],
            'last_seen': rec['last_seen'],
            'ip': _peer_tailscale_ip(peer, self_ips=self_ips) if peer is not None else None,
        }
    return targets


async def _cleanup_subprocess(proc, *, cleanup_timeout: float = TAILSCALE_CLEANUP_TIMEOUT_S) -> None:
    """Kill a child process, close its pipe transports before waiting, and bound the wait."""
    if getattr(proc, 'returncode', None) is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    transport = getattr(proc, '_transport', None)
    if transport is not None and hasattr(transport, 'get_pipe_transport'):
        for fd in (0, 1, 2):
            pipe = transport.get_pipe_transport(fd)
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass
    try:
        if getattr(proc, 'returncode', None) is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=cleanup_timeout)
            except (TimeoutError, asyncio.CancelledError, OSError):
                pass
    finally:
        if transport is not None:
            try:
                transport.close()
            except Exception:
                pass


async def read_tailscale_status(
    *,
    timeout: float = TAILSCALE_TIMEOUT_S,
    max_bytes: int = TAILSCALE_MAX_BYTES,
    max_stderr_bytes: int = TAILSCALE_STDERR_MAX_BYTES,
    cleanup_timeout: float = TAILSCALE_CLEANUP_TIMEOUT_S,
) -> dict | None:
    """Run `tailscale status --json` asynchronously with active stdout/stderr caps and bounded cleanup."""
    try:
        proc = await asyncio.create_subprocess_exec(
            'tailscale', 'status', '--json',
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'},
        )
    except OSError:
        return None

    deadline = time.monotonic() + float(timeout)
    overflowed = False
    read_fut: asyncio.Future | None = None

    async def _drain_capped(stream, limit: int, *, collect: bool) -> bytes:
        nonlocal overflowed
        if stream is None:
            return b''
        buf = bytearray() if collect else None
        total = 0
        while True:
            want = min(65536, max(1, limit + 1 - total))
            chunk = await stream.read(want)
            if not chunk:
                return bytes(buf) if buf is not None else b''
            total += len(chunk)
            if total > limit:
                overflowed = True
                if read_fut is not None and not read_fut.done():
                    read_fut.cancel()
                return b''
            if buf is not None:
                buf.extend(chunk)

    stdout = b''
    needs_cleanup = True
    try:
        read_fut = asyncio.gather(
            _drain_capped(proc.stdout, max_bytes, collect=True),
            _drain_capped(proc.stderr, max_stderr_bytes, collect=False),
        )
        stdout, _ = await asyncio.wait_for(read_fut, timeout=timeout)
        if overflowed:
            await _cleanup_subprocess(proc, cleanup_timeout=cleanup_timeout)
            needs_cleanup = False
            return None
        remaining = max(0.0, deadline - time.monotonic())
        if proc.returncode is None:
            await asyncio.wait_for(proc.wait(), timeout=remaining)
        needs_cleanup = False
    except TimeoutError:
        await _cleanup_subprocess(proc, cleanup_timeout=cleanup_timeout)
        needs_cleanup = False
        return None
    except asyncio.CancelledError:
        task = asyncio.current_task()
        owner_cancelled = isinstance(task, asyncio.Task) and bool(task.cancelling())
        await _cleanup_subprocess(proc, cleanup_timeout=cleanup_timeout)
        needs_cleanup = False
        if owner_cancelled or not overflowed:
            raise
        return None
    except BaseException:
        if needs_cleanup:
            await _cleanup_subprocess(proc, cleanup_timeout=cleanup_timeout)
        raise

    if proc.returncode != 0 or not stdout or len(stdout) > max_bytes:
        return None
    try:
        raw = stdout.decode('utf-8')
        doc, _ = om_tailnet.structured_status(raw)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return doc if isinstance(doc, dict) else None


# ---------- om.json (releases and agents working; D2: both versions, no behind count) ----------

def _first_build_dict(section) -> dict:
    if not isinstance(section, dict):
        return {}
    raw = section.get('build')
    if isinstance(raw, list):
        return raw[0] if raw and isinstance(raw[0], dict) else {}
    return raw if isinstance(raw, dict) else {}


def _extract_releases(published: dict) -> dict:
    board = published.get('board') if isinstance(published.get('board'), dict) else {}
    board_build = _first_build_dict(board)
    tabs = published.get('tabs') if isinstance(published.get('tabs'), dict) else {}
    rel_tab = tabs.get('releases') if isinstance(tabs.get('releases'), dict) else {}
    rel_tab_build = _first_build_dict(rel_tab)
    rel_hist_tab = tabs.get('release-history') if isinstance(tabs.get('release-history'), dict) else {}
    rel_hist_build = _first_build_dict(rel_hist_tab)

    fresh_build_sources = [b for b in (board_build, rel_tab_build, rel_hist_build) if b and b.get('stale') is not True]

    all_catalog_rows: list[dict] = []
    for src in fresh_build_sources:
        rows = src.get('release_rows')
        if isinstance(rows, list):
            all_catalog_rows.extend(r for r in rows if isinstance(r, dict))

    board_releases = board.get('releases') if isinstance(board.get('releases'), list) else []
    board_rel_by_id = {
        row.get('id'): row for row in board_releases
        if isinstance(row, dict) and isinstance(row.get('id'), str)
    }

    def current_dev() -> str | None:
        for row in all_catalog_rows:
            if row.get('product') == 'OS' and row.get('dev') == 'now':
                ver = _valid_release_version(row.get('version'))
                if ver:
                    return ver
        for src in fresh_build_sources:
            hist = src.get('release_history')
            current = hist.get('current') if isinstance(hist, dict) and isinstance(hist.get('current'), dict) else {}
            fact = current.get('dev')
            if isinstance(fact, dict) and fact.get('state') in ('verified', 'observed'):
                ver = _valid_release_version(fact.get('version'))
                if ver:
                    return ver
        if board_build.get('stale') is not True:
            row = board_rel_by_id.get('dev')
            if isinstance(row, dict):
                ver = _valid_release_version(row.get('version'))
                if ver:
                    return ver
            for row in board_releases:
                if isinstance(row, dict) and row.get('product') == 'OS':
                    ver = _valid_release_version(row.get('version'))
                    if ver:
                        return ver
        return None

    def current_edge() -> tuple[str | None, float | None]:
        for section, build in ((board, board_build), (rel_tab, rel_tab_build), (rel_hist_tab, rel_hist_build)):
            if build.get('stale') is True:
                continue
            rows = section.get('releases')
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict) or row.get('product') != 'ce-edge':
                    continue
                if row.get('read') and row.get('read') != 'observed by edge.health':
                    continue
                ver = _valid_release_version(row.get('version'))
                if ver:
                    return ver, _parse_iso_epoch(row.get('at'))
        for row in all_catalog_rows:
            if row.get('product') == 'ce-edge' and row.get('edge') == 'now':
                ver = _valid_release_version(row.get('version'))
                if ver:
                    return ver, _parse_iso_epoch(row.get('at'))
        return None, None

    dev_ver = current_dev()
    edge_ver, edge_at = current_edge()
    orca_ver = None
    for row in all_catalog_rows:
        if row.get('product') == 'Orca' and row.get('dev') == 'now':
            ver = _valid_release_version(row.get('version'))
            if ver:
                orca_ver = ver
                break

    available = any(x is not None for x in (dev_ver, orca_ver, edge_ver))
    return {
        'available': available,
        'dev': dev_ver,
        'orca': orca_ver,
        'edge': edge_ver,
        'edge_at': edge_at,
    }


def read_om_system(om_path: pathlib.Path, *, now: float | None = None) -> dict:
    """Read releases and agents working from om.json (pure file read, never touches monitor findings)."""
    from om_work import projection

    published = projection.read_published(om_path, now=now)
    if published is None or published.get('expired') is True:
        return {
            'releases': {'available': False, 'dev': None, 'orca': None, 'edge': None, 'edge_at': None},
            'agents': {'available': False, 'working': None},
        }
    board = published.get('board')
    raw_agents = board.get('agents') if isinstance(board, dict) else None
    if isinstance(raw_agents, list) and _first_build_dict(board).get('stale') is not True:
        # Dashboard uses the Board source and caps the list at 500 object rows.
        rows = [row for row in raw_agents if isinstance(row, dict)][:500]
        working = sum(1 for row in rows if row.get('status') == 'working')
        agents = {'available': True, 'working': working}
    else:
        agents = {'available': False, 'working': None}
    return {
        'releases': _extract_releases(published),
        'agents': agents,
    }


# ---------- R4 monitor-findings.json reader (direct read of om-monitor's completed sweep file) ----------

def _findings_unavailable(status: str, *, reason: str | None = None, sweep_at: float | None = None,
                          incomplete: bool = False) -> dict:
    return {
        'available': False,
        'status': status,
        'reason': reason or status,
        'sweep_at': sweep_at,
        'items': [],
        'omitted': 0,
        'incomplete': incomplete,
    }


def _allow_owner_hint(key: str, level: str, detail: str) -> bool:
    if key not in OWNER_HINT_KEYS or level not in ('WARN', 'FAIL'):
        return False
    if key == 'dev/release':
        head = detail.split(None, 1)[0] if detail else ''
        if level != 'WARN' or head != 'CHECKOUT_NEWER':
            return False
    return True


def parse_monitor_findings(doc, *, now: float | None = None,
                           default_interval_s: float = FINDINGS_DEFAULT_INTERVAL_S,
                           include_fresh_until: bool = False) -> dict:
    """Validate one parsed R4 monitor-findings.json envelope with distinct states and per-finding fail-soft."""
    if not isinstance(doc, dict) or doc.get('schema') != FINDINGS_SCHEMA:
        return _findings_unavailable('malformed')

    completed_at = _parse_iso_epoch(doc.get('completed_at'))
    sweep_at = _parse_iso_epoch(doc.get('sweep_at'))
    # The publisher records the same completion in whole seconds and rounded milliseconds.
    if completed_at is None or sweep_at is None or not 0 <= completed_at - sweep_at <= 1:
        return _findings_unavailable('malformed')

    raw_interval = doc.get('interval_s', default_interval_s)
    if (type(raw_interval) not in (int, float) or raw_interval <= 0
            or (type(raw_interval) is float and not math.isfinite(raw_interval))):
        return _findings_unavailable('malformed')
    interval_s = min(raw_interval, FINDINGS_MAX_INTERVAL_S)

    now_ts = time.time() if now is None else float(now)
    if completed_at > now_ts + 1:
        return _findings_unavailable('malformed')
    if now_ts - completed_at > 2.0 * interval_s:
        return _findings_unavailable('stale', sweep_at=completed_at)

    raw_items = doc.get('items')
    if not isinstance(raw_items, list):
        return _findings_unavailable('malformed')

    raw_omitted = doc.get('omitted')
    total = doc.get('total')
    complete, incomplete = doc.get('complete'), doc.get('incomplete')
    if (type(raw_omitted) is not int or raw_omitted < 0
            or type(total) is not int or total != len(raw_items) + raw_omitted
            or type(complete) is not bool or type(incomplete) is not bool or complete == incomplete
            or (complete and raw_omitted != 0)):
        return _findings_unavailable('malformed')

    items: list[dict] = []
    seen_keys: set[str] = set()
    dropped = max(0, len(raw_items) - MONITOR_FINDINGS_MAX_ITEMS)
    for entry in raw_items[:MONITOR_FINDINGS_MAX_ITEMS]:
        if not isinstance(entry, dict):
            dropped += 1
            continue
        key = entry.get('key')
        raw_level = _clean_text(entry.get('level'), 16)
        judged_at = _parse_iso_epoch(entry.get('judged_at'))
        words = _clean_text(entry.get('words'), 280)
        if (not isinstance(key, str) or not MONITOR_FINDING_KEY.fullmatch(key) or key in seen_keys
                or not raw_level or raw_level.upper() not in VALID_FINDING_LEVELS
                or judged_at != sweep_at or not words):
            dropped += 1
            continue
        level = raw_level.upper()
        detail = _clean_text(entry.get('detail'), 240) or ''
        seen_keys.add(key)
        row: dict = {
            'key': key,
            'level': level,
            'detail': detail,
            'judged_at': judged_at,
            'words': words,
        }
        if key == 'dev/pressure:memory':
            if isinstance(entry.get('sustained'), bool):
                row['sustained'] = entry['sustained']
            phase = _clean_text(entry.get('phase'), 16)
            if phase in ('ok', 'pending', 'open'):
                row['phase'] = phase
            sample_state = _clean_text(entry.get('sample_state'), 20)
            if sample_state in ('ok', 'pending', 'active', 'recovering', 'unobserved'):
                row['sample_state'] = sample_state
            bad_sweeps = entry.get('bad_sweeps')
            if type(bad_sweeps) is int and 0 <= bad_sweeps <= 10000:
                row['bad_sweeps'] = bad_sweeps
            good_sweeps = entry.get('good_sweeps')
            if type(good_sweeps) is int and 0 <= good_sweeps <= 10000:
                row['good_sweeps'] = good_sweeps
            recover_sweeps = entry.get('recover_sweeps')
            if type(recover_sweeps) is int and 1 <= recover_sweeps <= 1000:
                row['recover_sweeps'] = recover_sweeps
            cause_detail = _clean_text(entry.get('cause_detail'), 240)
            if cause_detail:
                row['cause_detail'] = cause_detail
            current_detail = _clean_text(entry.get('current_detail'), 240)
            if current_detail:
                row['current_detail'] = current_detail
            since_ts = _parse_iso_epoch(entry.get('since'))
            if since_ts is not None:
                row['since'] = since_ts
            opened_ts = _parse_iso_epoch(entry.get('opened_at'))
            if opened_ts is not None:
                row['opened_at'] = opened_ts
        if _allow_owner_hint(key, level, detail):
            hint = _clean_text(entry.get('hint'), 240)
            command = _clean_text(entry.get('command'), 160)
            if hint:
                row['hint'] = hint
            if command:
                row['command'] = command
        items.append(row)

    omitted = raw_omitted + dropped
    incomplete = incomplete or omitted > 0
    reason = _clean_text(doc.get('reason'), 80) or ('incomplete' if incomplete else '')
    if incomplete and reason == 'oversized':
        status = 'oversized'
    elif incomplete:
        status = 'partial'
    else:
        status = 'complete'

    return {
        'available': True,
        'status': status,
        'reason': reason if incomplete else '',
        'sweep_at': completed_at,
        'items': items,
        'omitted': omitted,
        'incomplete': incomplete,
        **({'fresh_until': completed_at + 2.0 * interval_s} if include_fresh_until else {}),
    }


def read_monitor_findings(
    path: pathlib.Path = MONITOR_FINDINGS_PATH,
    *,
    now: float | None = None,
    max_bytes: int = FINDINGS_MAX_BYTES,
    include_fresh_until: bool = False,
) -> dict:
    """Read om-monitor's published sweep findings file (bounded, no symlink follow, distinct states)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return _findings_unavailable('missing')
    except OSError as error:
        if error.errno == errno.ELOOP:
            return _findings_unavailable('malformed', reason='symlink')
        return _findings_unavailable('unreadable')

    try:
        st_info = os.fstat(fd)
        if not stat.S_ISREG(st_info.st_mode):
            return _findings_unavailable('malformed')
        with os.fdopen(fd, 'rb') as fh:
            fd = -1
            raw = fh.read(max_bytes + 1)
    except OSError:
        return _findings_unavailable('unreadable')
    finally:
        if fd >= 0:
            os.close(fd)

    if len(raw) > max_bytes:
        return _findings_unavailable('oversized', incomplete=True)
    try:
        doc = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return _findings_unavailable('malformed')
    return parse_monitor_findings(doc, now=now, include_fresh_until=include_fresh_until)


# ---------- monitor-storage.json reader (disk forecast + daily bounded space scan, #856) ----------

def _storage_unavailable(status: str, *, reason: str | None = None, sweep_at: float | None = None) -> dict:
    return {
        'available': False,
        'status': status,
        'reason': reason or status,
        'sweep_at': sweep_at,
        'disk_forecast': {mount: {'status': 'unavailable'} for mount in STORAGE_MOUNTS},
        'space_scan': {
            'available': False,
            'status': status,
            'reason': reason or status,
            'folders': [],
            'files': [],
        },
        'memory_services': {
            'available': False,
            'status': status,
            'reason': reason or status,
            'reasons': [],
            'partial': False,
            'metric': 'cgroup_memory_current',
            'cadence_s': int(FINDINGS_DEFAULT_INTERVAL_S),
            'items': [],
        },
        'memory_tools': {
            'available': False,
            'status': status,
            'reason': reason or status,
            'reasons': [],
            'partial': False,
            'metric': 'summed_rss',
            'cadence_s': int(FINDINGS_DEFAULT_INTERVAL_S),
            'items': [],
        },
    }


def _parse_disk_forecast_entry(raw) -> dict:
    if not isinstance(raw, dict):
        return {'status': 'unavailable'}
    status = _clean_text(raw.get('status'), 32)
    if status not in VALID_FORECAST_STATUSES:
        return {'status': 'unavailable'}
    if status in ('part_of_root', 'shared_mount'):
        alias_of = _clean_text(raw.get('alias_of'), 64) or '/'
        return {'status': status, 'alias_of': alias_of}
    if status == 'unavailable':
        return {'status': 'unavailable'}
    out: dict = {'status': status}
    samples = raw.get('samples')
    if type(samples) is int and 0 <= samples <= 10000:
        out['samples'] = samples
    span_s = raw.get('span_s')
    if type(span_s) in (int, float) and math.isfinite(span_s) and span_s >= 0:
        out['span_s'] = round(float(span_s), 1)
    growth = raw.get('growth_bytes_per_day')
    if type(growth) is int:
        out['growth_bytes_per_day'] = growth
    elif growth is None:
        out['growth_bytes_per_day'] = None
    days = raw.get('days_to_full')
    if type(days) in (int, float) and math.isfinite(days) and days >= 0:
        out['days_to_full'] = round(float(days), 1)
    elif days is None:
        out['days_to_full'] = None
    warn_days = raw.get('warn_days')
    if type(warn_days) in (int, float) and math.isfinite(warn_days) and warn_days > 0:
        out['warn_days'] = round(float(warn_days), 1)
    return out


def _parse_scan_folders(raw_folders) -> list[dict]:
    folders: list[dict] = []
    if not isinstance(raw_folders, list):
        return folders
    for entry in raw_folders[:STORAGE_MAX_FOLDERS]:
        if not isinstance(entry, dict):
            continue
        label = _clean_text(entry.get('label'), 120)
        path = _clean_text(entry.get('path'), 240) or label
        size = entry.get('bytes')
        if not label or type(size) is not int or size < 0:
            continue
        children: list[dict] = []
        raw_children = entry.get('children')
        if isinstance(raw_children, list):
            for c_entry in raw_children[:12]:
                if not isinstance(c_entry, dict):
                    continue
                c_label = _clean_text(c_entry.get('label'), 100)
                c_path = _clean_text(c_entry.get('path'), 240) or c_label
                c_size = c_entry.get('bytes')
                if not c_label or type(c_size) is not int or c_size < 0:
                    continue
                c_row: dict = {'label': c_label, 'path': c_path, 'bytes': c_size}
                raw_gc = c_entry.get('children')
                if isinstance(raw_gc, list):
                    gc_list = []
                    for g_entry in raw_gc[:8]:
                        if not isinstance(g_entry, dict):
                            continue
                        g_label = _clean_text(g_entry.get('label'), 80)
                        g_path = _clean_text(g_entry.get('path'), 240) or g_label
                        g_size = g_entry.get('bytes')
                        if g_label and type(g_size) is int and g_size >= 0:
                            gc_list.append({'label': g_label, 'path': g_path, 'bytes': g_size})
                    if gc_list:
                        c_row['children'] = gc_list
                children.append(c_row)
        other_bytes = entry.get('other_bytes')
        folders.append({
            'label': label,
            'path': path,
            'bytes': size,
            'collapsed': entry.get('collapsed') is True,
            'children': children,
            'other_bytes': other_bytes if type(other_bytes) is int and other_bytes >= 0 else 0,
        })
    return folders


def _parse_scan_files(raw_files) -> list[dict]:
    files: list[dict] = []
    if not isinstance(raw_files, list):
        return files
    for entry in raw_files[:STORAGE_MAX_FILES]:
        if not isinstance(entry, dict):
            continue
        path = _clean_text(entry.get('path'), 240)
        size = entry.get('bytes')
        if not path or type(size) is not int or size < 0:
            continue
        files.append({'path': path, 'bytes': size})
    return files


def _parse_scan_reasons(raw_reasons) -> list[str]:
    if not isinstance(raw_reasons, list):
        return []
    out: list[str] = []
    for item in raw_reasons[:8]:
        txt = _clean_text(item, 48)
        if txt and txt not in out:
            out.append(txt)
    return out


def _parse_mount_scan(raw, mount_name: str) -> dict:
    if not isinstance(raw, dict):
        return {'available': False, 'status': 'unavailable', 'reason': 'missing', 'mount': mount_name, 'folders': [], 'files': []}
    st = _clean_text(raw.get('status'), 32) or 'unavailable'
    if st in ('part_of_root', 'shared_mount'):
        return {
            'available': False,
            'status': st,
            'alias_of': _clean_text(raw.get('alias_of'), 64) or '/',
            'mount': mount_name,
        }
    if raw.get('available') is not True:
        return {
            'available': False,
            'status': st if st in ('pending', 'unavailable', 'oversized', 'stale', 'malformed') else 'unavailable',
            'reason': _clean_text(raw.get('reason'), 80) or st,
            'mount': mount_name,
            'scope': _clean_text(raw.get('scope'), 80) or f'{mount_name} (owner-readable)',
            'folders': [],
            'files': [],
        }
    partial = raw.get('partial') is True or st == 'partial'
    reasons = _parse_scan_reasons(raw.get('reasons'))
    reason = _clean_text(raw.get('reason'), 80) or (reasons[0] if reasons else '')
    total_bytes = raw.get('total_bytes')
    other_b = raw.get('other_folders_bytes')
    other_c = raw.get('other_folders_count')
    return {
        'available': True,
        'status': 'partial' if partial else 'complete',
        'reason': reason if partial else '',
        'reasons': reasons if partial else [],
        'partial': partial,
        'mount': _clean_text(raw.get('mount'), 64) or mount_name,
        'scope': _clean_text(raw.get('scope'), 80) or f'{mount_name} (owner-readable)',
        'skipped_podman': raw.get('skipped_podman') is True,
        'skipped_virtual': raw.get('skipped_virtual') is True,
        'entries_scanned': raw.get('entries_scanned') if type(raw.get('entries_scanned')) is int else None,
        'unreadable_entries': raw.get('unreadable_entries') if type(raw.get('unreadable_entries')) is int else 0,
        'total_bytes': total_bytes if type(total_bytes) is int and total_bytes >= 0 else 0,
        'other_folders_bytes': other_b if type(other_b) is int and other_b >= 0 else 0,
        'other_folders_count': other_c if type(other_c) is int and other_c >= 0 else 0,
        'folders': _parse_scan_folders(raw.get('folders')),
        'files': _parse_scan_files(raw.get('files')),
    }


def _parse_space_scan(raw, *, now_ts: float) -> dict:
    if not isinstance(raw, dict):
        return {'available': False, 'status': 'unavailable', 'reason': 'missing', 'folders': [], 'files': []}
    raw_status = _clean_text(raw.get('status'), 32) or 'unavailable'
    raw_reason = _clean_text(raw.get('reason'), 80) or ''
    mount = _clean_text(raw.get('mount'), 64) or '/home'
    part_of_root = raw.get('part_of_root') is True
    next_window = _clean_text(raw.get('next_window'), 64) or ''

    if raw.get('available') is not True:
        out = {
            'available': False,
            'status': raw_status if raw_status in ('pending', 'unavailable', 'oversized', 'stale', 'malformed') else 'unavailable',
            'reason': raw_reason or raw_status,
            'mount': mount,
            'part_of_root': part_of_root,
            'folders': [],
            'files': [],
        }
        if next_window:
            out['next_window'] = next_window
        scanned_ts = _parse_iso_epoch(raw.get('scanned_at'))
        if scanned_ts is not None:
            out['scanned_at'] = scanned_ts
        return out

    scanned_ts = _parse_iso_epoch(raw.get('scanned_at'))
    if scanned_ts is None or scanned_ts > now_ts + 1:
        return {'available': False, 'status': 'malformed', 'reason': 'malformed', 'mount': mount,
                'part_of_root': part_of_root, 'folders': [], 'files': []}
    if now_ts - scanned_ts > SPACE_SCAN_STALE_S:
        return {'available': False, 'status': 'stale', 'reason': 'stale', 'mount': mount,
                'part_of_root': part_of_root, 'scanned_at': scanned_ts, 'folders': [], 'files': []}

    raw_folders = raw.get('folders')
    raw_files = raw.get('files')
    if not isinstance(raw_folders, list) or not isinstance(raw_files, list):
        return {'available': False, 'status': 'malformed', 'reason': 'malformed', 'mount': mount,
                'part_of_root': part_of_root, 'folders': [], 'files': []}

    folders = _parse_scan_folders(raw_folders)
    files = _parse_scan_files(raw_files)
    mounts_parsed: dict[str, dict] = {}
    raw_mounts = raw.get('mounts')
    if isinstance(raw_mounts, dict):
        for m_name in STORAGE_MOUNTS:
            if m_name in raw_mounts:
                mounts_parsed[m_name] = _parse_mount_scan(raw_mounts[m_name], m_name)

    partial = raw.get('partial') is True or raw_status == 'partial'
    reasons = _parse_scan_reasons(raw.get('reasons'))
    total_bytes = raw.get('total_bytes')
    other_b = raw.get('other_folders_bytes')
    other_c = raw.get('other_folders_count')
    out = {
        'available': True,
        'status': 'partial' if partial else 'complete',
        'reason': (raw_reason or (reasons[0] if reasons else '')) if partial else '',
        'reasons': reasons if partial else [],
        'partial': partial,
        'mount': mount,
        'scope': _clean_text(raw.get('scope'), 80) or f'{mount} (owner-readable)',
        'part_of_root': part_of_root,
        'root': _clean_text(raw.get('root'), 32) or '~',
        'day': _clean_text(raw.get('day'), 16) or '',
        'scanned_at': scanned_ts,
        'skipped_podman': raw.get('skipped_podman') is True,
        'skipped_virtual': raw.get('skipped_virtual') is True,
        'entries_scanned': raw.get('entries_scanned') if type(raw.get('entries_scanned')) is int else None,
        'unreadable_entries': raw.get('unreadable_entries') if type(raw.get('unreadable_entries')) is int else 0,
        'total_bytes': total_bytes if type(total_bytes) is int and total_bytes >= 0 else 0,
        'other_folders_bytes': other_b if type(other_b) is int and other_b >= 0 else 0,
        'other_folders_count': other_c if type(other_c) is int and other_c >= 0 else 0,
        'folders': folders,
        'files': files,
    }
    if mounts_parsed:
        out['mounts'] = mounts_parsed
    return out


def _parse_memory_services(raw, *, now_ts: float, interval_s: float) -> dict:
    cadence_s = int(round(interval_s))
    if not isinstance(raw, dict):
        return {
            'available': False,
            'status': 'unavailable',
            'reason': 'missing',
            'reasons': [],
            'partial': False,
            'metric': 'cgroup_memory_current',
            'cadence_s': cadence_s,
            'items': [],
        }
    raw_cadence = raw.get('cadence_s')
    if type(raw_cadence) is int and 1 <= raw_cadence <= int(FINDINGS_MAX_INTERVAL_S):
        cadence_s = raw_cadence
    raw_status = _clean_text(raw.get('status'), 32) or 'unavailable'
    raw_reason = _clean_text(raw.get('reason'), 80) or ''
    if raw.get('available') is not True:
        return {
            'available': False,
            'status': raw_status if raw_status in ('unavailable', 'oversized', 'stale', 'malformed') else 'unavailable',
            'reason': raw_reason or raw_status,
            'reasons': [],
            'partial': False,
            'metric': 'cgroup_memory_current',
            'cadence_s': cadence_s,
            'items': [],
        }

    sampled_ts = _parse_iso_epoch(raw.get('sampled_at'))
    if sampled_ts is not None:
        if sampled_ts > now_ts + 1:
            return {
                'available': False, 'status': 'malformed', 'reason': 'malformed',
                'reasons': [], 'partial': False, 'metric': 'cgroup_memory_current', 'cadence_s': cadence_s, 'items': [],
            }
        if now_ts - sampled_ts > 2.0 * interval_s:
            return {
                'available': False, 'status': 'stale', 'reason': 'stale',
                'reasons': [], 'partial': False, 'metric': 'cgroup_memory_current', 'cadence_s': cadence_s,
                'sampled_at': sampled_ts, 'items': [],
            }

    raw_items = raw.get('items')
    if not isinstance(raw_items, list):
        return {
            'available': False, 'status': 'malformed', 'reason': 'malformed',
            'reasons': [], 'partial': False, 'metric': 'cgroup_memory_current', 'cadence_s': cadence_s, 'items': [],
        }

    items: list[dict] = []
    for entry in raw_items[:MEMORY_SERVICES_MAX_ITEMS]:
        if not isinstance(entry, dict):
            continue
        name = _clean_text(entry.get('name'), 80)
        size = entry.get('bytes')
        if not name or type(size) is not int or size < 0:
            continue
        items.append({'name': name, 'bytes': size})

    partial = raw.get('partial') is True or raw_status == 'partial'
    reasons = _parse_scan_reasons(raw.get('reasons'))
    other_b = raw.get('other_bytes')
    other_c = raw.get('other_count')
    total_g = raw.get('total_groups')
    out: dict = {
        'available': True,
        'status': 'partial' if partial else 'complete',
        'reason': (raw_reason or (reasons[0] if reasons else '')) if partial else '',
        'reasons': reasons if partial else [],
        'partial': partial,
        'metric': 'cgroup_memory_current',
        'cadence_s': cadence_s,
        'total_groups': total_g if type(total_g) is int and total_g >= len(items) else len(items),
        'other_bytes': other_b if type(other_b) is int and other_b >= 0 else 0,
        'other_count': other_c if type(other_c) is int and other_c >= 0 else 0,
        'items': items,
    }
    if sampled_ts is not None:
        out['sampled_at'] = sampled_ts
    return out


def _parse_memory_tools(raw, *, now_ts: float, interval_s: float) -> dict:
    cadence_s = int(round(interval_s))
    if not isinstance(raw, dict):
        return {
            'available': False,
            'status': 'unavailable',
            'reason': 'missing',
            'reasons': [],
            'partial': False,
            'metric': 'summed_rss',
            'cadence_s': cadence_s,
            'items': [],
        }
    raw_cadence = raw.get('cadence_s')
    if type(raw_cadence) is int and 1 <= raw_cadence <= int(FINDINGS_MAX_INTERVAL_S):
        cadence_s = raw_cadence
    raw_status = _clean_text(raw.get('status'), 32) or 'unavailable'
    raw_reason = _clean_text(raw.get('reason'), 80) or ''
    if raw.get('available') is not True:
        return {
            'available': False,
            'status': raw_status if raw_status in ('unavailable', 'oversized', 'stale', 'malformed') else 'unavailable',
            'reason': raw_reason or raw_status,
            'reasons': [],
            'partial': False,
            'metric': 'summed_rss',
            'cadence_s': cadence_s,
            'items': [],
        }

    sampled_ts = _parse_iso_epoch(raw.get('sampled_at'))
    if sampled_ts is not None:
        if sampled_ts > now_ts + 1:
            return {
                'available': False, 'status': 'malformed', 'reason': 'malformed',
                'reasons': [], 'partial': False, 'metric': 'summed_rss', 'cadence_s': cadence_s, 'items': [],
            }
        if now_ts - sampled_ts > 2.0 * interval_s:
            return {
                'available': False, 'status': 'stale', 'reason': 'stale',
                'reasons': [], 'partial': False, 'metric': 'summed_rss', 'cadence_s': cadence_s,
                'sampled_at': sampled_ts, 'items': [],
            }

    raw_items = raw.get('items')
    if not isinstance(raw_items, list):
        return {
            'available': False, 'status': 'malformed', 'reason': 'malformed',
            'reasons': [], 'partial': False, 'metric': 'summed_rss', 'cadence_s': cadence_s, 'items': [],
        }

    items: list[dict] = []
    for entry in raw_items[:MEMORY_TOOLS_MAX_ITEMS]:
        if not isinstance(entry, dict):
            continue
        name = _clean_text(entry.get('name'), 48)
        size = entry.get('bytes')
        procs = entry.get('procs')
        if not name or type(size) is not int or size < 0:
            continue
        row = {'name': name, 'bytes': size}
        if type(procs) is int and procs >= 1:
            row['procs'] = procs
        items.append(row)

    partial = raw.get('partial') is True or raw_status == 'partial'
    reasons = _parse_scan_reasons(raw.get('reasons'))
    other_b = raw.get('other_bytes')
    other_c = raw.get('other_count')
    other_p = raw.get('other_procs')
    total_g = raw.get('total_groups')
    other_b_val = other_b if type(other_b) is int and other_b >= 0 else 0
    other_ov = raw.get('other_overflow') is True or ('group_cap' in reasons and other_b_val > 0)
    out: dict = {
        'available': True,
        'status': 'partial' if partial else 'complete',
        'reason': (raw_reason or (reasons[0] if reasons else '')) if partial else '',
        'reasons': reasons if partial else [],
        'partial': partial,
        'metric': 'summed_rss',
        'cadence_s': cadence_s,
        'total_groups': total_g if type(total_g) is int and total_g >= len(items) else len(items),
        'other_bytes': other_b_val,
        'other_count': other_c if type(other_c) is int and other_c >= 0 else 0,
        'other_procs': other_p if type(other_p) is int and other_p >= 0 else 0,
        'other_overflow': other_ov,
        'items': items,
    }
    if sampled_ts is not None:
        out['sampled_at'] = sampled_ts
    return out


def parse_monitor_storage(doc, *, now: float | None = None,
                          default_interval_s: float = FINDINGS_DEFAULT_INTERVAL_S) -> dict:
    """Validate one parsed monitor-storage.json envelope (disk forecast + daily space scan)."""
    if not isinstance(doc, dict) or doc.get('schema') != STORAGE_SCHEMA:
        return _storage_unavailable('malformed')

    completed_at = _parse_iso_epoch(doc.get('completed_at'))
    sweep_at = _parse_iso_epoch(doc.get('sweep_at'))
    if completed_at is None or sweep_at is None or not 0 <= completed_at - sweep_at <= 1:
        return _storage_unavailable('malformed')

    raw_interval = doc.get('interval_s', default_interval_s)
    if (type(raw_interval) not in (int, float) or raw_interval <= 0
            or (type(raw_interval) is float and not math.isfinite(raw_interval))):
        return _storage_unavailable('malformed')
    interval_s = min(raw_interval, FINDINGS_MAX_INTERVAL_S)

    now_ts = time.time() if now is None else float(now)
    if completed_at > now_ts + 1:
        return _storage_unavailable('malformed')
    if now_ts - completed_at > 2.0 * interval_s:
        return _storage_unavailable('stale', sweep_at=completed_at)

    raw_fc = doc.get('disk_forecast')
    if not isinstance(raw_fc, dict):
        return _storage_unavailable('malformed')
    disk_forecast = {mount: _parse_disk_forecast_entry(raw_fc.get(mount)) for mount in STORAGE_MOUNTS}
    space_scan = _parse_space_scan(doc.get('space_scan'), now_ts=now_ts)
    memory_services = _parse_memory_services(doc.get('memory_services'), now_ts=now_ts, interval_s=interval_s)
    memory_tools = _parse_memory_tools(doc.get('memory_tools'), now_ts=now_ts, interval_s=interval_s)

    return {
        'available': True,
        'status': 'complete',
        'reason': '',
        'sweep_at': completed_at,
        'disk_forecast': disk_forecast,
        'space_scan': space_scan,
        'memory_services': memory_services,
        'memory_tools': memory_tools,
    }


def read_monitor_storage(
    path: pathlib.Path = MONITOR_STORAGE_PATH,
    *,
    now: float | None = None,
    max_bytes: int = STORAGE_MAX_BYTES,
) -> dict:
    """Read om-monitor's published storage summary (bounded, no symlink follow, distinct states)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return _storage_unavailable('missing')
    except OSError as error:
        if error.errno == errno.ELOOP:
            return _storage_unavailable('malformed', reason='symlink')
        return _storage_unavailable('unreadable')

    try:
        st_info = os.fstat(fd)
        if not stat.S_ISREG(st_info.st_mode):
            return _storage_unavailable('malformed')
        with os.fdopen(fd, 'rb') as fh:
            fd = -1
            raw = fh.read(max_bytes + 1)
    except OSError:
        return _storage_unavailable('unreadable')
    finally:
        if fd >= 0:
            os.close(fd)

    if len(raw) > max_bytes:
        return _storage_unavailable('oversized')
    try:
        doc = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return _storage_unavailable('malformed')
    return parse_monitor_storage(doc, now=now)


# ---------- per-source single-flight + 5 s reuse cache (R2) ----------

class _SourceCache:
    """Coalesce concurrent reads and reuse a reading for `ttl` seconds, with no background work or timer."""

    def __init__(self, reader, *, ttl: float = CACHE_TTL_S, clock=time.monotonic, wall_clock=time.time):
        self._reader = reader
        self._ttl = ttl
        self._clock = clock
        self._wall_clock = wall_clock
        self._has_value = False
        self._value = None
        self._sampled_at: float | None = None
        self._expires_at = 0.0
        self._inflight: asyncio.Future | None = None

    async def get_stamped(self) -> tuple[object, float]:
        while True:
            now = self._clock()
            if self._has_value and now < self._expires_at and self._sampled_at is not None:
                return self._value, self._sampled_at
            if self._inflight is not None:
                try:
                    return await asyncio.shield(self._inflight)
                except asyncio.CancelledError:
                    task = asyncio.current_task()
                    if task is not None and task.cancelling():
                        raise
                    continue
            loop = asyncio.get_running_loop()
            fut = loop.create_future()
            self._inflight = fut
            try:
                result = self._reader()
                if inspect.isawaitable(result):
                    result = await result
                sampled_at = float(self._wall_clock())
                self._value = result
                self._sampled_at = sampled_at
                self._has_value = True
                self._expires_at = self._clock() + self._ttl
                if not fut.done():
                    fut.set_result((result, sampled_at))
                return result, sampled_at
            except BaseException:
                if not fut.done():
                    fut.cancel()
                raise
            finally:
                if self._inflight is fut:
                    self._inflight = None

    async def get(self):
        value, _ = await self.get_stamped()
        return value


class SystemView:
    """On-request reader for /system and /system/machine; completely idle until requested."""

    def __init__(
        self,
        *,
        om_path=None,
        findings_path=None,
        storage_path=None,
        proc: pathlib.Path = pathlib.Path('/proc'),
        home_bind: pathlib.Path = HOME_BIND_PATH,
        statvfs=os.statvfs,
        fold_address: str | None = None,
        fold_names: tuple[str, ...] = (),
        peer_names: dict[str, str] | None = None,
        read_tailscale=None,
        read_om=None,
        read_findings=None,
        read_storage=None,
        read_memory_fn=None,
        read_pressure_fn=None,
        read_load_fn=None,
        read_disks_fn=None,
        read_previews_fn=None,
        ttl: float = CACHE_TTL_S,
        clock=time.monotonic,
        wall_clock=time.time,
    ):
        self._om_path = om_path if om_path is not None else pathlib.Path('/run/om-admin/om/om.json')
        self._findings_path = findings_path if findings_path is not None else (lambda: MONITOR_FINDINGS_PATH)
        if storage_path is not None:
            self._storage_path = storage_path
        elif findings_path is not None:
            if callable(findings_path):
                self._storage_path = lambda: pathlib.Path(findings_path()).with_name('monitor-storage.json')
            else:
                self._storage_path = pathlib.Path(findings_path).with_name('monitor-storage.json')
        else:
            self._storage_path = lambda: MONITOR_STORAGE_PATH
        self._proc = pathlib.Path(proc)
        self._home_bind = pathlib.Path(home_bind)
        self._statvfs = statvfs
        self._fold_address = fold_address
        self._fold_names = tuple(fold_names)
        self._peer_names = peer_names
        self._wall_clock = wall_clock

        async def _tailscale_source():
            try:
                reader = read_tailscale if read_tailscale is not None else read_tailscale_status
                raw = reader()
                if inspect.isawaitable(raw):
                    raw = await raw
                return parse_tailscale_nodes(
                    raw,
                    peer_names=self._peer_names,
                    fold_address=self._fold_address,
                    fold_names=self._fold_names,
                )
            except Exception as error:
                log.warning('System tailscale status read failed: %s', type(error).__name__)
                return _empty_tailnet()

        def _om_source():
            try:
                if read_om is not None:
                    raw = read_om()
                    if isinstance(raw, dict):
                        rel = raw.get('releases') if isinstance(raw.get('releases'), dict) else {}
                        edge_ver = _valid_release_version(rel.get('edge'))
                        return {
                            'releases': {
                                'available': bool(rel.get('available')),
                                'dev': _valid_release_version(rel.get('dev')),
                                'orca': _valid_release_version(rel.get('orca')),
                                'edge': edge_ver,
                                'edge_at': _parse_iso_epoch(rel.get('edge_at')) if edge_ver else None,
                            },
                            'agents': raw.get('agents') if isinstance(raw.get('agents'), dict) else {
                                'available': False, 'working': None,
                            },
                        }
                path = self._om_path() if callable(self._om_path) else self._om_path
                return read_om_system(pathlib.Path(path), now=self._wall_clock())
            except Exception as error:
                log.warning('System om.json read failed: %s', type(error).__name__)
                return {
                    'releases': {'available': False, 'dev': None, 'orca': None, 'edge': None, 'edge_at': None},
                    'agents': {'available': False, 'working': None},
                }

        def _findings_source():
            try:
                if read_findings is not None:
                    raw = read_findings()
                    if isinstance(raw, dict) and 'status' in raw and 'available' in raw:
                        return raw
                    return parse_monitor_findings(raw, now=self._wall_clock())
                path = self._findings_path() if callable(self._findings_path) else self._findings_path
                return read_monitor_findings(pathlib.Path(path), now=self._wall_clock())
            except Exception as error:
                log.warning('System monitor findings read failed: %s', type(error).__name__)
                return _findings_unavailable('unreadable')

        def _storage_source():
            try:
                if read_storage is not None:
                    raw = read_storage()
                    if isinstance(raw, dict) and 'status' in raw and 'available' in raw and 'disk_forecast' in raw:
                        return raw
                    return parse_monitor_storage(raw, now=self._wall_clock())
                path = self._storage_path() if callable(self._storage_path) else self._storage_path
                return read_monitor_storage(pathlib.Path(path), now=self._wall_clock())
            except Exception as error:
                log.warning('System monitor storage read failed: %s', type(error).__name__)
                return _storage_unavailable('unreadable')

        def _memory_source():
            try:
                return read_memory_fn() if read_memory_fn is not None else read_memory(self._proc)
            except Exception as error:
                log.warning('System memory read failed: %s', type(error).__name__)
                return {'checked': False, 'memory_bytes': None}

        def _pressure_source():
            try:
                return read_pressure_fn() if read_pressure_fn is not None else read_pressure(self._proc)
            except Exception as error:
                log.warning('System pressure read failed: %s', type(error).__name__)
                return {k: {'checked': False, 'some_avg60': None, 'full_avg60': None} for k in ('cpu', 'memory', 'io')}

        def _load_source():
            try:
                return read_load_fn() if read_load_fn is not None else read_load(self._proc)
            except Exception as error:
                log.warning('System load read failed: %s', type(error).__name__)
                return {'checked': False, 'values': None}

        def _disks_source():
            try:
                if read_disks_fn is not None:
                    return read_disks_fn()
                return read_disks(self._proc, home_bind=self._home_bind, statvfs=self._statvfs)
            except Exception as error:
                log.warning('System disk read failed: %s', type(error).__name__)
                return {
                    '/': {'status': 'not_checked', 'mount': '/'},
                    '/home': {'status': 'not_collected', 'mount': '/home'},
                    '/boot': {'status': 'not_checked', 'mount': '/boot'},
                }

        self._read_previews_fn = read_previews_fn
        self._tailscale = _SourceCache(_tailscale_source, ttl=ttl, clock=clock, wall_clock=wall_clock)
        self._om = _SourceCache(_om_source, ttl=ttl, clock=clock, wall_clock=wall_clock)
        self._findings = _SourceCache(_findings_source, ttl=ttl, clock=clock, wall_clock=wall_clock)
        self._storage = _SourceCache(_storage_source, ttl=ttl, clock=clock, wall_clock=wall_clock)
        self._memory = _SourceCache(_memory_source, ttl=ttl, clock=clock, wall_clock=wall_clock)
        self._pressure = _SourceCache(_pressure_source, ttl=ttl, clock=clock, wall_clock=wall_clock)
        self._load = _SourceCache(_load_source, ttl=ttl, clock=clock, wall_clock=wall_clock)
        self._disks = _SourceCache(_disks_source, ttl=ttl, clock=clock, wall_clock=wall_clock)

    def _read_previews_stamped(self, read_previews) -> tuple[dict, float | None]:
        unavailable = {'available': False, 'running_count': None}
        reader = read_previews if read_previews is not None else self._read_previews_fn
        if reader is None:
            return unavailable, None
        try:
            raw = reader()
        except Exception as error:
            log.warning('System previews read failed: %s', type(error).__name__)
            return unavailable, None
        if not isinstance(raw, dict) or raw.get('available') is not True:
            return unavailable, None
        running = raw.get('running_count')
        if type(running) is not int or running < 0:
            return unavailable, None
        # Send counts only. The shared reader owns validation, partial reads and expiry.
        data = {key: raw[key] for key in (
            'count', 'running_count', 'expired_count', 'failed_count', 'truncated', 'omitted',
        ) if key in raw}
        return {'available': True, **data}, _parse_iso_epoch(raw.get('observed_at'))

    async def snapshot(self, *, read_previews=None, machine_only: bool = False) -> dict:
        """Assemble one on-request System/Machine snapshot without starting any background work."""
        om, t_om = await self._om.get_stamped()
        findings, t_findings = await self._findings.get_stamped()
        storage, t_storage = await self._storage.get_stamped()
        memory, t_mem = await self._memory.get_stamped()
        pressure, t_psi = await self._pressure.get_stamped()
        load, t_load = await self._load.get_stamped()
        disks, t_disks = await self._disks.get_stamped()
        previews, t_prev = self._read_previews_stamped(read_previews)
        stamps = [t_om, t_findings, t_storage, t_mem, t_psi, t_load, t_disks]
        if t_prev is not None:
            stamps.append(t_prev)
        snapshot = {
            'agents': om['agents'],
            'memory': memory,
            'pressure': pressure,
            'load': load,
            'disks': disks,
            'previews': previews,
            'monitor_findings': findings,
            'storage': storage,
        }
        if not machine_only:
            tailnet, t_ts = await self._tailscale.get_stamped()
            stamps.append(t_ts)
            snapshot.update(tailnet=tailnet, releases=om['releases'])
        return {'snapshot_at': max(stamps), **snapshot}
