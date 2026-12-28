"""On-demand live Tailscale link latency sampler for System and Phone views (#856 D63).

Hosted inside the existing `om-comms.service` process (no new daemon, unit, timer,
per-viewer sampler, per-tick subprocess, or disk history).

Design invariants:
- Observation-only Tailscale LocalAPI over `/run/tailscale/tailscaled.sock`:
  only `GET /localapi/v0/status` and `POST /localapi/v0/ping?ip=<validated>&type=disco`
  (Tailscale 1.104.7 probe endpoint; no PermitWrite check, no settings mutation).
- Server-owned peer identities (registered workstations, phone and gateway) resolved
  through `om_browser_ui.system_view.resolve_tailscale_peer_targets` and validated
  phone settings. No client or browser can supply addresses, sizes, RPC names, or
  other probe parameters.
- Samples in one 2 s batch ONLY while at least one System or Phone viewer is subscribed,
  and stops immediately when the last viewer disconnects (well within 10 s; zero idle probes).
- Bounded 150-sample in-memory ring per link (5 min at 2 s). Non-responding/offline
  peers time out quickly and back off to 30 s until they answer.
- Explicit `unavailable` state on tailscaled refusal, missing socket, permission error,
  non-Running backend, or malformed response.
"""
from __future__ import annotations

import asyncio
import collections
import errno
import json
import math
import os
import pathlib
import pwd
import socket
import stat
import time
from urllib.parse import quote as _uri_quote

import om_peer
from om_browser_ui import system_view
from om_core import EDGE_HOST, WORKSTATIONS
from om_work import projection as proj

LINK_SOCKET_PATH = proj.PUBLISH_DIR / 'link-latency.sock'
TAILSCALED_SOCKET_PATH = pathlib.Path('/run/tailscale/tailscaled.sock')
MAIN_CONTROLLER_CGROUP = '/om.slice/om-browser.slice/om-browser-controller.service'
MAIN_CONTROLLER_NNP = 1

PEER_ORDER = system_view.LINK_PEER_KEYS
PEER_LABELS = dict(system_view.LINK_PEER_LABELS)
# The System view owns the wire keys. Only their display names follow inventory.
_WORKSTATION_KEYS = [key for key in PEER_ORDER if key not in ('fold', 'edge')]
PEER_LABELS.update(zip(_WORKSTATION_KEYS, WORKSTATIONS))
if 'edge' in PEER_ORDER:
    PEER_LABELS['edge'] = EDGE_HOST
LINK_NAMES = {
    **{key: f'{PEER_LABELS[key]} ↔ dev' for key in _WORKSTATION_KEYS},
    'fold': 'phone ↔ dev',
    **({'edge': f'dev ↔ {EDGE_HOST}'} if 'edge' in PEER_ORDER else {}),
}

TICK_INTERVAL_S = 2.0
PING_TIMEOUT_S = 1.5
STATUS_TIMEOUT_S = 2.0
STATUS_REFRESH_S = 30.0
OFFLINE_BACKOFF_S = 30.0
OFFLINE_AFTER_FAILURES = 3
WARN_MS = 150.0
STALE_AFTER_S = 15.0
MAX_SAMPLES = 150
MAX_SUBSCRIBERS = 8
MAX_HEADER_BYTES = 16 * 1024
MAX_STATUS_BYTES = 1024 * 1024
MAX_PING_BYTES = 16 * 1024
MAX_LATENCY_S = 30.0
MAX_CLIENT_QUEUE = 32
_LOCALAPI_HOST = 'local-tailscaled.sock'


class LocalApiError(Exception):
    """Explicit failure from observation-only Tailscale LocalAPI access."""

    def __init__(self, reason: str, detail: str = ''):
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


