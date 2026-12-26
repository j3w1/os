"""Durable wake latch, semantic roster fingerprint, and resident input watcher for /om projection (#590 item 33).

Provides the shared, zero-SQLite primitives linking:
  - Resident inotify watching (`ce-om-comms.service`) over Pod objective repo files, admin store files/dirs,
    dev release stamp/receipt, monitor quota caches, and semantic worker/route roster state;
  - Durable pending wake latch (`/run/ce-admin/om/wake.pending`) watched by `ce-om-projection.path`
    via `PathExists=` (eliminating edge-triggered `PathChanged=` drop races while the oneshot is active);
  - Bounded semantic roster digest filtering volatile message-only fields (`said`, `said_at`) with explicit
    non-authoritative disposition on missing, inaccessible, malformed, or truncated metadata.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import errno
import hashlib
import json
import math
import os
import pathlib
import pwd
import secrets
import stat
import time

import ce_core as c

WAKE_DIR = pathlib.Path('/run/ce-admin/om')
WAKE_PENDING_NAME = 'wake.pending'
WAKE_PENDING_PATH = WAKE_DIR / WAKE_PENDING_NAME
ROSTER_STATE_NAME = 'roster-state.json'
REFRESH_REQUEST_DIR = pathlib.Path('/run/ce-admin/om-refresh')
REFRESH_REQUEST_NAME = 'refresh.req'
REFRESH_REQUEST_PATH = REFRESH_REQUEST_DIR / REFRESH_REQUEST_NAME

ROSTER_MAX = 64
ROSTER_MAX_BYTES = 256 * 1024
ROSTER_STATE_MAX_BYTES = 8 * 1024
ROSTER_STATE_VERSION = 1
ROSTER_STATE_MAX_AGE_S = 360.0
_ROSTER_STATE_KEYS = frozenset({
    'v', 'status', 'at', 'db_identity', 'db_generation',
    'metadata_status', 'metadata_token', 'producer',
    'roster_sha256', 'roster_stat', 'dispatch_proofs',
})
_BOOT_ID_PATH = pathlib.Path('/proc/sys/kernel/random/boot_id')
_PROC_ROOT = pathlib.Path('/proc')
_PROC_STAT_MAX_BYTES = 4096
_BOOT_ID_MAX_BYTES = 128
_PRODUCER_KEYS = frozenset({'boot_id', 'pid', 'start_ticks'})
_TERMINAL_PROC_STATES = frozenset({'Z', 'X', 'x'})
_PID_MAX_BOUND = 4_194_304
_AUTO_PRODUCER = object()
_HEX_LOWER = frozenset('0123456789abcdef')
ROSTER_VOLATILE_KEYS = frozenset({'said', 'said_at'})
_ROSTER_STR_KEYS = (
    'state', 'role', 'label', 'agent', 'model', 'effort', 'pool', 'handle',
    'parent_id', 'parent_handle', 'worktree', 'route_source', 'said', 'said_at',
    'since', 'run_id', 'task_id', 'tab_role',
)

ADMIN_WATCH_FILES = frozenset({'state.json', 'board.json', 'steps.json', 'watch.json'})
ADMIN_WATCH_DIRS = ('roles', 'ops', 'owner-requests', 'requests', 'orca-resume')
MONITOR_WATCH_FILES = frozenset({
    'orca-quota-cache.json',
    'orca-quota-history.json',
})
POD_WATCH_MAX_REPOS = 128

# Linux inotify constants (x86_64 / aarch64)
IN_MODIFY = 0x00000002
IN_ATTRIB = 0x00000004
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000
IN_ISDIR = 0x40000000
IN_NONBLOCK = 0o4000
IN_CLOEXEC = 0o2000000

DIR_WATCH_MASK = (
    IN_MODIFY | IN_CLOSE_WRITE | IN_MOVED_FROM | IN_MOVED_TO
    | IN_CREATE | IN_DELETE | IN_DELETE_SELF | IN_MOVE_SELF
)
ANCESTOR_WATCH_MASK = IN_CREATE | IN_MOVED_TO | IN_DELETE_SELF | IN_MOVE_SELF
_FILE_EVENT_MASK = IN_MODIFY | IN_CLOSE_WRITE | IN_MOVED_FROM | IN_MOVED_TO | IN_CREATE | IN_DELETE
_DIR_CHANGE_MASK = IN_CREATE | IN_MOVED_TO | IN_DELETE | IN_MOVED_FROM
_SELF_GONE_MASK = IN_DELETE_SELF | IN_MOVE_SELF | IN_IGNORED


def _owner_gid() -> int | None:
    if os.geteuid() != 0:
        return None
    try:
        return pwd.getpwnam(c.OWNER).pw_gid
    except KeyError:
        return None


def _fchown_fchmod_dir(path: pathlib.Path, uid: int, gid: int, mode: int) -> None:
    """Apply ownership and mode on an opened, verified directory descriptor (no symlink follow)."""
    fd = -1
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | getattr(os, 'O_DIRECTORY', 0)
    try:
        fd = os.open(path, flags)
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise OSError(errno.ENOTDIR, 'expected directory')
        os.fchown(fd, uid, gid)
        os.fchmod(fd, mode)
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)


def request_wake(path: pathlib.Path = WAKE_PENDING_PATH, *, reason: str = '',
                 mode: int = 0o640) -> bool:
    """Atomically create or replace a durable pending wake latch file (no symlink follow)."""
    target = pathlib.Path(path)
    parent = target.parent
    tmp: pathlib.Path | None = None
    fd = -1
    try:
        parent.mkdir(parents=True, exist_ok=True)
        gid = _owner_gid()
        if gid is not None and parent == WAKE_DIR:
            _fchown_fchmod_dir(parent, 0, gid, 0o750)
        tag = str(reason or '').strip().replace('\n', ' ')[:120]
        body = (f'{time.time():.6f} {tag}\n' if tag else f'{time.time():.6f}\n').encode('utf-8')
        tmp = parent / f'.{target.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}'
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
        with os.fdopen(fd, 'wb') as fh:
            fd = -1
            info = os.fstat(fh.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError(errno.EINVAL, 'wake temp file is not regular')
            fh.write(body)
            fh.flush()
            if gid is not None and parent in (WAKE_DIR, REFRESH_REQUEST_DIR):
                os.fchown(fh.fileno(), 0, gid)
            os.fchmod(fh.fileno(), mode)
        os.replace(tmp, target)
        tmp = None
        return True
    except OSError:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
        return False


def clear_pending(path: pathlib.Path = WAKE_PENDING_PATH) -> bool:
    """Remove a pending wake file once; True if it existed and was removed, False if absent."""
    try:
        os.unlink(pathlib.Path(path))
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def clear_wake_latches(*, wake_path: pathlib.Path = WAKE_PENDING_PATH,
                       refresh_path: pathlib.Path = REFRESH_REQUEST_PATH) -> dict[str, bool]:
    """Clear durable wake and explicit refresh latches once under publisher lock before sampling."""
    return {
        'wake': clear_pending(wake_path),
        'refresh': clear_pending(refresh_path),
    }


def semantic_roster_entries(agents: list[dict]) -> list[dict]:
    """Strip volatile message-only keys (`said`, `said_at`) from existing roster rows."""
    cleaned = []
    for row in agents or ():
        if not isinstance(row, dict):
            continue
        cleaned.append({k: v for k, v in row.items() if k not in ROSTER_VOLATILE_KEYS})
    return cleaned


def semantic_roster_digest(agents: list[dict]) -> str:
    """Deterministic digest of live worker and route state ignoring volatile message-only fields."""
    canonical = json.dumps(semantic_roster_entries(agents), sort_keys=True, separators=(',', ':'))
    return 'sha256:' + hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def roster_dispatch_count(agents: list[dict]) -> int:
    """Count live worker dispatches in a roster snapshot (excluding service rows)."""
    return sum(1 for row in (agents or ()) if isinstance(row, dict) and str(row.get('dispatch_id') or '').strip())


def roster_state_path(roster_path: pathlib.Path) -> pathlib.Path:
    """Companion producer evidence state file adjacent to `roster.json` (never alters public comms output)."""
    return pathlib.Path(roster_path).with_name(ROSTER_STATE_NAME)


def _valid_metadata_token(value) -> bool:
    """Validate bounded authoritative truncated-roster metadata generation token (`meta:<rev>:<sha256>`)."""
    if not isinstance(value, str):
        return False
    if not value.startswith('meta:') or len(value) < 10 or len(value) > 256:
        return False
    return all(33 <= ord(ch) <= 126 for ch in value)


def _unique_json_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError('duplicate JSON key')
        out[key] = value
    return out


def _loads_unique_json(raw: bytes):
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_json_pairs)
    except (UnicodeDecodeError, ValueError, RecursionError) as err:
        raise ValueError(str(err)) from None


def _parse_iso_timestamp(value) -> float | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) < 10 or len(text) > 40:
        return None
    try:
        parsed = dt.datetime.fromisoformat(text[:-1] + '+00:00' if text.endswith('Z') else text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    try:
        ts = parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return None
    return ts if math.isfinite(ts) and ts > 1_000_000_000.0 else None


def _valid_hex64(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _HEX_LOWER for ch in value)


def _valid_stat_tuple(value) -> bool:
    return (isinstance(value, list) and len(value) == 5
            and all(type(x) is int for x in value) and value[4] >= 0)


def _stat_reg_tuple(path: pathlib.Path, *, follow_symlinks: bool = False) -> list[int] | None:
    try:
        info = path.stat() if follow_symlinks else path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size]


def _valid_db_generation(value) -> bool:
    if not isinstance(value, dict) or set(value) != {'db', 'wal'}:
        return False
    return _valid_stat_tuple(value.get('db')) and (value.get('wal') is None or _valid_stat_tuple(value.get('wal')))


def db_generation(db_path: pathlib.Path) -> dict | None:
    """Current `(db, wal)` regular-file stat generation for `orca_db` without opening SQLite."""
    db_p = pathlib.Path(db_path)
    db_stat = _stat_reg_tuple(db_p, follow_symlinks=True)
    if db_stat is None:
        return None
    wal_p = pathlib.Path(str(db_p) + '-wal')
    try:
        wal_info = wal_p.stat()
    except FileNotFoundError:
        wal_stat = None
    except OSError:
        return None
    else:
        if not stat.S_ISREG(wal_info.st_mode):
            return None
        wal_stat = [wal_info.st_dev, wal_info.st_ino, wal_info.st_mtime_ns, wal_info.st_ctime_ns, wal_info.st_size]
    return {'db': db_stat, 'wal': wal_stat}


def roster_dispatch_proof(*, run_id: str, task_id: str, dispatch_id: str, runtime_epoch: str,
                          assignee_handle: str, worker_terminal_handle: str,
                          pane_key: str, process_incarnation: str, worktree_id: str) -> str | None:
    """Compact SHA-256 proof digest binding one exact native Orca dispatch tuple without exposing raw IDs."""
    fields = (run_id, task_id, dispatch_id, runtime_epoch, assignee_handle,
              worker_terminal_handle, pane_key, process_incarnation, worktree_id)
    if not all(isinstance(v, str) and bool(v) for v in fields):
        return None
    canonical = json.dumps(['ce-roster-proof/v1', *fields], separators=(',', ':'))
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _valid_dispatch_proofs(value, *, cap: int = ROSTER_MAX) -> bool:
    if not isinstance(value, dict) or len(value) > max(1, int(cap)):
        return False
    for key, digest in value.items():
        if not isinstance(key, str) or not key.isascii() or not key.isdigit() or str(int(key)) != key:
            return False
        if not _valid_hex64(digest):
            return False
    return True


def _valid_boot_id(value) -> bool:
    return (isinstance(value, str) and 8 <= len(value) <= 64
            and all(33 <= ord(ch) <= 126 for ch in value))


def _read_boot_id(boot_id_path: pathlib.Path = _BOOT_ID_PATH) -> str | None:
    raw, err = _read_bounded_bytes(pathlib.Path(boot_id_path), _BOOT_ID_MAX_BYTES)
    if err is not None or raw is None:
        return None
    try:
        text = raw.decode('ascii').strip()
    except UnicodeDecodeError:
        return None
    return text if _valid_boot_id(text) else None


def _parse_proc_stat(raw: bytes, expected_pid: int) -> tuple[str, int] | None:
    text = raw.decode('utf-8', errors='replace')
    lparen = text.find(' (')
    rparen = text.rfind(') ')
    if lparen <= 0 or rparen <= lparen:
        return None
    if text[:lparen].strip() != str(expected_pid):
        return None
    tail = text[rparen + 2:]
    if '\n' in tail.rstrip('\r\n'):
        return None
    fields = tail.split()
    if len(fields) < 20:
        return None
    state = fields[0]
    if len(state) != 1 or not state.isascii() or not state.isalpha():
        return None
    start_s = fields[19]
    if not start_s.isascii() or not start_s.isdigit():
        return None
    return state, int(start_s)


def _read_proc_stat(pid: int, *, proc_root: pathlib.Path = _PROC_ROOT) -> tuple[str, int] | None:
    if type(pid) is not int or not (0 < pid <= _PID_MAX_BOUND):
        return None
    stat_path = pathlib.Path(proc_root) / str(pid) / 'stat'
    raw, err = _read_bounded_bytes(stat_path, _PROC_STAT_MAX_BYTES)
    if err is not None or raw is None:
        return None
    return _parse_proc_stat(raw, pid)


def _valid_producer_identity(value) -> bool:
    if not isinstance(value, dict) or set(value) != _PRODUCER_KEYS:
        return False
    pid = value.get('pid')
    start_ticks = value.get('start_ticks')
    return (
        _valid_boot_id(value.get('boot_id'))
        and type(pid) is int and 0 < pid <= _PID_MAX_BOUND
        and type(start_ticks) is int and start_ticks >= 0
    )


def current_producer_identity(*, proc_root: pathlib.Path = _PROC_ROOT,
                              boot_id_path: pathlib.Path = _BOOT_ID_PATH) -> dict | None:
    """Kernel-verified `(boot_id, pid, start_ticks)` identity of the current live producer process."""
    boot_id = _read_boot_id(boot_id_path)
    if boot_id is None:
        return None
    pid = os.getpid()
    pstat = _read_proc_stat(pid, proc_root=proc_root)
    if pstat is None:
        return None
    state, start_ticks = pstat
    if state in _TERMINAL_PROC_STATES:
        return None
    return {'boot_id': boot_id, 'pid': pid, 'start_ticks': start_ticks}


def producer_is_alive(producer, *, proc_root: pathlib.Path = _PROC_ROOT,
                      boot_id_path: pathlib.Path = _BOOT_ID_PATH) -> bool:
    """True only when `producer` matches a live non-terminal process with the same boot_id and start_ticks."""
    if not _valid_producer_identity(producer):
        return False
    cur_boot = _read_boot_id(boot_id_path)
    if cur_boot is None or cur_boot != producer['boot_id']:
        return False
    pstat = _read_proc_stat(producer['pid'], proc_root=proc_root)
    if pstat is None:
        return False
    state, start_ticks = pstat
    if state in _TERMINAL_PROC_STATES:
        return False
    return start_ticks == producer['start_ticks']


def _producer_token(producer: dict) -> str:
    raw = f"{producer['boot_id']}:{producer['pid']}:{producer['start_ticks']}".encode('ascii')
    return hashlib.sha256(raw).hexdigest()[:16]


def write_roster_state(roster_path: pathlib.Path, *, status: str,
                       db_identity: list[int] | None = None,
                       db_generation: dict | None = None,
                       metadata_status: str | None = None,
                       metadata_token: str | None = None,
                       roster_sha256: str | None = None,
                       roster_stat: list[int] | None = None,
                       dispatch_proofs: dict[str, str] | None = None,
                       producer: dict | None | object = _AUTO_PRODUCER,
                       at: str | None = None) -> bool:
    """Atomically publish companion worker-evidence status next to `roster.json` without touching public comms."""
    target = roster_state_path(roster_path)
    parent = target.parent
    tmp: pathlib.Path | None = None
    fd = -1
    payload: dict = {
        'v': ROSTER_STATE_VERSION,
        'status': str(status),
        'at': at or dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
    }
    if isinstance(db_identity, list) and len(db_identity) == 2 and all(type(x) is int for x in db_identity):
        payload['db_identity'] = db_identity
    if _valid_db_generation(db_generation):
        payload['db_generation'] = db_generation
    if isinstance(metadata_status, str) and metadata_status:
        payload['metadata_status'] = metadata_status
    if _valid_metadata_token(metadata_token):
        payload['metadata_token'] = metadata_token
    if producer is _AUTO_PRODUCER:
        resolved_producer = current_producer_identity() if str(status) == 'ok' else None
    else:
        resolved_producer = producer
    if _valid_producer_identity(resolved_producer):
        payload['producer'] = {
            'boot_id': resolved_producer['boot_id'],
            'pid': resolved_producer['pid'],
            'start_ticks': resolved_producer['start_ticks'],
        }
    if _valid_hex64(roster_sha256):
        payload['roster_sha256'] = roster_sha256
    if _valid_stat_tuple(roster_stat):
        payload['roster_stat'] = roster_stat
    if dispatch_proofs is not None and _valid_dispatch_proofs(dispatch_proofs):
        payload['dispatch_proofs'] = dispatch_proofs
    data = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
    if len(data) > ROSTER_STATE_MAX_BYTES:
        return False
    try:
        parent.mkdir(parents=True, exist_ok=True)
        gid = _owner_gid()
        if gid is not None and parent == WAKE_DIR:
            _fchown_fchmod_dir(parent, 0, gid, 0o750)
        tmp = parent / f'.{target.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}'
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o640)
        with os.fdopen(fd, 'wb') as fh:
            fd = -1
            info = os.fstat(fh.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError(errno.EINVAL, 'roster state temp file is not regular')
            fh.write(data)
            fh.flush()
            if gid is not None and parent == WAKE_DIR:
                os.fchown(fh.fileno(), 0, gid)
            os.fchmod(fh.fileno(), 0o640)
        os.replace(tmp, target)
        tmp = None
        return True
    except OSError:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
        return False


def _read_bounded_bytes(path: pathlib.Path, max_bytes: int) -> tuple[bytes | None, str | None]:
    """Read a regular file up to `max_bytes` without blocking on FIFOs, following symlinks, or buffering unbounded data."""
    fd = -1
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, 'absent'
    except (NotADirectoryError, IsADirectoryError):
        return None, 'malformed'
    except OSError as err:
        if err.errno in (errno.ENXIO, errno.EISDIR):
            return None, 'malformed'
        return None, f'inaccessible:{type(err).__name__}'
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, 'malformed'
        if info.st_size > max_bytes:
            return None, 'oversize'
        with os.fdopen(fd, 'rb') as fh:
            fd = -1
            raw = fh.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return None, 'oversize'
        return raw, None
    except OSError as err:
        return None, f'inaccessible:{type(err).__name__}'
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)


def _valid_roster_row(row) -> bool:
    if not isinstance(row, dict):
        return False
    ident = row.get('id')
    if not isinstance(ident, str) or not ident.strip():
        return False
    dispatch_id = row.get('dispatch_id')
    has_dispatch = isinstance(dispatch_id, str) and bool(dispatch_id.strip())
    is_service = row.get('kind') == 'service' and isinstance(row.get('state'), str) and bool(row['state'].strip())
    if not has_dispatch and not is_service:
        return False
    for key in _ROSTER_STR_KEYS:
        if key in row and row[key] is not None and not isinstance(row[key], str):
            return False
    return True


def _lstat_reg_id(path: pathlib.Path) -> tuple[int, int, int, int] | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)


def _read_semantic_roster(roster_path: pathlib.Path, *, orca_db: pathlib.Path | None = None,
                          roster_max: int = ROSTER_MAX,
                          max_bytes: int = ROSTER_MAX_BYTES,
                          now: float | None = None,
                          max_age: float = ROSTER_STATE_MAX_AGE_S,
                          proc_root: pathlib.Path | None = None,
                          boot_id_path: pathlib.Path | None = None) -> tuple[str, str | None, dict | None]:
    """Validate `roster.json` against companion `roster-state.json` (producer, freshness, DB identity, stability)."""
    rpath = pathlib.Path(roster_path)
    spath = roster_state_path(rpath)
    eff_proc_root = _PROC_ROOT if proc_root is None else pathlib.Path(proc_root)
    eff_boot_id_path = _BOOT_ID_PATH if boot_id_path is None else pathlib.Path(boot_id_path)
    now_ts = time.time() if now is None else float(now)
    valid_clock = (math.isfinite(now_ts) and now_ts > 1_000_000_000.0
                   and math.isfinite(max_age) and max_age > 0)
    state_stat_before = _lstat_reg_id(spath)
    state_raw, state_err = _read_bounded_bytes(spath, ROSTER_STATE_MAX_BYTES)
    state_doc: dict | None = None
    state_producer: dict | None = None
    validated_db_id: tuple[int, int] | None = None
    db_stat_checked = False
    state_has_verified_db_id = False

    def _stat_orca_db() -> tuple[tuple[int, int] | None, tuple[str, str | None] | None]:
        try:
            db_st = pathlib.Path(orca_db).stat()
        except FileNotFoundError:
            return None, ('orca-roster:db-absent', 'orca-roster:unavailable')
        except NotADirectoryError:
            return None, ('orca-roster:db-malformed', 'orca-roster:unavailable')
        except OSError as err:
            return None, (f'orca-roster:db-inaccessible:{type(err).__name__}', 'orca-db:inaccessible')
        if not stat.S_ISREG(db_st.st_mode):
            return None, ('orca-roster:db-malformed', 'orca-roster:unavailable')
        return (db_st.st_dev, db_st.st_ino), None

    if state_err is None and state_raw is not None:
        try:
            parsed_state = _loads_unique_json(state_raw)
        except ValueError:
            return 'orca-roster:state-malformed', 'orca-roster:unavailable', None
        if not isinstance(parsed_state, dict) or parsed_state.get('status') != 'ok':
            return 'orca-roster:unavailable', 'orca-roster:unavailable', None
        state_ts = _parse_iso_timestamp(parsed_state.get('at'))
        if state_ts is None:
            return 'orca-roster:unavailable', 'orca-roster:unavailable', None
        state_doc = parsed_state
        db_id = state_doc.get('db_identity')
        if orca_db is not None:
            db_stat_checked = True
            validated_db_id, db_fail = _stat_orca_db()
            if db_fail is not None:
                return db_fail[0], db_fail[1], None
            if isinstance(db_id, list) and len(db_id) == 2 and all(type(x) is int for x in db_id):
                if [validated_db_id[0], validated_db_id[1]] != db_id:
                    return 'orca-roster:db-replaced', 'orca-roster:db-replaced', None
                state_has_verified_db_id = True
            else:
                return 'orca-roster:state-malformed', 'orca-roster:unavailable', None
        elif db_id is not None and not (isinstance(db_id, list) and len(db_id) == 2 and all(type(x) is int for x in db_id)):
            return 'orca-roster:state-malformed', 'orca-roster:unavailable', None
        if not valid_clock or state_ts > now_ts or (now_ts - state_ts) > max_age:
            return 'orca-roster:stale', 'orca-roster:unavailable', None
        raw_producer = state_doc.get('producer')
        if not _valid_producer_identity(raw_producer):
            return 'orca-roster:producer-unknown', 'orca-roster:unavailable', None
        if not producer_is_alive(raw_producer, proc_root=eff_proc_root, boot_id_path=eff_boot_id_path):
            return 'orca-roster:producer-unavailable', 'orca-roster:unavailable', None
        state_producer = raw_producer
    elif state_err not in (None, 'absent'):
        return f'orca-roster:state-{state_err}', 'orca-roster:unavailable', None

    raw, read_err = _read_bounded_bytes(rpath, max(1, int(max_bytes)))
    if read_err == 'absent':
        if orca_db is None:
            if state_err is None:
                _sr, se_after = _read_bounded_bytes(spath, ROSTER_STATE_MAX_BYTES)
                if se_after != 'absent':
                    return 'orca-roster:missing', 'orca-roster:missing', None
            return 'orca-roster:absent', None, None
        try:
            db_st = pathlib.Path(orca_db).stat()
        except FileNotFoundError:
            if state_err is None:
                _sr, se_after = _read_bounded_bytes(spath, ROSTER_STATE_MAX_BYTES)
                if se_after != 'absent':
                    return 'orca-roster:db-absent', 'orca-roster:unavailable', None
            return 'orca-roster:absent', None, None
        except NotADirectoryError:
            return 'orca-roster:db-malformed', 'orca-roster:unavailable', None
        except OSError as err:
            return f'orca-roster:db-inaccessible:{type(err).__name__}', 'orca-db:inaccessible', None
        if not stat.S_ISREG(db_st.st_mode):
            return 'orca-roster:db-malformed', 'orca-roster:unavailable', None
        return 'orca-roster:missing', 'orca-roster:missing', None
    if read_err == 'oversize':
        return 'orca-roster:oversize', 'orca-roster:oversize', None
    if read_err == 'malformed':
        return 'orca-roster:malformed', 'orca-roster:malformed', None
    if read_err is not None or raw is None:
        return f'orca-roster:{read_err}', 'orca-roster:inaccessible', None

    if orca_db is not None and not db_stat_checked:
        validated_db_id, db_fail = _stat_orca_db()
        if db_fail is not None:
            return db_fail[0], db_fail[1], None

    try:
        doc = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return 'orca-roster:malformed', 'orca-roster:malformed', None

    roster_ts = _parse_iso_timestamp(doc.get('at')) if isinstance(doc, dict) else None
    if (not isinstance(doc, dict) or not isinstance(doc.get('agents'), list)
            or roster_ts is None):
        return 'orca-roster:malformed', 'orca-roster:malformed', None

    cap = max(1, int(roster_max))
    agents = doc['agents']
    if len(agents) > cap + 8:
        return 'orca-roster:oversize', 'orca-roster:oversize', None
    if not all(_valid_roster_row(row) for row in agents):
        return 'orca-roster:malformed', 'orca-roster:malformed', None

    if (orca_db is not None and not state_has_verified_db_id) or state_producer is None:
        return 'orca-roster:state-missing', 'orca-roster:state-missing', None

    # Re-validate the authoritative DB generation, companion state, and producer liveness AFTER
    # consuming `roster.json` so a DB replacement, daemon death, or companion transition mid-read can never skip.
    if orca_db is not None:
        after_db_id, after_db_fail = _stat_orca_db()
        if after_db_fail is not None:
            return after_db_fail[0], after_db_fail[1], None
        if after_db_id != validated_db_id:
            return 'orca-roster:db-replaced', 'orca-roster:db-replaced', None

    state_raw_after, state_err_after = _read_bounded_bytes(spath, ROSTER_STATE_MAX_BYTES)
    state_stat_after = _lstat_reg_id(spath)
    if state_err_after != state_err:
        return 'orca-roster:unavailable', 'orca-roster:unavailable', None
    if state_err is None:
        if state_raw_after != state_raw or (state_stat_before is not None and state_stat_after != state_stat_before):
            try:
                parsed_after = _loads_unique_json(state_raw_after) if state_raw_after is not None else None
            except ValueError:
                parsed_after = None
            if (isinstance(parsed_after, dict) and parsed_after.get('status') == 'ok'
                    and state_doc is not None and parsed_after.get('db_identity') != state_doc.get('db_identity')):
                return 'orca-roster:db-replaced', 'orca-roster:db-replaced', None
            return 'orca-roster:unavailable', 'orca-roster:unavailable', None
        if orca_db is not None:
            final_db_id, final_db_fail = _stat_orca_db()
            if final_db_fail is not None:
                return final_db_fail[0], final_db_fail[1], None
            if final_db_id != validated_db_id:
                return 'orca-roster:db-replaced', 'orca-roster:db-replaced', None
        if not producer_is_alive(state_producer, proc_root=eff_proc_root, boot_id_path=eff_boot_id_path):
            return 'orca-roster:producer-unavailable', 'orca-roster:unavailable', None

    digest = semantic_roster_digest(agents)
    db_part = f':db:{validated_db_id[0]}:{validated_db_id[1]}' if validated_db_id is not None else ''
    proc_part = f':p:{_producer_token(state_producer)}'
    display_doc = (
        {
            'agents': agents,
            'at': doc['at'],
            'state_at': state_doc['at'],
            'truncated': roster_dispatch_count(agents) >= cap,
        }
        if state_doc is not None and roster_ts <= now_ts
        else None
    )
    if roster_dispatch_count(agents) >= cap:
        meta_status = state_doc.get('metadata_status') if isinstance(state_doc, dict) else None
        meta_token = state_doc.get('metadata_token') if isinstance(state_doc, dict) else None
        if (state_doc is not None and meta_status == 'ok' and _valid_metadata_token(meta_token)
                and (orca_db is None or state_has_verified_db_id)):
            return f'orca-roster:v1:{digest}:{meta_token}{db_part}{proc_part}', None, display_doc
        return f'orca-roster:truncated:{digest}{db_part}{proc_part}', 'orca-roster:truncated', display_doc
    return f'orca-roster:v1:{digest}{db_part}{proc_part}', None, display_doc


def roster_metadata_token(roster_path: pathlib.Path, *, orca_db: pathlib.Path | None = None,
                          roster_max: int = ROSTER_MAX,
                          max_bytes: int = ROSTER_MAX_BYTES,
                          now: float | None = None,
                          max_age: float = ROSTER_STATE_MAX_AGE_S,
                          proc_root: pathlib.Path | None = None,
                          boot_id_path: pathlib.Path | None = None) -> tuple[str, str | None]:
    """Read bounded semantic Orca worker/route generation from `roster.json` (zero SQLite connections).

    Returns `(token, incomplete_reason)`:
      - Authoritative when `roster.json` is bounded, readable, valid (structured rows + real ISO timestamp),
        matches companion producer availability, live producer incarnation `(boot_id, pid, start_ticks)`,
        bounded non-future freshness (`now - at <= max_age`), and DB identity across the full companion +
        roster sample (no DB replacement, daemon death, or companion transition mid-read), and either is
        strictly below `roster_max` or carries a verified bounded companion `metadata_token`
        (`metadata_status == 'ok'`) covering workers beyond the visible cap, or when both `roster.json`
        and `orca_db` are absent (`ENOENT`).
      - Non-authoritative (`incomplete_reason != None`) when metadata is missing while `orca_db` exists,
        inaccessible (`PermissionError`/other `OSError`), oversize, malformed, stale/dead/unknown producer,
        unavailable/replaced DB, or at/above the bounded `roster_max` cap without verified companion metadata
        evidence. Never opens `orca_db` or reads `-wal`/`-shm`.
    """
    token, incomplete, _doc = _read_semantic_roster(
        roster_path, orca_db=orca_db, roster_max=roster_max, max_bytes=max_bytes,
        now=now, max_age=max_age, proc_root=proc_root, boot_id_path=boot_id_path,
    )
    return token, incomplete


def read_display_roster(roster_path: pathlib.Path, *, orca_db: pathlib.Path | None = None,
                        roster_max: int = ROSTER_MAX,
                        max_bytes: int = ROSTER_MAX_BYTES,
                        now: float | None = None,
                        max_age: float = ROSTER_STATE_MAX_AGE_S,
                        proc_root: pathlib.Path | None = None,
                        boot_id_path: pathlib.Path | None = None) -> dict | None:
    """Bounded semantic resident-roster reader for display projection only (zero SQLite connections).

    Reuses the exact semantic companion, live-producer, freshness, DB-identity, row-shape, and post-read
    stability checks of `roster_metadata_token()` without requiring the automation-grade `db_generation`,
    `roster_sha256`/`roster_stat`, or `dispatch_proofs` fields enforced by `read_verified_roster()`.
    Producer invalidation contract: when `RosterWriter.publish()` fails with `OSError`, `run_comms_daemon`
    promptly overwrites any existing companion with `status='unavailable'` (and schedules a wake);
    `_read_semantic_roster()` rejects any non-`'ok'` companion (`None`) so stale rows left on disk by a
    failed write are never projected, while ordinary heartbeat-only `'ok'` companions remain accepted.
    Never use for control decisions or folder/worker authority evidence.
    """
    _token, _incomplete, doc = _read_semantic_roster(
        roster_path, orca_db=orca_db, roster_max=roster_max, max_bytes=max_bytes,
        now=now, max_age=max_age, proc_root=proc_root, boot_id_path=boot_id_path,
    )
    return doc


def read_verified_roster(roster_path: pathlib.Path, *, orca_db: pathlib.Path,
                         now: float | None = None,
                         max_age: float = ROSTER_STATE_MAX_AGE_S,
                         roster_max: int = ROSTER_MAX,
                         max_bytes: int = ROSTER_MAX_BYTES,
                         proc_root: pathlib.Path | None = None,
                         boot_id_path: pathlib.Path | None = None) -> dict | None:
    """Strictly verify `roster.json` against its private companion `roster-state.json` (zero SQLite).

    Binds exact payload SHA-256 + roster stat identity, current `(db, wal)` generation, live producer
    incarnation `(boot_id, pid, start_ticks)`, bounded fresh non-future timestamps, strict
    duplicate-key/version checks, and per-index native dispatch proof hashes. Fails closed (returns None)
    on any mismatch, change, staleness, dead/unknown producer, future timestamp, or race.
    """
    rpath = pathlib.Path(roster_path)
    spath = roster_state_path(rpath)
    odb = pathlib.Path(orca_db)
    eff_proc_root = _PROC_ROOT if proc_root is None else pathlib.Path(proc_root)
    eff_boot_id_path = _BOOT_ID_PATH if boot_id_path is None else pathlib.Path(boot_id_path)
    now_ts = time.time() if now is None else float(now)
    if not (math.isfinite(now_ts) and now_ts > 1_000_000_000.0 and math.isfinite(max_age) and max_age > 0):
        return None
    cap = max(1, int(roster_max))

    state_stat_before = _stat_reg_tuple(spath, follow_symlinks=False)
    if state_stat_before is None:
        return None
    state_raw, state_err = _read_bounded_bytes(spath, ROSTER_STATE_MAX_BYTES)
    if state_err is not None or state_raw is None:
        return None
    try:
        state_doc = _loads_unique_json(state_raw)
    except ValueError:
        return None
    if (not isinstance(state_doc, dict)
            or not set(state_doc) <= _ROSTER_STATE_KEYS
            or type(state_doc.get('v')) is not int or state_doc['v'] != ROSTER_STATE_VERSION
            or state_doc.get('status') != 'ok'):
        return None
    state_ts = _parse_iso_timestamp(state_doc.get('at'))
    if state_ts is None or state_ts > now_ts or now_ts - state_ts > max_age:
        return None
    producer = state_doc.get('producer')
    if (not _valid_producer_identity(producer)
            or not producer_is_alive(producer, proc_root=eff_proc_root, boot_id_path=eff_boot_id_path)):
        return None
    db_id = state_doc.get('db_identity')
    state_db_gen = state_doc.get('db_generation')
    expected_sha = state_doc.get('roster_sha256')
    expected_rstat = state_doc.get('roster_stat')
    proofs = state_doc.get('dispatch_proofs')
    if (not (isinstance(db_id, list) and len(db_id) == 2 and all(type(x) is int for x in db_id))
            or not _valid_db_generation(state_db_gen)
            or state_db_gen['db'][:2] != db_id
            or not _valid_hex64(expected_sha)
            or not _valid_stat_tuple(expected_rstat)
            or not _valid_dispatch_proofs(proofs, cap=cap)):
        return None

    before_db_gen = db_generation(odb)
    if before_db_gen is None or before_db_gen != state_db_gen:
        return None
    roster_stat_before = _stat_reg_tuple(rpath, follow_symlinks=False)
    if roster_stat_before is None or roster_stat_before != expected_rstat:
        return None

    raw, read_err = _read_bounded_bytes(rpath, max(1, int(max_bytes)))
    if read_err is not None or raw is None:
        return None
    if hashlib.sha256(raw).hexdigest() != expected_sha:
        return None
    try:
        doc = _loads_unique_json(raw)
    except ValueError:
        return None
    if (not isinstance(doc, dict)
            or type(doc.get('v')) is not int or doc['v'] != 1
            or not isinstance(doc.get('agents'), list)):
        return None
    roster_ts = _parse_iso_timestamp(doc.get('at'))
    if roster_ts is None or roster_ts > now_ts or roster_ts > state_ts:
        return None
    agents = doc['agents']
    if len(agents) > cap + 8 or not all(_valid_roster_row(row) for row in agents):
        return None

    indexed_proofs: dict[int, str] = {}
    for k, digest in proofs.items():
        idx = int(k)
        if idx < 0 or idx >= len(agents):
            return None
        row = agents[idx]
        if row.get('kind') == 'service' or not (isinstance(row.get('dispatch_id'), str) and row['dispatch_id'].strip()):
            return None
        indexed_proofs[idx] = digest

    # Post-read coherence: detect any in-place/atomic change to roster, companion, DB, WAL, or producer death during read.
    if _stat_reg_tuple(rpath, follow_symlinks=False) != expected_rstat:
        return None
    if db_generation(odb) != before_db_gen:
        return None
    state_raw_after, state_err_after = _read_bounded_bytes(spath, ROSTER_STATE_MAX_BYTES)
    state_stat_after = _stat_reg_tuple(spath, follow_symlinks=False)
    if (state_err_after is not None or state_raw_after != state_raw
            or state_stat_after != state_stat_before
            or db_generation(odb) != before_db_gen
            or not producer_is_alive(producer, proc_root=eff_proc_root, boot_id_path=eff_boot_id_path)):
        return None
    return {
        'agents': agents,
        'at': doc['at'],
        'state_at': state_doc['at'],
        'truncated': roster_dispatch_count(agents) >= cap,
        'dispatch_proofs': indexed_proofs,
    }


class ProjectionInputWatcher:
    """Routes kernel inotify events for projection inputs into wake/role/rearm actions.

    Reuses the existing resident `InotifyWatcher` in `ce-om-comms.service` so no extra daemon is needed.
    Handles nested Pod `objectives/<repo>/*.jsonl` appends and atomic replaces, admin store files/subdirs,
    Pod config, dev release stamp/receipt, and monitor quota caches. The slow-input producer
    handles its own wake, and the projection timer samples any other slow-cache writes.
    """

    def __init__(self, *, admin_dir: pathlib.Path | None = None,
                 pod_dir: pathlib.Path | None = None,
                 pod_config: pathlib.Path | None = None,
                 monitor_dir: pathlib.Path | None = None,
                 release_file: pathlib.Path | None = None,
                 release_receipt: pathlib.Path | None = None,
                 max_pod_repos: int = POD_WATCH_MAX_REPOS):
        self.admin_dir = pathlib.Path(admin_dir) if admin_dir is not None else None
        self.pod_dir = pathlib.Path(pod_dir) if pod_dir is not None else None
        self.pod_objectives_dir = (self.pod_dir / 'objectives') if self.pod_dir is not None else None
        self.pod_config = pathlib.Path(pod_config) if pod_config is not None else None
        self.monitor_dir = pathlib.Path(monitor_dir) if monitor_dir is not None else None
        self.release_file = pathlib.Path(release_file) if release_file is not None else None
        self.release_receipt = pathlib.Path(release_receipt) if release_receipt is not None else None
        self.max_pod_repos = max(1, int(max_pod_repos))

        self._admin_subdirs: dict[pathlib.Path, str] = (
            {self.admin_dir / name: name for name in ADMIN_WATCH_DIRS}
            if self.admin_dir is not None else {}
        )
        self._pod_repo_dirs: set[pathlib.Path] = set()
        self._pod_objectives_truncated: bool = False
        self._ancestor_waits: dict[pathlib.Path, set[str]] = {}
        self._release_grandparent: pathlib.Path | None = None
        if self.release_file is not None:
            rel_parent = self.release_file.parent
            if rel_parent.parent != rel_parent:
                self._release_grandparent = rel_parent.parent

    def _arm_dir_or_ancestor(self, watcher, target: pathlib.Path, *, max_up: int = 3) -> bool:
        """Watch `target` if it is a directory; otherwise watch nearest existing ancestor for its creation."""
        if target.is_dir():
            return watcher.add_watch(target, mask=DIR_WATCH_MASK) >= 0
        cur = target
        for _ in range(max_up):
            parent = cur.parent
            if parent == cur:
                break
            if parent.is_dir():
                watcher.add_watch(parent, mask=DIR_WATCH_MASK)
                self._ancestor_waits.setdefault(parent, set()).add(cur.name)
                return False
            cur = parent
        return False

    def sync_watches(self, watcher) -> None:
        """Arm or re-arm watches for all configured projection input directories and Pod repo subdirs."""
        if not getattr(watcher, 'available', False):
            return
        self._ancestor_waits.clear()

        if self.admin_dir is not None:
            if self._arm_dir_or_ancestor(watcher, self.admin_dir):
                for sub_path in self._admin_subdirs:
                    if sub_path.is_dir():
                        watcher.add_watch(sub_path, mask=DIR_WATCH_MASK)

        if self.pod_dir is not None:
            if self._arm_dir_or_ancestor(watcher, self.pod_dir):
                self._sync_pod_objectives(watcher)
            else:
                self._prune_removed_repos(watcher, set())

        if self.pod_config is not None:
            self._arm_dir_or_ancestor(watcher, self.pod_config.parent)

        if self.monitor_dir is not None:
            self._arm_dir_or_ancestor(watcher, self.monitor_dir)

        if self.release_file is not None:
            self._arm_dir_or_ancestor(watcher, self.release_file.parent)
            if self._release_grandparent is not None and self._release_grandparent.is_dir():
                watcher.add_watch(self._release_grandparent, mask=DIR_WATCH_MASK)
                self._ancestor_waits.setdefault(self._release_grandparent, set()).add(self.release_file.parent.name)

        if self.release_receipt is not None:
            self._arm_dir_or_ancestor(watcher, self.release_receipt.parent)

    def _sync_pod_objectives(self, watcher) -> None:
        obj_dir = self.pod_objectives_dir
        if obj_dir is None or not obj_dir.is_dir():
            self._pod_objectives_truncated = False
            self._prune_removed_repos(watcher, set())
            return
        watcher.add_watch(obj_dir, mask=DIR_WATCH_MASK)
        current_repos: set[pathlib.Path] = set()
        repo_entries = []
        enumerated = 0
        truncated = False
        try:
            with os.scandir(obj_dir) as it:
                for entry in it:
                    if enumerated >= self.max_pod_repos:
                        truncated = True
                        break
                    enumerated += 1
                    if entry.name.startswith('.'):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            repo_entries.append(entry)
                    except OSError:
                        continue
        except OSError:
            return
        repo_entries.sort(key=lambda e: e.name)
        self._pod_objectives_truncated = truncated
        for entry in repo_entries:
            repo_path = obj_dir / entry.name
            current_repos.add(repo_path)
            watcher.add_watch(repo_path, mask=DIR_WATCH_MASK)
        self._prune_removed_repos(watcher, current_repos)

    def _prune_removed_repos(self, watcher, current_repos: set[pathlib.Path]) -> None:
        stale = self._pod_repo_dirs - current_repos
        for old in stale:
            if hasattr(watcher, 'rm_watch'):
                watcher.rm_watch(old)
        self._pod_repo_dirs = current_repos

    def handle_events(self, events: list[tuple[pathlib.Path | None, int, str]]) -> dict:
        """Classify drained inotify events into `{wake, roles, rearm, reasons}`."""
        wake = False
        roles = False
        rearm = False
        reasons: set[str] = set()

        for base, mask, name in events:
            if mask & IN_Q_OVERFLOW or base is None:
                wake = True
                roles = True
                rearm = True
                reasons.add('overflow')
                continue

            if mask & _SELF_GONE_MASK:
                rearm = True
                if base == self.admin_dir or base in self._admin_subdirs:
                    wake = True
                    reasons.add('admin')
                    if self.admin_dir is not None and base == self.admin_dir / 'roles':
                        roles = True
                elif (base == self.pod_dir or base == self.pod_objectives_dir
                      or base in self._pod_repo_dirs):
                    wake = True
                    reasons.add('pod-objectives')
                elif self.pod_config is not None and base == self.pod_config.parent:
                    wake = True
                    reasons.add('pod-config')
                elif self.monitor_dir is not None and base == self.monitor_dir:
                    wake = True
                    reasons.add('monitor-cache')
                elif self.release_file is not None and base == self.release_file.parent:
                    wake = True
                    reasons.add('release')
                elif self.release_receipt is not None and base == self.release_receipt.parent:
                    wake = True
                    reasons.add('release-receipt')
                continue

            # Ancestor wait-watches for dirs that did not exist yet (or atomic parent swaps).
            if name and mask & _DIR_CHANGE_MASK:
                changed_dir = base / name
                monitor_rearmed = self.monitor_dir is not None and (
                    changed_dir == self.monitor_dir or changed_dir in self.monitor_dir.parents
                )
                # An earlier sync may already have armed a recreated monitor directory while
                # its parent's event is still queued.
                if monitor_rearmed or name in self._ancestor_waits.get(base, ()):
                    rearm = True
                    wake = True
                    reasons.add('rearm')

            # Admin root direct files and known subdirectories.
            if self.admin_dir is not None and base == self.admin_dir:
                if name in ADMIN_WATCH_FILES and (mask & _FILE_EVENT_MASK):
                    wake = True
                    reasons.add('admin')
                elif name in ADMIN_WATCH_DIRS and (mask & _DIR_CHANGE_MASK):
                    rearm = True
                    wake = True
                    reasons.add(f'admin:{name}')
                    if name == 'roles':
                        roles = True

            # Known admin subdirectories (`roles`, `ops`, `owner-requests`, `requests`, `orca-resume`).
            sub_name = self._admin_subdirs.get(base)
            if sub_name is not None and name and not name.startswith('.') and (mask & _FILE_EVENT_MASK):
                wake = True
                reasons.add(f'admin:{sub_name}')
                if sub_name == 'roles':
                    roles = True

            # Pod state root (`~/.local/state/pod`): direct files and `objectives/` directory.
            if self.pod_dir is not None and base == self.pod_dir and name and not name.startswith('.'):
                if name == 'objectives' and (mask & _DIR_CHANGE_MASK):
                    rearm = True
                    wake = True
                    reasons.add('pod-objectives')
                elif not (mask & IN_ISDIR) and (mask & _FILE_EVENT_MASK):
                    wake = True
                    reasons.add('pod')

            # Pod objectives directory (`~/.local/state/pod/objectives`): `<repo>` subdirs & direct `.jsonl`.
            if self.pod_objectives_dir is not None and base == self.pod_objectives_dir and name and not name.startswith('.'):
                if (mask & _DIR_CHANGE_MASK) or (mask & IN_ISDIR):
                    rearm = True
                    wake = True
                    reasons.add('pod-objectives')
                elif name.endswith('.jsonl') and (mask & _FILE_EVENT_MASK):
                    wake = True
                    reasons.add('pod-objectives')

            # Pod objective repo subdirs (`~/.local/state/pod/objectives/<repo>/*.jsonl`).
            if base in self._pod_repo_dirs and name and not name.startswith('.'):
                if name.endswith('.jsonl') and (mask & _FILE_EVENT_MASK):
                    wake = True
                    reasons.add('pod-objectives')
                elif (mask & IN_ISDIR) and (mask & _DIR_CHANGE_MASK):
                    wake = True
                    reasons.add('pod-objectives')

            # Pod config (`~/.config/pod/config.yaml`).
            if (self.pod_config is not None and base == self.pod_config.parent
                    and name == self.pod_config.name and (mask & _FILE_EVENT_MASK)):
                wake = True
                reasons.add('pod-config')

            # Monitor Usage quota cache and history.
            if (self.monitor_dir is not None and base == self.monitor_dir
                    and name in MONITOR_WATCH_FILES and (mask & _FILE_EVENT_MASK)):
                wake = True
                reasons.add('monitor-cache')

            # Installed dev release stamp (`release.json`).
            if (self.release_file is not None and base == self.release_file.parent
                    and name == self.release_file.name and (mask & _FILE_EVENT_MASK)):
                wake = True
                reasons.add('release')

            # Release update status receipt (`release-update-status.json`).
            if (self.release_receipt is not None and base == self.release_receipt.parent
                    and name == self.release_receipt.name and (mask & _FILE_EVENT_MASK)):
                wake = True
                reasons.add('release-receipt')

        return {'wake': wake, 'roles': roles, 'rearm': rearm, 'reasons': reasons}
