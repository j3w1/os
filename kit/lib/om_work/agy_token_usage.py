"""Bounded, read-only, non-locking Antigravity (`agy`) usage counter reader.

Reads only numeric usage counters, timestamps, serving model enums, response IDs
and workspace file:// URIs from ~/.gemini/antigravity-cli/conversations/*.db
using SQLite URI `mode=ro&immutable=1`. Prompt and message text fields are never
decoded or emitted.
"""
from contextlib import closing, contextmanager
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from urllib.parse import unquote, urlsplit

from om_browser import _open_dir

AGY_FILE = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.db\Z')
_RESPONSE_ID = re.compile(r'[A-Za-z0-9_.:-]{1,128}\Z')
MAX_COUNT = 1_000_000_000
MAX_METADATA_BLOB = 1024 * 1024
MAX_TRAJ_BLOB = 256 * 1024
STEP_BATCH = 64
_ROW_OVERHEAD = 32
_MIN_TIMESTAMP = 946_684_800      # 2000-01-01T00:00:00Z
_MAX_TIMESTAMP = 4_102_444_800    # 2100-01-01T00:00:00Z
# Finalized step statuses confirmed read-only against ~/.gemini/antigravity-cli/conversations/*.db:
# 3 (done), 5 (compacted/cleared finalized history), 6 (canceled after response),
# 7 (error after response). Non-final statuses (e.g. 0, 1, 2, 4, 8) are skipped.
_FINAL_STATUSES = frozenset({3, 5, 6, 7})
# Observed step types confirmed read-only across 1,629 agy conversation DBs:
# 15 (planner/model reply) and 23 (compaction/checkpoint summary) carry f9 usage on 100% of
# finalized rows. Non-token steps 14, 17, 101 and 132 never carry usage.
_USAGE_STEP_TYPES = frozenset({15, 23})
_NON_TOKEN_STEP_TYPES = frozenset({14, 17, 101, 132})

# Serving model enum -> canonical list-price model family, verified read-only
# against ~/.gemini/antigravity-cli/conversations/*.db (#845 Step 1).
KNOWN_MODEL_ENUMS = {
    1532: 'gemini-4-neon',
    1533: 'gemini-4-neon',
    1534: 'gemini-4-neon',
    1535: 'gemini-4-neon',
    1525: 'gemini-4-hydrogen',
    1402: 'claude-opus-5-5',
    1403: 'claude-sonnet-5-5',
    1404: 'claude-sonnet-5-5',
    1405: 'claude-sonnet-5-5',
}