def read_configured_fold_address() -> str | None:
    """Read the validated phone tailnet IP from OM Browser's settings, if configured."""
    try:
        import om_browser_launch as launch
        from om_browser_ctl.fold import FoldSpec
        raw = launch.read_settings()
        phones = raw.get('phones', []) if isinstance(raw, dict) else []
        spec = FoldSpec.from_settings(phones)
        return spec.address if spec is not None else None
    except Exception:
        return None


async def _read_chunked_body(reader: asyncio.StreamReader, max_bytes: int) -> bytes:
    buf = bytearray()
    while True:
        line = await reader.readline()
        if not line or not line.endswith(b'\n'):
            raise LocalApiError('malformed_response', 'truncated chunked header')
        size_token = line.split(b';', 1)[0].strip()
        try:
            chunk_len = int(size_token, 16)
        except ValueError as err:
            raise LocalApiError('malformed_response', 'invalid chunk size') from err
        if chunk_len < 0 or len(buf) + chunk_len > max_bytes:
            raise LocalApiError('oversized_response', 'chunked body exceeds cap')
        if chunk_len == 0:
            return bytes(buf)
        chunk = await reader.readexactly(chunk_len)
        buf.extend(chunk)
        crlf = await reader.readexactly(2)
        if crlf != b'\r\n':
            raise LocalApiError('malformed_response', 'missing chunk CRLF')


async def _read_bounded_body(reader: asyncio.StreamReader, headers: dict[str, str], max_bytes: int) -> bytes:
    te = headers.get('transfer-encoding', '').lower()
    if 'chunked' in te:
        return await _read_chunked_body(reader, max_bytes)
    cl_raw = headers.get('content-length')
    if cl_raw is not None:
        try:
            cl = int(cl_raw.strip())
        except ValueError as err:
            raise LocalApiError('malformed_response', 'invalid Content-Length') from err
        if cl < 0 or cl > max_bytes:
            raise LocalApiError('oversized_response', 'Content-Length exceeds cap')
        if cl == 0:
            return b''
        try:
            return await reader.readexactly(cl)
        except asyncio.IncompleteReadError as err:
            raise LocalApiError('malformed_response', 'truncated HTTP body') from err
    buf = bytearray()
    while True:
        want = min(16384, max_bytes + 1 - len(buf))
        chunk = await reader.read(want)
        if not chunk:
            return bytes(buf)
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise LocalApiError('oversized_response', 'body exceeds cap')


async def _localapi_json(
    socket_path: pathlib.Path,
    method: str,
    path: str,
    *,
    timeout: float,
    max_bytes: int,
) -> dict:
    """Issue one strictly allowlisted observation-only HTTP/1.1 request to tailscaled.sock."""
    if not (
        (method == 'GET' and path == '/localapi/v0/status')
        or (method == 'POST' and path.startswith('/localapi/v0/ping?ip=') and path.endswith('&type=disco'))
    ):
        raise ValueError(f'Disallowed Tailscale LocalAPI request: {method} {path}')

    async def _exchange() -> dict:
        try:
            reader, writer = await asyncio.open_unix_connection(str(socket_path))
        except FileNotFoundError as err:
            raise LocalApiError('daemon_unavailable', 'tailscaled socket absent') from err
        except ConnectionRefusedError as err:
            raise LocalApiError('daemon_unavailable', 'tailscaled refused connection') from err
        except PermissionError as err:
            raise LocalApiError('permission_denied', 'tailscaled socket permission denied') from err
        except OSError as err:
            if err.errno in (errno.EACCES, errno.EPERM):
                raise LocalApiError('permission_denied', 'tailscaled socket permission denied') from err
            raise LocalApiError('daemon_unavailable', f'tailscaled socket error ({type(err).__name__})') from err

        try:
            extra = 'Content-Length: 0\r\n' if method == 'POST' else ''
            req = (
                f'{method} {path} HTTP/1.1\r\n'
                f'Host: {_LOCALAPI_HOST}\r\n'
                f'{extra}'
                f'Connection: close\r\n'
                f'\r\n'
            ).encode('ascii')
            writer.write(req)
            await writer.drain()

            raw_head = await reader.readuntil(b'\r\n\r\n')
            if len(raw_head) > MAX_HEADER_BYTES:
                raise LocalApiError('oversized_response', 'HTTP headers exceed cap')
            head_text = raw_head[:-4].decode('latin-1')
            lines = head_text.split('\r\n')
            if not lines or not lines[0].startswith('HTTP/1.'):
                raise LocalApiError('malformed_response', 'invalid HTTP status line')
            parts = lines[0].split(' ', 2)
            if len(parts) < 2 or not parts[1].isdigit():
                raise LocalApiError('malformed_response', 'invalid HTTP status code')
            status_code = int(parts[1])
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ':' not in line:
                    continue
                k, v = line.split(':', 1)
                headers[k.strip().lower()] = v.strip()

            if status_code in (401, 403):
                raise LocalApiError('permission_denied', f'tailscaled HTTP {status_code}')
            if status_code != 200:
                raise LocalApiError(f'http_{status_code}', f'tailscaled HTTP {status_code}')

            raw_body = await _read_bounded_body(reader, headers, max_bytes)
        except asyncio.LimitOverrunError as err:
            raise LocalApiError('oversized_response', 'HTTP headers exceed cap') from err
        except asyncio.IncompleteReadError as err:
            raise LocalApiError('malformed_response', 'truncated HTTP response') from err
        except LocalApiError:
            raise
        except OSError as err:
            raise LocalApiError('daemon_unavailable', f'tailscaled I/O error ({type(err).__name__})') from err
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

        try:
            doc = json.loads(raw_body.decode('utf-8'))
        except (UnicodeDecodeError, ValueError) as err:
            raise LocalApiError('malformed_response', 'invalid JSON body') from err
        if not isinstance(doc, dict):
            raise LocalApiError('malformed_response', 'JSON body is not an object')
        return doc

    try:
        return await asyncio.wait_for(_exchange(), timeout=timeout)
    except TimeoutError as err:
        raise LocalApiError('timeout', 'tailscaled request timed out') from err


async def fetch_localapi_status(
    socket_path: pathlib.Path = TAILSCALED_SOCKET_PATH,
    *,
    timeout: float = STATUS_TIMEOUT_S,
) -> dict:
    """Read tailnet status via observation-only LocalAPI GET /localapi/v0/status."""
    return await _localapi_json(
        socket_path,
        'GET',
        '/localapi/v0/status',
        timeout=timeout,
        max_bytes=MAX_STATUS_BYTES,
    )


async def probe_localapi_ping(
    ip: str,
    socket_path: pathlib.Path = TAILSCALED_SOCKET_PATH,
    *,
    timeout: float = PING_TIMEOUT_S,
) -> dict:
    """Send one observation-only disco ping via LocalAPI POST /localapi/v0/ping."""
    valid_ip = system_view._valid_tailscale_ip(ip)
    if valid_ip is None:
        raise ValueError('Peer IP must be a validated Tailscale address')
    encoded_ip = _uri_quote(valid_ip, safe=':')
    return await _localapi_json(
        socket_path,
        'POST',
        f'/localapi/v0/ping?ip={encoded_ip}&type=disco',
        timeout=timeout,
        max_bytes=MAX_PING_BYTES,
    )


def parse_ping_result(doc) -> tuple[str, float | None, str]:
    """Validate a Tailscale PingResult JSON object -> (outcome, latency_ms, reason).

    outcome is one of: 'ok', 'lost', 'malformed'.
    """
    if not isinstance(doc, dict):
        return 'malformed', None, 'malformed_response'
    err_val = doc.get('Err')
    if err_val is not None:
        if not isinstance(err_val, str):
            return 'malformed', None, 'malformed_response'
        if err_val.strip():
            return 'lost', None, 'ping_error'
    lat = doc.get('LatencySeconds')
    if type(lat) not in (int, float):
        return 'malformed', None, 'malformed_response'
    lat_f = float(lat)
    if not math.isfinite(lat_f) or lat_f < 0.0 or lat_f > MAX_LATENCY_S:
        return 'malformed', None, 'malformed_response'
    ms = round(lat_f * 1000.0, 1)
    return 'ok', ms, ''