def _read_varint(view, pos):
    value = 0
    shift = 0
    end = len(view)
    while pos < end:
        byte = view[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, pos
        shift += 7
        if shift >= 64:
            raise ValueError('Protobuf varint overflow')
    raise ValueError('Truncated protobuf varint')


def _iter_fields(buf):
    view = memoryview(buf)
    pos = 0
    end = len(view)
    while pos < end:
        tag, pos = _read_varint(view, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num <= 0:
            raise ValueError('Invalid protobuf field number')
        if wire_type == 0:
            value, pos = _read_varint(view, pos)
            yield field_num, 0, value
        elif wire_type == 1:
            if pos + 8 > end:
                raise ValueError('Truncated protobuf fixed64')
            pos += 8
            yield field_num, 1, None
        elif wire_type == 2:
            length, pos = _read_varint(view, pos)
            if length < 0 or pos + length > end:
                raise ValueError('Truncated protobuf length-delimited field')
            yield field_num, 2, view[pos:pos + length]
            pos += length
        elif wire_type == 5:
            if pos + 4 > end:
                raise ValueError('Truncated protobuf fixed32')
            pos += 4
            yield field_num, 5, None
        else:
            raise ValueError(f'Unsupported protobuf wire type {wire_type}')


def _decode_timestamp(view):
    seconds = None
    nanos = 0
    for field_num, wire_type, value in _iter_fields(view):
        if field_num == 1:
            if wire_type != 0:
                raise ValueError('Invalid timestamp seconds wire type')
            seconds = value
        elif field_num == 2:
            if wire_type != 0:
                raise ValueError('Invalid timestamp nanos wire type')
            nanos = value
    if seconds is None or not (_MIN_TIMESTAMP <= seconds <= _MAX_TIMESTAMP) or not (0 <= nanos < 1_000_000_000):
        return None
    return seconds + nanos / 1_000_000_000


def _decode_file_uri(view):
    if len(view) > 1024:
        return None
    try:
        raw = bytes(view).decode('utf-8')
    except UnicodeDecodeError:
        return None
    if not raw.startswith('file://'):
        return None
    parsed = urlsplit(raw)
    if parsed.scheme != 'file' or parsed.netloc not in ('', 'localhost') or not parsed.path:
        return None
    path = unquote(parsed.path)
    return path if len(path) <= 1024 else None


def extract_workspace_path(traj_blob):
    """Extract workspace directory path from trajectory_metadata_blob.data without reading message text."""
    if not traj_blob or len(traj_blob) > MAX_TRAJ_BLOB:
        return None
    fallback = None
    for field_num, wire_type, value in _iter_fields(traj_blob):
        if field_num == 7 and wire_type == 2:
            path = _decode_file_uri(value)
            if path:
                return path
        elif field_num == 1 and wire_type == 2 and fallback is None:
            for sub_num, sub_wire, sub_val in _iter_fields(value):
                if sub_num in (1, 2) and sub_wire == 2:
                    path = _decode_file_uri(sub_val)
                    if path:
                        fallback = path
                        break
    return fallback


def extract_executor_workspace_path(exec_blob):
    """Fallback workspace path extraction from executor_metadata.data fields 10.12 / 17.12."""
    if not exec_blob or len(exec_blob) > MAX_TRAJ_BLOB:
        return None
    for field_num, wire_type, value in _iter_fields(exec_blob):
        if field_num in (10, 17) and wire_type == 2:
            for sub_num, sub_wire, sub_val in _iter_fields(value):
                if sub_num == 12 and sub_wire == 2:
                    path = _decode_file_uri(sub_val)
                    if path:
                        return path
    return None


def _decode_response_id(view):
    if not 1 <= len(view) <= 128:
        return None
    try:
        text = bytes(view).decode('ascii')
    except UnicodeDecodeError:
        return None
    return text if _RESPONSE_ID.fullmatch(text) else None


def _check_count(value):
    if type(value) is not int or not 0 <= value <= MAX_COUNT:
        raise ValueError('Invalid agy token counter')
    return value


def parse_step_metadata(meta_blob):
    """Return (at, response_id, model, counts) from steps.metadata, or None when no usage submessage is present.

    Raises ValueError on malformed protobuf wire data, empty usage submessages,
    or inconsistent counters.
    """
    timestamps = {}
    meta_model_enum = None
    meta_response_id = None
    usage_view = None
    for field_num, wire_type, value in _iter_fields(meta_blob):
        if field_num in (1, 6, 7, 8):
            if wire_type == 2:
                ts = _decode_timestamp(value)
                if ts is not None:
                    timestamps[field_num] = ts
        elif field_num == 9:
            if wire_type != 2:
                raise ValueError('Invalid agy usage submessage wire type')
            usage_view = value
        elif field_num == 11 and wire_type == 0:
            meta_model_enum = value
        elif field_num == 35 and wire_type == 2 and meta_response_id is None:
            meta_response_id = _decode_response_id(value)
    if usage_view is None:
        return None

    model_enum = None
    fresh = 0
    output = 0
    cache_read = 0
    thinking = None
    visible = None
    response_id = None
    for field_num, wire_type, value in _iter_fields(usage_view):
        if field_num == 1:
            if wire_type != 0:
                raise ValueError('Invalid agy model enum wire type')
            model_enum = value
        elif field_num == 2:
            if wire_type != 0:
                raise ValueError('Invalid agy input counter wire type')
            fresh = _check_count(value)
        elif field_num == 3:
            if wire_type != 0:
                raise ValueError('Invalid agy output counter wire type')
            output = _check_count(value)
        elif field_num == 5:
            if wire_type != 0:
                raise ValueError('Invalid agy cache-read counter wire type')
            cache_read = _check_count(value)
        elif field_num == 6:
            if wire_type != 0:
                raise ValueError('Invalid agy provider enum wire type')
        elif field_num in (7, 11, 12) and wire_type == 2 and response_id is None:
            response_id = _decode_response_id(value)
        elif field_num == 9:
            if wire_type != 0:
                raise ValueError('Invalid agy thinking counter wire type')
            thinking = _check_count(value)
        elif field_num == 10:
            if wire_type != 0:
                raise ValueError('Invalid agy visible output counter wire type')
            visible = _check_count(value)

    if model_enum is not None and meta_model_enum is not None and model_enum != meta_model_enum:
        raise ValueError('Mismatched agy model enum')
    if (thinking is not None or visible is not None) and output != (thinking or 0) + (visible or 0):
        raise ValueError('Inconsistent agy output token counters')
    counts = (fresh, output, cache_read, 0, 0)
    if not sum(counts):
        raise ValueError('Empty agy usage submessage')

    resolved_enum = model_enum if model_enum is not None else meta_model_enum
    if resolved_enum in KNOWN_MODEL_ENUMS:
        model = KNOWN_MODEL_ENUMS[resolved_enum]
    elif isinstance(resolved_enum, int) and resolved_enum > 0:
        model = f'agy-model-{resolved_enum}'
    else:
        model = 'unknown'

    at = next((timestamps[field] for field in (8, 7, 6, 1) if field in timestamps), None)
    return at, response_id or meta_response_id, model, counts


def _wal_status(dir_fd, db_name):
    try:
        info = os.lstat(db_name + '-wal', dir_fd=dir_fd)
    except FileNotFoundError:
        return False, 0.0
    except OSError:
        return True, 0.0
    if not stat.S_ISREG(info.st_mode):
        return True, 0.0
    return info.st_size > 0, info.st_mtime


def sidecar_mtime(folder, db_name):
    """Return mtime of a non-empty -wal sidecar for discovery, or None."""
    try:
        dir_fd = _open_dir(folder)
    except OSError:
        return None
    try:
        active, mtime = _wal_status(dir_fd, db_name)
        return mtime if active else None
    finally:
        os.close(dir_fd)


@contextmanager
def _open_db_fd(path, owner):
    folder = _open_dir(path.parent)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner
                    or info.st_nlink != 1 or info.st_mode & 0o022):
                raise OSError('Usage source is not an owner database')
            wal_active, wal_mtime = _wal_status(folder, path.name)
        except Exception:
            os.close(fd)
            raise
    finally:
        os.close(folder)
    try:
        yield fd, info, wal_active, wal_mtime
    finally:
        os.close(fd)


def _new_cursor():
    return {
        'base_idx': 0,
        'next_idx': 0,
        'done': False,
        'rescan': False,
        'wal_lag': False,
        'partial': False,
        'ws_stage': 0,
    }


def _read_workspace(con, scan, ws_stage=0):
    """Read workspace attribution from trajectory_metadata_blob, falling back to executor_metadata.

    Checks stored blob length against scan.byte_limit before fetching any blob payload.
    Returns (cwd, ws_stage, hit_limit).
    """
    cwd = None
    if ws_stage < 1:
        if scan.bytes_read >= scan.byte_limit or time.monotonic() >= scan.provider_deadline:
            return None, ws_stage, True
        try:
            row = con.execute(
                "SELECT id, length(data) FROM trajectory_metadata_blob WHERE id = 'main' LIMIT 1",
            ).fetchone()
            if row is None:
                row = con.execute(
                    'SELECT id, length(data) FROM trajectory_metadata_blob LIMIT 1',
                ).fetchone()
        except sqlite3.OperationalError:
            row = None
        if row is not None:
            row_id, blob_len = row
            if isinstance(blob_len, int) and 0 < blob_len <= MAX_TRAJ_BLOB:
                if scan.bytes_read + blob_len + _ROW_OVERHEAD > scan.byte_limit:
                    return None, ws_stage, True
                try:
                    if row_id is None:
                        blob_row = con.execute(
                            'SELECT data FROM trajectory_metadata_blob WHERE id IS NULL LIMIT 1',
                        ).fetchone()
                    else:
                        blob_row = con.execute(
                            'SELECT data FROM trajectory_metadata_blob WHERE id = ? LIMIT 1',
                            (row_id,),
                        ).fetchone()
                except sqlite3.OperationalError:
                    blob_row = None
                blob = blob_row[0] if blob_row else None
                actual_len = len(blob) if blob else 0
                scan.bytes_read += actual_len + _ROW_OVERHEAD
                if blob and actual_len <= MAX_TRAJ_BLOB:
                    try:
                        cwd = extract_workspace_path(blob)
                    except ValueError:
                        cwd = None
            else:
                if scan.bytes_read + _ROW_OVERHEAD > scan.byte_limit:
                    return None, ws_stage, True
                scan.bytes_read += _ROW_OVERHEAD
        ws_stage = 1
    if cwd is None and ws_stage < 2:
        if scan.bytes_read >= scan.byte_limit or time.monotonic() >= scan.provider_deadline:
            return None, ws_stage, True
        try:
            row = con.execute(
                'SELECT idx, length(data) FROM executor_metadata ORDER BY idx LIMIT 1',
            ).fetchone()
        except sqlite3.OperationalError:
            row = None
        if row is not None:
            exec_idx, blob_len = row
            if isinstance(blob_len, int) and 0 < blob_len <= MAX_TRAJ_BLOB:
                if scan.bytes_read + blob_len + _ROW_OVERHEAD > scan.byte_limit:
                    return None, ws_stage, True
                try:
                    blob_row = con.execute(
                        'SELECT data FROM executor_metadata WHERE idx = ? LIMIT 1',
                        (exec_idx,),
                    ).fetchone()
                except sqlite3.OperationalError:
                    blob_row = None
                blob = blob_row[0] if blob_row else None
                actual_len = len(blob) if blob else 0
                scan.bytes_read += actual_len + _ROW_OVERHEAD
                if blob and actual_len <= MAX_TRAJ_BLOB:
                    try:
                        cwd = extract_executor_workspace_path(blob)
                    except ValueError:
                        cwd = None
            else:
                if scan.bytes_read + _ROW_OVERHEAD > scan.byte_limit:
                    return None, ws_stage, True
                scan.bytes_read += _ROW_OVERHEAD
        ws_stage = 2
    return cwd, ws_stage, False


def _process_step(con, scan, file_id, idx, step_type, status, meta_len, project, worktree, cursor):
    """Gate, read, parse and record one finalized step row.

    Returns (hit_limit, settled). Pending, malformed, oversize, timestamp-less,
    or incomplete reply rows (missing/empty usage on serving or unknown step
    types) are skipped without recording counts or prices and remain unsettled
    so a later updated snapshot picks them up in place.
    """
    if status not in _FINAL_STATUSES:
        if scan.bytes_read + _ROW_OVERHEAD > scan.byte_limit:
            return True, False
        scan.bytes_read += _ROW_OVERHEAD
        return False, False

    if isinstance(meta_len, int) and meta_len > MAX_METADATA_BLOB:
        if scan.bytes_read + _ROW_OVERHEAD > scan.byte_limit:
            return True, False
        scan.bytes_read += _ROW_OVERHEAD
        cursor['partial'] = True
        return False, False

    if not isinstance(meta_len, int) or meta_len <= 0:
        if scan.bytes_read + _ROW_OVERHEAD > scan.byte_limit:
            return True, False
        scan.bytes_read += _ROW_OVERHEAD
        if step_type in _NON_TOKEN_STEP_TYPES:
            return False, True
        cursor['partial'] = True
        return False, False

    if scan.bytes_read + meta_len + _ROW_OVERHEAD > scan.byte_limit:
        return True, False

    blob_row = con.execute('SELECT metadata FROM steps WHERE idx = ?', (idx,)).fetchone()
    metadata = blob_row[0] if blob_row else None
    actual_len = len(metadata) if metadata else 0
    scan.bytes_read += actual_len + _ROW_OVERHEAD

    if actual_len > MAX_METADATA_BLOB:
        cursor['partial'] = True
        return False, False

    if not metadata:
        if step_type in _NON_TOKEN_STEP_TYPES:
            return False, True
        cursor['partial'] = True
        return False, False

    try:
        parsed = parse_step_metadata(metadata)
    except ValueError:
        cursor['partial'] = True
        return False, False

    if parsed is None:
        if step_type in _NON_TOKEN_STEP_TYPES:
            return False, True
        cursor['partial'] = True
        return False, False

    at, response_id, model, counts = parsed
    if at is None:
        cursor['partial'] = True
        return False, False

    if at < scan.retention_floors['agy']:
        return False, True

    key = 'response:' + response_id if response_id else f'{file_id}:{idx}'
    if not scan.record_event('agy', file_id, key, at, project, worktree, model, counts, True):
        return True, False
    return False, True


def scan_file(scan, path, set_place):
    """Incrementally read one agy conversation DB strictly read-only with mode=ro&immutable=1.

    Returns False when the provider budget or deadline is exhausted so callers stop opening
    remaining unread databases on this scan.
    """
    file_id = 'agy:' + hashlib.sha256(os.fsencode(path)).hexdigest()
    with _open_db_fd(path, scan.owner) as (fd, info, wal_active, wal_mtime):
        if info.st_size == 0:
            if wal_active:
                scan.partial.add('agy')
            return True
        identity = f'{info.st_dev}:{info.st_ino}'
        current = scan.db.execute(
            'SELECT inode, stamp, size, offset, cursor FROM files WHERE id = ?',
            (file_id,),
        ).fetchone()
        cursor = _new_cursor()
        reset = False
        new_snapshot = True
        if current is not None:
            inode, stamp, size, _old_offset, raw_cursor = current
            if identity == inode and info.st_size >= size:
                raw_state = json.loads(raw_cursor)
                base_idx = raw_state.get('base_idx', 0)
                cursor = {
                    'base_idx': base_idx,
                    'next_idx': raw_state.get('next_idx', base_idx),
                    'done': bool(raw_state.get('done')),
                    'rescan': bool(raw_state.get('rescan')),
                    'wal_lag': bool(raw_state.get('wal_lag')),
                    'partial': bool(raw_state.get('partial')),
                }
                legacy_outside = raw_state.get('place') == ['other', ''] and 'cwd' not in raw_state
                if 'place' in raw_state and not legacy_outside:
                    cursor['place'] = raw_state['place']
                    cursor['cwd'] = raw_state.get('cwd')
                else:
                    cursor['ws_stage'] = raw_state.get('ws_stage', 0)
                cursor['session'] = path.stem
                unchanged = (info.st_size, info.st_mtime_ns) == (size, stamp)
                if unchanged and cursor['done'] and not cursor['rescan'] and not legacy_outside:
                    if wal_active:
                        if not cursor['wal_lag']:
                            cursor['wal_lag'] = True
                            scan.db.execute(
                                'INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?, ?, ?)',
                                (file_id, identity, info.st_mtime_ns, info.st_size,
                                 cursor['next_idx'], json.dumps(cursor), max(info.st_mtime, wal_mtime)),
                            )
                        scan.partial.add('agy')
                        return True
                    if not cursor['wal_lag']:
                        if cursor['partial']:
                            scan.partial.add('agy')
                        if 'session' not in raw_state:
                            scan.db.execute('UPDATE files SET cursor = ? WHERE id = ?',
                                            (json.dumps(cursor), file_id))
                        return True
                new_snapshot = (not unchanged) or (cursor['wal_lag'] and not wal_active)
            else:
                reset = True

        if scan.bytes_read >= scan.byte_limit or time.monotonic() >= scan.provider_deadline:
            scan.partial.add('agy')
            return False

        saved_event_count = scan.event_count
        scan.db.execute('SAVEPOINT agy_file')
        try:
            if reset:
                scan.event_count -= scan.db.execute('DELETE FROM events WHERE file = ?', (file_id,)).rowcount
                cursor = _new_cursor()
                new_snapshot = True

            uri = f'file:/proc/self/fd/{fd}?mode=ro&immutable=1'
            with closing(sqlite3.connect(uri, uri=True)) as con:
                max_row = con.execute('SELECT max(idx) FROM steps').fetchone()
                max_idx = max_row[0] if max_row else None
                floor_idx = max(cursor['base_idx'], cursor['next_idx'])
                if floor_idx > 0 and (max_idx is None or max_idx + 1 < floor_idx):
                    scan.event_count -= scan.db.execute('DELETE FROM events WHERE file = ?', (file_id,)).rowcount
                    cursor = _new_cursor()
                    new_snapshot = True

                if new_snapshot:
                    if 'place' not in cursor:
                        cursor['ws_stage'] = 0
                    if cursor['done'] or cursor['next_idx'] <= cursor['base_idx']:
                        cursor['next_idx'] = cursor['base_idx']
                        cursor['done'] = False
                        cursor['rescan'] = False
                        cursor['partial'] = False
                    else:
                        # An unfinished budget-limited sweep resumes forward from next_idx so
                        # repeated earlier writes cannot starve later rows; when EOF is reached
                        # the sweep wraps back to base_idx to recheck unresolved earlier rows.
                        cursor['rescan'] = True

                hit_limit = False
                if 'place' not in cursor:
                    ws_stage = cursor.get('ws_stage', 0)
                    if ws_stage < 2:
                        cwd, ws_stage, hit_limit = _read_workspace(con, scan, ws_stage)
                        cursor['ws_stage'] = ws_stage
                        if cwd is not None:
                            set_place(cursor, cwd, scan.home)
                            cursor.pop('ws_stage', None)
                            ws_place = cursor['place']
                            if ws_place != ('other', ''):
                                scan.db.execute(
                                    "UPDATE events SET project = ?, worktree = ? "
                                    "WHERE provider = 'agy' AND file = ? AND project = 'other' AND worktree = ''",
                                    (ws_place[0], ws_place[1], file_id),
                                )
                    place = cursor.get('place', ['other', ''])
                else:
                    place = cursor['place']
                project, worktree = place

                base_idx = cursor['base_idx']
                next_idx = cursor['next_idx']
                rescan = cursor['rescan']
                done = False
                rows_seen = 0

                while not hit_limit:
                    if scan.bytes_read >= scan.byte_limit or time.monotonic() >= scan.provider_deadline:
                        hit_limit = True
                        break
                    batch_count = 0
                    with closing(con.execute(
                        'SELECT idx, step_type, status, length(metadata) FROM steps WHERE idx >= ? ORDER BY idx LIMIT ?',
                        (next_idx, STEP_BATCH),
                    )) as cur:
                        for idx, step_type, status, meta_len in cur:
                            batch_count += 1
                            if scan.bytes_read >= scan.byte_limit or time.monotonic() >= scan.provider_deadline:
                                hit_limit = True
                                break
                            hit_limit, row_settled = _process_step(
                                con, scan, file_id, idx, step_type, status, meta_len, project, worktree, cursor,
                            )
                            if hit_limit:
                                break
                            rows_seen += 1
                            if row_settled and base_idx == next_idx and idx == next_idx:
                                base_idx = idx + 1
                            next_idx = idx + 1
                    if hit_limit:
                        break
                    if batch_count < STEP_BATCH:
                        if rescan and base_idx < next_idx:
                            next_idx = base_idx
                            rescan = False
                            cursor['partial'] = False
                            continue
                        done = True
                        rescan = False
                        break
                if rows_seen == 0 and done:
                    scan.bytes_read += min(64, info.st_size, max(0, scan.byte_limit - scan.bytes_read))

            after = os.fstat(fd)
            if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
                scan.db.execute('ROLLBACK TO SAVEPOINT agy_file')
                scan.db.execute('RELEASE SAVEPOINT agy_file')
                scan.event_count = saved_event_count
                scan.partial.add('agy')
                return True

            cursor['session'] = path.stem
            cursor['base_idx'] = base_idx
            cursor['next_idx'] = next_idx
            cursor['done'] = done
            cursor['rescan'] = rescan
            cursor['wal_lag'] = wal_active
            scan.db.execute(
                'INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?, ?, ?)',
                (file_id, identity, info.st_mtime_ns, info.st_size, cursor['next_idx'],
                 json.dumps(cursor), max(info.st_mtime, wal_mtime)),
            )
            scan.db.execute('RELEASE SAVEPOINT agy_file')
            if not done or wal_active or cursor['partial']:
                scan.partial.add('agy')
            return not hit_limit
        except sqlite3.Error:
            scan.db.execute('ROLLBACK TO SAVEPOINT agy_file')
            scan.db.execute('RELEASE SAVEPOINT agy_file')
            scan.event_count = saved_event_count
            scan.partial.add('agy')
            return True