def compute_stats(samples) -> dict:
    """Compute median, p95, worst, lost, and sample count over the bounded window."""
    seq = list(samples)
    vals = sorted(x for x in seq if x is not None)
    n = len(seq)
    lost = n - len(vals)
    if not vals:
        return {'median': None, 'p95': None, 'worst': None, 'lost': lost, 'n': n}

    def _q(p: float) -> float:
        idx = min(len(vals) - 1, max(0, math.ceil(p * len(vals)) - 1))
        return vals[idx]

    return {
        'median': _q(0.5),
        'p95': _q(0.95),
        'worst': vals[-1],
        'lost': lost,
        'n': n,
    }


class _LinkState:
    __slots__ = (
        'key', 'label', 'name', 'samples', 'current_ms', 'last_ok_ms', 'last_ok_at',
        'sampled_at', 'consecutive_failures', 'backoff_until', 'state', 'reason',
    )

    def __init__(self, key: str):
        self.key = key
        self.label = PEER_LABELS[key]
        self.name = LINK_NAMES[key]
        self.samples: collections.deque[float | None] = collections.deque(maxlen=MAX_SAMPLES)
        self.current_ms: float | None = None
        self.last_ok_ms: float | None = None
        self.last_ok_at: float | None = None
        self.sampled_at: float | None = None
        self.consecutive_failures: int = 0
        self.backoff_until: float = 0.0
        self.state: str = 'unavailable'
        self.reason: str = 'not_sampled'

    def snapshot_dict(self) -> dict:
        return {
            'key': self.key,
            'label': self.label,
            'name': self.name,
            'state': self.state,
            'current_ms': self.current_ms,
            'last_ok_ms': self.last_ok_ms,
            'last_ok_at': self.last_ok_at,
            'sampled_at': self.sampled_at,
            'reason': self.reason,
            'samples': list(self.samples),
            'stats': compute_stats(self.samples),
        }

    def tick_dict(self) -> dict:
        entry = {
            's': self.state,
            'm': self.current_ms,
            'ok': self.last_ok_ms,
            'at': round(self.last_ok_at, 1) if self.last_ok_at is not None else None,
        }
        if self.reason:
            entry['r'] = self.reason
        return entry


class LinkLatencySampler:
    """In-memory, viewer-gated Tailscale link latency sampler for the 4 fixed peers."""

    def __init__(
        self,
        *,
        tailscaled_socket: pathlib.Path = TAILSCALED_SOCKET_PATH,
        fetch_status=None,
        probe_ping=None,
        fold_address=None,
        fold_names: tuple[str, ...] = (),
        peer_names: dict[str, str] | None = None,
        tick_interval_s: float = TICK_INTERVAL_S,
        ping_timeout_s: float = PING_TIMEOUT_S,
        status_refresh_s: float = STATUS_REFRESH_S,
        offline_backoff_s: float = OFFLINE_BACKOFF_S,
        clock=time.monotonic,
        wall_clock=time.time,
    ):
        self._tailscaled_socket = pathlib.Path(tailscaled_socket)
        self._fetch_status = fetch_status or (
            lambda: fetch_localapi_status(self._tailscaled_socket, timeout=STATUS_TIMEOUT_S)
        )
        self._probe_ping = probe_ping or (
            lambda ip: probe_localapi_ping(ip, self._tailscaled_socket, timeout=ping_timeout_s)
        )
        self._fold_address = fold_address if fold_address is not None else read_configured_fold_address
        self._fold_names = tuple(fold_names)
        self._peer_names = peer_names
        self.tick_interval_s = float(tick_interval_s)
        self.ping_timeout_s = float(ping_timeout_s)
        self.status_refresh_s = float(status_refresh_s)
        self.offline_backoff_s = float(offline_backoff_s)
        self._clock = clock
        self._wall_clock = wall_clock

        self._links: dict[str, _LinkState] = {key: _LinkState(key) for key in PEER_ORDER}
        self._targets: dict[str, dict] = {}
        self._last_status_at: float | None = None
        self.daemon_status: str = 'unavailable'
        self.daemon_reason: str = 'not_sampled'
        self.last_tick_at: float | None = None
        self.has_sampled: bool = False

    def _resolve_fold_address(self) -> str | None:
        raw = self._fold_address() if callable(self._fold_address) else self._fold_address
        return raw if isinstance(raw, str) and raw else None

    def _mark_all_unavailable(self, reason: str, now_wall: float) -> None:
        self.daemon_status = 'unavailable'
        self.daemon_reason = reason
        for link in self._links.values():
            link.current_ms = None
            link.sampled_at = now_wall
            link.state = 'unavailable'
            link.reason = reason

    async def _refresh_targets(self, now_mono: float, now_wall: float) -> bool:
        needs_refresh = (
            self._last_status_at is None
            or self.daemon_status != 'ok'
            or (now_mono - self._last_status_at) >= self.status_refresh_s
        )
        if not needs_refresh:
            return True
        try:
            doc = await self._fetch_status()
        except LocalApiError as err:
            self._mark_all_unavailable(err.reason, now_wall)
            return False
        except Exception:
            self._mark_all_unavailable('daemon_unavailable', now_wall)
            return False

        if not isinstance(doc, dict):
            self._mark_all_unavailable('malformed_response', now_wall)
            return False
        backend_state = doc.get('BackendState')
        if isinstance(backend_state, str) and backend_state and backend_state != 'Running':
            self._mark_all_unavailable('not_running', now_wall)
            return False

        self._targets = system_view.resolve_tailscale_peer_targets(
            doc,
            peer_names=self._peer_names,
            fold_address=self._resolve_fold_address(),
            fold_names=self._fold_names,
        )
        self._last_status_at = now_mono
        self.daemon_status = 'ok'
        self.daemon_reason = ''
        return True

    async def _probe_one(self, key: str, target: dict, now_mono: float, now_wall: float) -> None:
        link = self._links[key]
        if not target.get('found'):
            link.current_ms = None
            link.sampled_at = now_wall
            link.state = 'unavailable'
            link.reason = 'peer_not_found'
            return
        ip = target.get('ip')
        if not ip:
            link.current_ms = None
            link.sampled_at = now_wall
            link.state = 'unavailable'
            link.reason = 'no_tailscale_ip'
            return

        if now_mono < link.backoff_until:
            link.samples.append(None)
            link.current_ms = None
            link.sampled_at = now_wall
            link.state = 'offline'
            link.reason = 'backoff'
            return

        try:
            raw_result = await self._probe_ping(ip)
        except LocalApiError as err:
            if err.reason == 'timeout':
                self._record_lost(link, target, now_mono, now_wall, 'timeout')
            else:
                link.current_ms = None
                link.sampled_at = now_wall
                link.state = 'unavailable'
                link.reason = err.reason
            return
        except Exception:
            link.current_ms = None
            link.sampled_at = now_wall
            link.state = 'unavailable'
            link.reason = 'daemon_unavailable'
            return

        outcome, ms, reason = parse_ping_result(raw_result)
        if outcome == 'ok' and ms is not None:
            link.consecutive_failures = 0
            link.backoff_until = 0.0
            link.samples.append(ms)
            link.current_ms = ms
            link.last_ok_ms = ms
            link.last_ok_at = now_wall
            link.sampled_at = now_wall
            link.state = 'warning' if ms > WARN_MS else 'live'
            link.reason = ''
        elif outcome == 'lost':
            self._record_lost(link, target, now_mono, now_wall, reason)
        else:
            link.current_ms = None
            link.sampled_at = now_wall
            link.state = 'unavailable'
            link.reason = 'malformed_response'

    def _record_lost(self, link: _LinkState, target: dict, now_mono: float, now_wall: float, reason: str) -> None:
        link.consecutive_failures += 1
        link.samples.append(None)
        link.current_ms = None
        link.sampled_at = now_wall
        link.reason = reason
        if link.consecutive_failures >= OFFLINE_AFTER_FAILURES or target.get('online') is False:
            link.state = 'offline'
            link.backoff_until = now_mono + self.offline_backoff_s
        elif link.last_ok_at is not None and (now_wall - link.last_ok_at) >= STALE_AFTER_S:
            link.state = 'stale'
        else:
            link.state = 'live'

    async def sample_once(self) -> dict:
        """Run one bounded batch across all 4 validated peers and return the compact tick payload."""
        now_mono = float(self._clock())
        now_wall = float(self._wall_clock())
        self.last_tick_at = now_wall
        self.has_sampled = True

        ok = await self._refresh_targets(now_mono, now_wall)
        if ok:
            await asyncio.gather(
                *(self._probe_one(key, self._targets[key], now_mono, now_wall) for key in PEER_ORDER),
            )
        return self.tick_payload()

    def snapshot_payload(self) -> dict:
        return {
            'type': 'snapshot',
            'status': self.daemon_status,
            'reason': self.daemon_reason,
            'ts': round(self.last_tick_at, 1) if self.last_tick_at is not None else round(float(self._wall_clock()), 1),
            'interval_s': self.tick_interval_s,
            'warn_ms': WARN_MS,
            'max_samples': MAX_SAMPLES,
            'links': {key: self._links[key].snapshot_dict() for key in PEER_ORDER},
        }

    def tick_payload(self) -> dict:
        payload = {
            'type': 'tick',
            'status': self.daemon_status,
            'ts': round(self.last_tick_at, 1) if self.last_tick_at is not None else round(float(self._wall_clock()), 1),
            'links': {key: self._links[key].tick_dict() for key in PEER_ORDER},
        }
        if self.daemon_reason:
            payload['reason'] = self.daemon_reason
        return payload


def _encode_ndjson(payload: dict) -> bytes:
    return (json.dumps(payload, separators=(',', ':'), sort_keys=True) + '\n').encode('utf-8')


def _default_owner() -> str:
    import om_settings
    return om_settings.core_snapshot()['linux_user']


def _owner_uid(owner: str) -> int:
    try:
        return pwd.getpwnam(owner).pw_uid
    except KeyError as err:
        raise om_peer.Refusal('caller', 'Owner account unavailable.') from err


def main_controller_facts(
    pid: int,
    uid: int,
    *,
    owner: str | None = None,
    proc: pathlib.Path = pathlib.Path('/proc'),
) -> dict:
    """Verify the connecting peer is the main OM Browser controller.

    Requires verified owner UID (SO_PEERCRED and all four /proc/<pid>/status Uids),
    exact systemd unified cgroup `/om.slice/om-browser.slice/om-browser-controller.service`,
    and normal NoNewPrivileges == 1.
    """
    want_uid = _owner_uid(_default_owner() if owner is None else owner)
    if uid != want_uid:
        raise om_peer.Refusal('caller', 'Only the main OM Browser controller may subscribe.')
    try:
        facts = om_peer.proc_facts(pid, proc)
    except om_peer.Refusal:
        raise
    except (OSError, ValueError, KeyError) as err:
        raise om_peer.Refusal('caller', 'Unable to verify caller process facts.') from err
    ids = facts.get('uids')
    if not isinstance(ids, list) or len(ids) != 4 or any(v != want_uid for v in ids):
        raise om_peer.Refusal('caller', 'Caller UID mismatch or mixed UIDs.')
    if facts.get('no_new_privileges') != MAIN_CONTROLLER_NNP:
        raise om_peer.Refusal('caller', 'Caller NoNewPrivileges mismatch.')
    if facts.get('cgroup') != MAIN_CONTROLLER_CGROUP:
        raise om_peer.Refusal('caller', 'Caller is not the main OM Browser controller.')
    return facts


def _probe_unix_socket_live(path: pathlib.Path) -> bool:
    """Return True if an existing Unix socket has a live listener, False if stale (ECONNREFUSED)."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.setblocking(False)
        try:
            probe.connect(str(path))
            return True
        except BlockingIOError:
            return True
        except ConnectionRefusedError:
            return False
    finally:
        probe.close()


def _prepare_socket_path(path: pathlib.Path) -> None:
    """Remove only a stale owned Unix socket; never unlink regular files, symlinks, or live sockets."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISSOCK(st.st_mode):
        raise OSError(errno.EEXIST, f'Refusing to unlink non-socket path: {path}')
    if st.st_uid != os.geteuid():
        raise PermissionError(errno.EPERM, f'Refusing to unlink socket not owned by current user: {path}')
    try:
        live = _probe_unix_socket_live(path)
    except FileNotFoundError:
        return
    if live:
        raise OSError(errno.EADDRINUSE, f'Refusing to clobber live Unix socket: {path}')
    try:
        st2 = os.lstat(path)
    except FileNotFoundError:
        return
    if (st2.st_dev, st2.st_ino) != (st.st_dev, st.st_ino) or not stat.S_ISSOCK(st2.st_mode) or st2.st_uid != os.geteuid():
        raise OSError(errno.EEXIST, f'Socket path changed during stale-socket check: {path}')
    try:
        path.unlink()
    except FileNotFoundError:
        pass


class LinkLatencyServer:
    """Private local Unix-socket publisher inside `om-comms` (read-only push, zero idle sampling)."""

    def __init__(
        self,
        socket_path: pathlib.Path = LINK_SOCKET_PATH,
        *,
        sampler: LinkLatencySampler | None = None,
        max_subscribers: int = MAX_SUBSCRIBERS,
        owner: str | None = None,
        group: str | None = None,
        log=None,
    ):
        self.socket_path = pathlib.Path(socket_path)
        self.sampler = sampler or LinkLatencySampler()
        self.max_subscribers = max(1, int(max_subscribers))
        default_owner = _default_owner() if owner is None or group is None else ''
        self._owner = default_owner if owner is None else owner
        self._group = default_owner if group is None else group
        self._log = log or (lambda line: None)
        self._server: asyncio.AbstractServer | None = None
        self._bound_socket_id: tuple[int, int] | None = None
        self._clients: set[asyncio.Queue] = set()
        self._writers: set[asyncio.StreamWriter] = set()
        self._sample_task: asyncio.Task | None = None
        self._closed = False

    def _peer_facts(self, pid: int, uid: int) -> dict:
        return main_controller_facts(pid, uid, owner=self._owner)

    @property
    def subscriber_count(self) -> int:
        return len(self._clients)

    @property
    def sampling(self) -> bool:
        return self._sample_task is not None and not self._sample_task.done()

    async def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        _prepare_socket_path(self.socket_path)
        self._server = await asyncio.start_unix_server(
            self._handle_client,
            path=str(self.socket_path),
            limit=4096,
        )
        try:
            st = os.lstat(self.socket_path)
            self._bound_socket_id = (st.st_dev, st.st_ino)
        except OSError:
            self._bound_socket_id = None
        try:
            if os.geteuid() == 0 and self._group:
                gid = pwd.getpwnam(self._group).pw_gid
                os.chown(self.socket_path, -1, gid)
        except (KeyError, OSError):
            pass
        try:
            os.chmod(self.socket_path, 0o660)
        except OSError:
            pass

    def _ensure_sampling(self) -> None:
        if self._closed or not self._clients:
            return
        if self._sample_task is None or self._sample_task.done():
            self._sample_task = asyncio.create_task(self._sample_loop())

    def _stop_sampling(self) -> None:
        task = self._sample_task
        self._sample_task = None
        if task is not None and not task.done():
            task.cancel()

    def _broadcast(self, raw: bytes) -> None:
        for q in list(self._clients):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(raw)
            except asyncio.QueueFull:
                pass

    async def _sample_loop(self) -> None:
        try:
            while not self._closed and self._clients:
                started = float(self.sampler._clock())
                was_cold = not self.sampler.has_sampled
                tick = await self.sampler.sample_once()
                if not self._clients or self._closed:
                    break
                payload = self.sampler.snapshot_payload() if was_cold else tick
                self._broadcast(_encode_ndjson(payload))
                elapsed = max(0.0, float(self.sampler._clock()) - started)
                delay = max(0.05, self.sampler.tick_interval_s - elapsed)
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            self._log(f'link-latency loop error ({type(err).__name__})')

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._closed or len(self._clients) >= self.max_subscribers:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            return

        sock = writer.get_extra_info('socket')
        if sock is None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            return

        try:
            peer = om_peer.Peer(sock, self._peer_facts)
        except (om_peer.Refusal, OSError, ValueError) as err:
            self._log(f'link-latency peer refused ({type(err).__name__})')
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            return

        loop = asyncio.get_running_loop()
        peer_exited = asyncio.Event()
        peer_fd = peer.fd
        reader_added = False

        def _on_peer_exit() -> None:
            peer_exited.set()
            try:
                loop.remove_reader(peer_fd)
            except Exception:
                pass

        try:
            loop.add_reader(peer_fd, _on_peer_exit)
            reader_added = True
        except Exception:
            peer.close()
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            return

        q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=MAX_CLIENT_QUEUE)
        self._clients.add(q)
        self._writers.add(writer)
        self._ensure_sampling()

        async def _watch_eof() -> None:
            # Read-only subscription: clients never send probe params; close on any unsolicited write or EOF.
            try:
                data = await reader.read(64)
                if data or data == b'':
                    return
            except Exception:
                return

        async def _pump_writes() -> None:
            if self.sampler.has_sampled:
                peer.check()
                writer.write(_encode_ndjson(self.sampler.snapshot_payload()))
                await writer.drain()
            while True:
                msg = await q.get()
                if msg is None:
                    break
                peer.check()
                writer.write(msg)
                await writer.drain()

        eof_task = asyncio.create_task(_watch_eof())
        write_task = asyncio.create_task(_pump_writes())
        exit_task = asyncio.create_task(peer_exited.wait())
        try:
            done, pending = await asyncio.wait(
                (eof_task, write_task, exit_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                try:
                    task.result()
                except (om_peer.Refusal, ConnectionError, OSError, asyncio.CancelledError):
                    pass
        finally:
            if reader_added:
                try:
                    loop.remove_reader(peer_fd)
                except Exception:
                    pass
            peer.close()
            self._clients.discard(q)
            self._writers.discard(writer)
            if not self._clients:
                self._stop_sampling()
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def close(self) -> None:
        self._closed = True
        task = self._sample_task
        self._sample_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        for q in list(self._clients):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass
        for w in list(self._writers):
            try:
                w.close()
            except Exception:
                pass
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None
        bound_id = self._bound_socket_id
        self._bound_socket_id = None
        if bound_id is not None:
            try:
                st = os.lstat(self.socket_path)
                if stat.S_ISSOCK(st.st_mode) and (st.st_dev, st.st_ino) == bound_id:
                    self.socket_path.unlink()
            except (FileNotFoundError, OSError):
                pass
