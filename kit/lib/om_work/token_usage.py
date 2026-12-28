"""Bounded incremental usage projection from the local session log stores."""
from collections import Counter, defaultdict
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta
import hashlib
from itertools import islice
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from om_browser import _open_dir
from om_shared_fmt import _ROLLOUT_NAME, display_tz
from om_work import agy_token_usage, token_prices

CHINA = display_tz()
PROVIDERS = ('claude', 'codex', 'agy')
SEAT_GROUPS = {
    'analyst': 'analysts', 'director': 'director', 'lead': 'leads',
}
WEEK_DAYS = 7
DAILY_DAYS = 14
RECENT_SECONDS = 15 * 60
TOP_WORKTREES = 10
CACHE_SCHEMA_VERSION = 2
_MAX_HISTORY_ROWS = len(PROVIDERS) * (DAILY_DAYS + 2)
MAX_BYTES = 8 * 1024 * 1024
MAX_LINE = 1024 * 1024
MAX_ENTRIES = 8192
MAX_DISCOVERY = 65_536
READ_CHUNK = 256 * 1024
MAX_EVENTS = 100_000
MAX_COUNT = 1_000_000_000
_MIN_EPOCH = 946_684_800
_MAX_EPOCH = 4_102_444_800
_CLAUDE_FILE = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.jsonl\Z')
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\Z')
_SYNTHETIC_ISSUE_TITLE = re.compile(r'^(?:issue[- ]#?|#)[1-9][0-9]{0,8}\Z', re.I)
_EVENT_COLUMNS = (
    'provider', 'event', 'file', 'at', 'project', 'worktree', 'model',
    'tokens', 'nano_usd', 'fresh_tokens', 'output_tokens',
    'cache_read_tokens', 'cache_write_tokens',
)


class _DiscoveryLimit(Exception):
    pass


def _name(value):
    return value if isinstance(value, str) and _NAME.fullmatch(value) else None


def _dict(value):
    return value if isinstance(value, dict) else {}


def _place(cwd, home):
    if not isinstance(cwd, str) or len(cwd) > 1024:
        return 'other', ''
    try:
        parts = Path(cwd).relative_to(home).parts
    except ValueError:
        return 'other', ''
    if len(parts) == 2 and parts[0] == 'dev' and _name(parts[1]):
        return parts[1], ''
    if len(parts) == 3 and parts[0] == 'worktrees' and all(map(_name, parts[1:])):
        return parts[1], '/'.join(parts[1:])
    return 'other', ''


def _folder(value, home):
    if not isinstance(value, str) or not value or len(value) > 1024 or '\x00' in value:
        return None
    path = home / value[2:] if value.startswith('~/') else Path(value)
    return path if path.is_absolute() and '..' not in path.parts else None


def _seat_records(roles, home):
    folders = defaultdict(set)
    coordinators = defaultdict(set)
    for role in roles:
        role = _dict(role)
        role_name = _name(role.get('role')) or ''
        group = SEAT_GROUPS.get(role_name.replace('_', '-'))
        if not group or role.get('state') in ('retired', 'unstarted'):
            continue
        terminal = role.get('terminal')
        path = _folder(role.get('worktree') or _dict(terminal).get('worktreePath'), home)
        if path is not None:
            folders[path].add(group)
        if isinstance(terminal, dict):
            terminal = terminal.get('handle')
        if _name(role.get('run')) and _name(terminal):
            coordinators[(role['run'], terminal)].add(group)
    folders.setdefault(home / '.local/share/ce-dev-analysts', {'analysts'})
    return folders, coordinators


def _dispatcher_groups(conn, coordinators):
    """Join a provider log UUID to Orca's saved worker session and the registered Run holder."""
    if conn is None or not coordinators:
        return {}
    groups = defaultdict(set)
    try:
        rows = conn.execute("""
            SELECT
                json_extract(CASE WHEN json_valid(w.resume_session) THEN w.resume_session END, '$.agent'),
                json_extract(CASE WHEN json_valid(w.resume_session) THEN w.resume_session END,
                             '$.providerSession.id'),
                r.id, r.coordinator_handle
            FROM worker_terminal_resources w
            JOIN dispatch_contexts d ON d.id = w.origin_dispatch_id AND d.id = w.owner_dispatch_id
                AND d.assignee_handle = w.terminal_handle AND d.assignee_pane_key = w.pane_key
                AND d.process_incarnation = w.process_incarnation
            JOIN runs r ON r.id = d.run_id AND r.coordinator_handle = d.creator_handle
                AND r.coordinator_pane_key = d.creator_pane_key
            WHERE r.legacy = 0 AND r.home_database = 'this_database' AND d.creator_dispatch_id IS NULL
                AND w.terminal_handle != '' AND w.pane_key != '' AND w.process_incarnation != ''
                AND r.coordinator_pane_key != '' AND w.terminal_handle != r.coordinator_handle
                AND w.resume_session IS NOT NULL
        """)
        for agent, session, run, handle in rows:
            provider = 'agy' if agent == 'antigravity' else agent
            if provider in PROVIDERS and _name(session):
                groups[provider, session].update(coordinators.get((run, handle), {None}))
    except sqlite3.Error:
        return {}
    return {key: next(iter(value)) for key, value in groups.items() if len(value) == 1}


def _attribution(provider, session, cwd, project, worktree, home, folders, dispatchers, task_worktrees):
    group = dispatchers.get((provider, session))
    if group:
        return 'seat', group
    # The existing project/worktree fields also cover cached events from before cwd was saved.
    path = (home / 'worktrees' / worktree if worktree else
            home / 'dev' / project if project != 'other' else _folder(cwd, home))
    if path is not None:
        for parent in (path, *path.parents):
            if parent in folders:
                matches = folders[parent]
                if len(matches) == 1:
                    return 'seat', next(iter(matches))
                break
    if worktree == 'os/director':
        return 'seat', 'director'
    if worktree.endswith('/lead') and worktree not in task_worktrees:
        return 'seat', 'leads'
    if project != 'other' or worktree or path == home / 'dev/other':
        return 'project', project
    return 'unattributed', ''


def _set_place(cursor, cwd, home):
    path = _folder(cwd, home)
    cursor['cwd'] = str(path) if path is not None else None
    cursor['place'] = _place(cwd, home)


def _timestamp(value):
    if isinstance(value, str) and len(value) <= 64:
        try:
            at = datetime.fromisoformat(value)
            if at.tzinfo is not None:
                return at.timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _counts(usage, fields):
    counts = tuple(usage.get(field, 0) for field in fields)
    if any(type(n) is not int or not 0 <= n <= MAX_COUNT for n in counts):
        raise ValueError('Invalid token counters')
    return counts


def _claude_counts(usage):
    fresh, output, cache_read, cache_write = _counts(
        usage,
        ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'),
    )
    raw_parts = usage.get('cache_creation')
    if raw_parts is None:
        parts = {}
    elif isinstance(raw_parts, dict):
        parts = raw_parts
    else:
        raise ValueError('Invalid Claude cache creation counters')
    short, long = _counts(parts, ('ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens'))
    if short + long > cache_write:
        raise ValueError('Inconsistent Claude cache write counters')
    return fresh, output, cache_read, cache_write - long, long


def _claude(row, cursor, home, record_id):
    message = _dict(row.get('message'))
    usage = _dict(message.get('usage'))
    if row.get('type') != 'assistant' or not usage:
        return ()
    top_counts = _claude_counts(usage)
    iterations = usage.get('iterations')
    if iterations is not None and not isinstance(iterations, list):
        raise ValueError('Invalid Claude usage iterations')
    advisors = []
    if iterations:
        advisor_index = 0
        for item in iterations:
            if not isinstance(item, dict):
                raise ValueError('Invalid Claude usage iteration')
            item_type = item.get('type')
            if not isinstance(item_type, str) or not item_type:
                raise ValueError('Invalid Claude usage iteration type')
            if item_type != 'advisor_message':
                continue
            adv_counts = _claude_counts(item)
            if sum(adv_counts):
                advisors.append((advisor_index, _name(item.get('model')) or 'unknown', adv_counts))
            advisor_index += 1
    if not sum(top_counts) and not advisors:
        return ()
    if 'cwd' in row:
        _set_place(cursor, row['cwd'], home)
    project, worktree = cursor.get('place', ('other', ''))
    message_id = _name(message.get('id'))
    # Claude streams multiple snapshots of one API message, including separate
    # tool-use blocks. Forks can carry the same API message into a second file.
    key = 'message:' + message_id if message_id else record_id
    events = []
    if sum(top_counts):
        model = _name(message.get('model')) or 'unknown'
        events.append((key, project, worktree, model, top_counts, True))
    for advisor_index, adv_model, adv_counts in advisors:
        events.append((f'{key}:advisor:{advisor_index}', project, worktree, adv_model, adv_counts, True))
    return events


def _codex_counter(value, *, cumulative=False):
    usage = _dict(value)
    if not {'input_tokens', 'output_tokens', 'total_tokens'} <= usage.keys():
        raise ValueError('Missing Codex token counters')
    used, output, cached, written, total = _counts(usage, (
        'input_tokens', 'output_tokens', 'cached_input_tokens', 'cache_write_input_tokens', 'total_tokens',
    ))
    # A context-full notification can put a synthetic baseline in the
    # cumulative total while its category counters continue tracking usage.
    if cached + written > used or (not cumulative and total != used + output):
        raise ValueError('Inconsistent Codex token counters')
    return used - cached - written, output, cached, written, 0


def _codex(row, cursor, home, record_id):
    payload = _dict(row.get('payload'))
    kind = row.get('type')
    thread = cursor['thread']
    if kind == 'session_meta' and (payload.get('id') is None or payload.get('id') == thread):
        if 'place' not in cursor:
            _set_place(cursor, payload.get('cwd'), home)
            cursor['model'] = _name(payload.get('model'))
            cursor['inherited'] = bool(payload.get('forked_from_id') and not payload.get('history_base'))
        return None
    if kind == 'turn_context':
        cursor['model'] = _name(payload.get('model'))
        return None
    if kind == 'event_msg' and payload.get('type') == 'thread_settings_applied':
        if payload.get('thread_id') == thread:
            cursor['inherited'] = False
        return None
    project, worktree = cursor.get('place', ('other', ''))
    if kind == 'token_usage_record':
        if payload.get('thread_id') != thread:
            return None  # Copied history retains the original sampling thread.
        response_id = _name(payload.get('response_id'))
        if not response_id:
            raise ValueError('Missing Codex response identity')
        counts = _codex_counter(payload.get('usage'))
        # The pinned writer persists the response before emitting its context
        # counter. Modern files may also contain an older legacy prefix.
        cursor['response_usage'] = counts
        cursor['inherited'] = False
        model = _name(payload.get('model')) or cursor.get('model') or 'unknown'
        return f'response:{thread}:{response_id}', project, worktree, model, counts, True
    info = _dict(payload.get('info'))
    if kind != 'event_msg' or payload.get('type') != 'token_count' or not info:
        return None
    total = _codex_counter(info.get('total_token_usage'), cumulative=True)
    previous = cursor.get('total')
    cursor['total'] = total
    if previous is not None and tuple(previous) == total:
        return None
    last = _codex_counter(info.get('last_token_usage'), cumulative=True)
    response_usage = cursor.pop('response_usage', None)
    if cursor.get('inherited') or response_usage is not None or not sum(last):
        return None
    priceable = True
    if previous is not None:
        delta = tuple(n - old for n, old in zip(total, previous, strict=True))
        if all(n >= 0 for n in delta) and delta != last:
            # The aggregate is measured, but its request tiers aren't known.
            last = delta
            priceable = False
    return record_id, project, worktree, cursor.get('model') or 'unknown', last, priceable


@contextmanager
def _open_log(path, owner):
    folder = _open_dir(path.parent)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
    finally:
        os.close(folder)
    with os.fdopen(fd, 'rb', buffering=0) as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1 or info.st_mode & 0o022):
            raise OSError('Usage source is not an owner transcript')
        yield stream, info


def _entries(path):
    folder = _open_dir(path)
    try:
        with os.scandir(folder) as entries:
            yield from entries
    finally:
        os.close(folder)


class _Scan:
    def __init__(self, db, home, owner, retention_floors, now, budget):
        self.db, self.home, self.owner = db, home, owner
        self.retention_floors, self.now = retention_floors, now
        self.budget = budget
        self.byte_limit = budget
        self.bytes_read = 0
        self.deadline = time.monotonic() + 2
        self.provider_deadline = self.deadline
        self.event_limit = MAX_EVENTS
        self.event_count = db.execute('SELECT count(*) FROM events').fetchone()[0]
        self.partial = set()

    def start_provider(self, remaining_providers):
        # A busy provider must leave a share of the work budget for the others.
        remaining_budget = max(0, self.budget - self.bytes_read)
        share = remaining_budget // remaining_providers
        if remaining_budget and not share:
            share = 1
        self.byte_limit = self.bytes_read + share
        now = time.monotonic()
        self.provider_deadline = now + max(0.0, self.deadline - now) / remaining_providers

    def discover(self, path):
        for entry in _entries(path):
            self.entries += 1
            if self.entries > MAX_DISCOVERY:
                raise _DiscoveryLimit
            yield entry

    def directories(self, provider, root):
        if provider == 'claude':
            for entry in self.discover(root):
                if entry.is_dir(follow_symlinks=False):
                    yield root / entry.name
        elif provider == 'agy':
            yield root
        else:
            # A rollout can resume long after its creation date. Scan the
            # date directories for recent file writes and use event timestamps
            # to enforce the local calendar window.
            yield from self.codex_directories(root, (4, 2, 2))

    def codex_directories(self, root, widths):
        if not widths:
            yield root
            return
        try:
            names = []
            for entry in self.discover(root):
                if (len(entry.name) == widths[0] and entry.name.isascii() and entry.name.isdigit()
                        and entry.is_dir(follow_symlinks=False)):
                    names.append(entry.name)
            for name in sorted(names, reverse=True):
                yield from self.codex_directories(root / name, widths[1:])
        except FileNotFoundError:
            return

    def paths(self, provider, root):
        if provider == 'claude':
            match = _CLAUDE_FILE.fullmatch
        elif provider == 'agy':
            match = agy_token_usage.AGY_FILE.fullmatch
        else:
            match = _ROLLOUT_NAME.fullmatch
        try:
            for folder in self.directories(provider, root):
                try:
                    for entry in self.discover(folder):
                        if match(entry.name) and entry.is_file(follow_symlinks=False):
                            yield folder, entry
                except FileNotFoundError:
                    continue
        except FileNotFoundError:
            return

    def files(self, provider, root):
        self.entries = 0
        row = self.db.execute('SELECT position FROM discovery WHERE provider = ?', (provider,)).fetchone()
        start = row[0] if row else 0
        candidates = []
        next_start = 0
        with closing(self.paths(provider, root)) as entries:
            try:
                for index, (folder, entry) in enumerate(islice(entries, start, start + MAX_ENTRIES + 1)):
                    if index == MAX_ENTRIES:
                        next_start = start + MAX_ENTRIES
                        break
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    mtime = info.st_mtime
                    if provider == 'agy' and mtime < self.retention_floors[provider]:
                        wal_mtime = agy_token_usage.sidecar_mtime(folder, entry.name)
                        if wal_mtime is not None:
                            mtime = max(mtime, wal_mtime)
                    if mtime >= self.retention_floors[provider]:
                        candidates.append((info.st_size, folder / entry.name))
            except _DiscoveryLimit:
                self.partial.add(provider)
        if start or next_start:
            self.partial.add(provider)
        self.db.execute('INSERT OR REPLACE INTO discovery VALUES (?, ?)', (provider, next_start))
        return sorted(candidates)

    def record_event(self, provider, file_id, key, at, project, worktree, model, counts, priceable):
        exists = self.db.execute('SELECT 1 FROM events WHERE provider = ? AND event = ?', (provider, key)).fetchone()
        if not exists and self.event_count >= self.event_limit:
            return False
        fresh, output, cache_read, cache_write_short, cache_write_long = counts
        cache_write = cache_write_short + cache_write_long
        total = fresh + output + cache_read + cache_write
        nano_usd = token_prices.estimate_nano_usd(provider, model, counts) if priceable else None
        self.db.execute('''
            INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider, event) DO UPDATE SET
                at = CASE WHEN excluded.provider = 'claude' THEN excluded.at ELSE events.at END,
                project = CASE WHEN excluded.provider = 'claude' THEN excluded.project ELSE events.project END,
                worktree = CASE WHEN excluded.provider = 'claude' THEN excluded.worktree ELSE events.worktree END,
                model = CASE WHEN excluded.provider = 'claude' THEN excluded.model ELSE events.model END,
                tokens = CASE WHEN excluded.provider = 'claude' THEN excluded.tokens ELSE events.tokens END,
                nano_usd = excluded.nano_usd,
                fresh_tokens = CASE WHEN excluded.provider = 'claude' THEN excluded.fresh_tokens ELSE events.fresh_tokens END,
                output_tokens = CASE WHEN excluded.provider = 'claude' THEN excluded.output_tokens ELSE events.output_tokens END,
                cache_read_tokens = CASE WHEN excluded.provider = 'claude' THEN excluded.cache_read_tokens ELSE events.cache_read_tokens END,
                cache_write_tokens = CASE WHEN excluded.provider = 'claude' THEN excluded.cache_write_tokens ELSE events.cache_write_tokens END
            WHERE (excluded.provider = 'claude' AND (excluded.at > events.at
                OR (excluded.at = events.at AND excluded.tokens > events.tokens)))
               OR (excluded.provider != 'claude' AND events.nano_usd IS NULL AND excluded.nano_usd IS NOT NULL
                   AND (excluded.provider != 'agy' OR (
                       events.model = excluded.model AND events.tokens = excluded.tokens
                       AND events.fresh_tokens = excluded.fresh_tokens
                       AND events.output_tokens = excluded.output_tokens
                       AND events.cache_read_tokens = excluded.cache_read_tokens
                       AND events.cache_write_tokens = excluded.cache_write_tokens)))
            ''', (
            provider, key, file_id, at, project, worktree, model,
            total, nano_usd, fresh, output, cache_read, cache_write,
        ))
        self.event_count += not exists
        return True

    def event(self, provider, file_id, offset, raw, cursor):
        markers = (b'"usage"', b'"cwd"') if provider == 'claude' else (
            b'"token_count"', b'"session_meta"', b'"turn_context"', b'"token_usage_record"',
            b'"thread_settings_applied"',
        )
        if not any(marker in raw for marker in markers):
            return True
        try:
            row = _dict(json.loads(raw))
            at = _timestamp(row.get('timestamp'))
            if provider == 'claude' and at is not None and at > self.now:
                if at <= self.now + 120:
                    return False  # A writer raced the projection clock, retry this row.
                cursor['partial'] = True
                return True
            record_id = f'{file_id}:{offset}'
            state = dict(cursor)
            if provider == 'claude':
                events = _claude(row, state, self.home, record_id)
            else:
                fact = _codex(row, state, self.home, record_id)
                events = () if fact is None else (fact,)
        except (ValueError, RecursionError):
            cursor['partial'] = True
            return True
        if not events or at is None or at < self.retention_floors[provider]:
            cursor.update(state)
            return True
        for key, project, worktree, model, counts, priceable in events:
            if not sum(counts):
                continue
            if not self.record_event(provider, file_id, key, at, project, worktree, model, counts, priceable):
                return False
        cursor.update(state)
        return True

    def file(self, provider, path):
        file_id = provider + ':' + hashlib.sha256(os.fsencode(path)).hexdigest()
        with _open_log(path, self.owner) as (stream, info):
            identity = f'{info.st_dev}:{info.st_ino}'
            current = self.db.execute('SELECT inode, stamp, size, offset, cursor FROM files WHERE id = ?',
                                      (file_id,)).fetchone()
            session = _ROLLOUT_NAME.fullmatch(path.name)[1] if provider == 'codex' else path.stem
            initial = {'thread': session} if provider == 'codex' else {}
            offset, cursor = 0, initial
            if current is not None:
                inode, stamp, size, old_offset, raw_cursor = current
                if identity == inode and (info.st_size > size or (info.st_size, info.st_mtime_ns) == (size, stamp)):
                    # The session writers append. Detect replacement and shrink
                    # from metadata, without rereading already indexed bytes.
                    offset, cursor = old_offset, json.loads(raw_cursor)
                    if 'session' not in cursor and (
                        cursor.get('place') == ['other', ''] or (
                            'place' not in cursor and self.db.execute(
                                "SELECT 1 FROM events WHERE file = ? AND project = 'other' AND worktree = '' LIMIT 1",
                                (file_id,),
                            ).fetchone()
                        )
                    ):
                        # A legacy outside-project cursor lacks the folder. Replay under the
                        # usual budget with the same event identities and retain existing totals.
                        offset, cursor = 0, initial
                    elif provider == 'claude' and 'session' in cursor and not cursor.get('advisor'):
                        # A pre-advisor cursor skipped usage.iterations[type="advisor_message"].
                        # Replay under the usual budget with the same event identities and retain existing totals.
                        offset, cursor = 0, initial
                else:
                    self.event_count -= self.db.execute('DELETE FROM events WHERE file = ?', (file_id,)).rowcount
            if offset == info.st_size:
                changed = False
                if cursor.get('session') != session:
                    cursor['session'] = session
                    changed = True
                if provider == 'claude' and not cursor.get('advisor'):
                    cursor['advisor'] = True
                    changed = True
                if changed:
                    self.db.execute('UPDATE files SET cursor = ? WHERE id = ?', (json.dumps(cursor), file_id))
                if cursor.get('partial') or cursor.get('inherited'):
                    self.partial.add(provider)
                return True
            if self.bytes_read >= self.byte_limit or time.monotonic() >= self.provider_deadline:
                self.partial.add(provider)
                return False
            offset = self.read_log(stream, info.st_size, provider, file_id, offset, cursor)
            cursor['session'] = session
            if provider == 'claude':
                cursor['advisor'] = True
            self.db.execute('INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?, ?, ?)', (
                file_id, identity, info.st_mtime_ns, info.st_size, offset, json.dumps(cursor), info.st_mtime,
            ))
            if offset < info.st_size or cursor.get('partial') or cursor.get('inherited'):
                self.partial.add(provider)
            return self.bytes_read < self.byte_limit and time.monotonic() < self.provider_deadline

    def read_log(self, stream, size, provider, file_id, offset, cursor):
        stream.seek(offset)
        pending = b''
        while time.monotonic() < self.provider_deadline:
            limit = min(READ_CHUNK, size - stream.tell(), self.byte_limit - self.bytes_read)
            if limit <= 0:
                break
            chunk = stream.read(limit)
            self.bytes_read += len(chunk)
            if not chunk:
                break
            pieces = (pending + chunk).split(b'\n')
            pending = pieces.pop()
            for raw in pieces:
                skipped = cursor.pop('skip_line', False)
                if len(raw) > MAX_LINE:
                    cursor['partial'] = True
                elif not skipped and not self.event(provider, file_id, offset, raw, cursor):
                    return offset
                offset += len(raw) + 1
            if len(pending) > MAX_LINE or cursor.get('skip_line'):
                cursor['skip_line'] = cursor['partial'] = True
                offset += len(pending)
                pending = b''
        return offset


def _usd(nano_usd):
    return nano_usd / 1_000_000_000 if nano_usd is not None else None


def _iso_china(at):
    return datetime.fromtimestamp(at, display_tz()).isoformat(timespec='auto')


def _cache_hit_ratio(cache_read, all_input):
    return round(cache_read / all_input, 6) if all_input > 0 else None


def _median_usd(nano_values):
    ordered = sorted(nano_values)
    if not ordered:
        return None
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return _usd(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2_000_000_000


def _timestamp_or_epoch(value):
    if isinstance(value, str):
        return _timestamp(value)
    if type(value) in (int, float) and math.isfinite(value) and _MIN_EPOCH <= value <= _MAX_EPOCH:
        return float(value)
    return None


def _worktree_key(value, home=None):
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    if value.startswith('~/worktrees/'):
        parts = value[len('~/worktrees/'):].split('/')
        return '/'.join(parts) if len(parts) == 2 and all(map(_name, parts)) else None
    if value.startswith('/'):
        if home is not None:
            _, wt = _place(value, home)
            return wt or None
        return None
    parts = value.split('/')
    return '/'.join(parts) if len(parts) == 2 and all(map(_name, parts)) else None


def _clean_issue(value):
    return value if type(value) is int and 1 <= value <= 10**9 else None


def _clean_title(value, *, verified=False):
    if not isinstance(value, str):
        return None
    if any(ord(ch) < 32 for ch in value):
        return None
    text = ' '.join(value.split())
    if not text:
        return None
    if not verified and _SYNTHETIC_ISSUE_TITLE.fullmatch(text):
        return None
    return text[:160]


def _is_standing_worktree(wt_key, standing_worktrees=(), task_worktrees=()):
    if not wt_key:
        return False
    if wt_key in standing_worktrees or wt_key == 'os/director':
        return True
    if wt_key in task_worktrees:
        return False
    _, _, slug = wt_key.partition('/')
    return slug == 'lead'


def _bucket_usd(total_tokens, priced_tokens, priced_nano):
    if total_tokens == 0:
        return 0.0
    return _usd(priced_nano) if priced_tokens > 0 else None


def _cache_fields(fresh=0, output=0, cache_read=0, cache_write=0, *, available=True):
    if not available:
        return {
            'fresh_tokens': None,
            'output_tokens': None,
            'cache_read_tokens': None,
            'cache_write_tokens': None,
            'input_tokens': None,
            'cache_hit_ratio': None,
        }
    all_input = fresh + cache_read + cache_write
    return {
        'fresh_tokens': fresh,
        'output_tokens': output,
        'cache_read_tokens': cache_read,
        'cache_write_tokens': cache_write,
        'input_tokens': all_input,
        'cache_hit_ratio': _cache_hit_ratio(cache_read, all_input),
    }


def _parse_review_rounds(assignments, now):
    """Validate Pod assignment chronology for one worktree, returning (groups, others) or None."""
    if not isinstance(assignments, (list, tuple)):
        return None
    reviews = []
    others = []
    seen_ids = set()
    for item in assignments:
        if not isinstance(item, dict):
            return None
        aid = item.get('assignment')
        role = item.get('role')
        active = item.get('active')
        if (not isinstance(aid, str) or not _NAME.fullmatch(aid) or aid in seen_ids
                or not isinstance(role, str) or not role or type(active) is not bool):
            return None
        seen_ids.add(aid)
        raw_start = item.get('dispatched_at')
        if raw_start is None:
            start = None
        else:
            start = _timestamp_or_epoch(raw_start)
            if start is None or start > now:
                return None
        raw_end = item.get('accepted_at')
        if active:
            if raw_end is not None or start is None:
                return None
            end = None
            eff_end = now
        else:
            end = _timestamp_or_epoch(raw_end)
            if end is None or end > now or (start is not None and end < start):
                return None
            eff_end = end
        if role == 'review':
            if start is None:
                return None
            reviews.append((start, end, eff_end, aid, active))
        else:
            others.append((start, end, eff_end, aid, role))
    reviews.sort(key=lambda row: (row[0], row[2], row[3]))

    def intervening_other(prev_start, next_start):
        for o_start, _o_end, o_eff_end, _o_aid, _o_active in others:
            if o_start is None:
                if o_eff_end > prev_start:
                    return True
            elif prev_start < o_start <= next_start:
                return True
        return False

    groups = []
    for start, end, eff_end, aid, active in reviews:
        if groups:
            g_start, g_end, g_eff_end, g_aids, g_active = groups[-1]
            if start < g_eff_end and not intervening_other(g_start, start):
                merged_active = g_active or active
                merged_end = None if merged_active else max(g_end, end)
                merged_eff_end = now if merged_active else merged_end
                groups[-1] = (g_start, merged_end, merged_eff_end, (*g_aids, aid), merged_active)
                continue
        groups.append((start, end, eff_end, (aid,), active))
    return groups, others


def _normalize_worktrees(worktrees, home, now):
    """Validate already-loaded worktree registry, standing seats, and Pod chronology metadata."""
    if not isinstance(worktrees, dict):
        return {}
    normalized = {}
    for raw_key, raw_meta in worktrees.items():
        if not isinstance(raw_meta, dict):
            continue
        wt_key = _worktree_key(raw_key, home)
        if not wt_key or wt_key in normalized:
            continue
        if raw_meta.get('standing') is True:
            normalized[wt_key] = {'standing': True}
            continue
        entry = {}
        if raw_meta.get('task') is True or raw_meta.get('standing') is False:
            entry['task'] = True
        issue = _clean_issue(raw_meta.get('issue'))
        if issue is not None:
            entry['issue'] = issue
            entry['task'] = True
        title = _clean_title(raw_meta.get('title'), verified=raw_meta.get('title_verified') is True)
        if title is not None:
            entry['title'] = title
            entry['task'] = True
        rounds = _parse_review_rounds(raw_meta.get('assignments'), now)
        if rounds is not None and rounds[0]:
            entry['rounds'] = rounds
            entry['task'] = True
        task_id = raw_meta.get('task_id')
        opened = _timestamp_or_epoch(raw_meta.get('task_opened_at'))
        if (issue is not None and task_id == f"{wt_key.split('/', 1)[0]}#{issue}"
                and opened is not None and opened <= now):
            entry.update(task_id=task_id, task_opened_at=opened)
            if rounds is not None:
                entry['rounds'] = rounds
        if entry:
            normalized[wt_key] = entry
    return normalized


def _format_models(provider_models, *, include_provider=False):
    rows = []
    for (p, m), stats in provider_models.items():
        total_t, priced_t, priced_nano, unpriced_t = stats
        item = {
            **({'provider': p} if include_provider else {}),
            'model': m,
            'tokens': total_t,
            'usd': _usd(priced_nano) if priced_t else None,
            'priced': not unpriced_t,
            **({'unpriced_tokens': unpriced_t} if unpriced_t else {}),
            **({'attribution_missing': True} if unpriced_t and m in token_prices.RATES[p] else {}),
        }
        rows.append((-(priced_nano if priced_t else -1), -total_t, p, m, item))
    rows.sort(key=lambda r: r[:4])
    return [r[4] for r in rows]


def _bucket_worktree_rounds(rounds_spec, events, *, week_floor=None, attribution=None):
    """Attribute worktree events to exact Pod review intervals without double-counting or guessing."""
    groups, others = rounds_spec
    buckets = [defaultdict(lambda: [0, 0, 0, 0]) for _ in groups]
    ambiguous = [0] * len(groups)
    for at, provider, model, tokens, nano_usd in events:
        matching = [
            idx for idx, (g_start, _g_end, g_eff_end, _aids, _act) in enumerate(groups)
            if g_start <= at <= g_eff_end
        ]
        other_matches = [(start, end, role) for start, _, end, _, role in others
                         if (start is None or start <= at) and at <= end]
        if attribution is not None:
            if len(matching) + len(other_matches) > 1:
                label = 'ambiguous'
            elif matching:
                label = 'review'
            elif len(other_matches) == 1 and other_matches[0][0] is not None and other_matches[0][2] == 'implement':
                label = 'build'
            else:
                label = 'unmatched'
            _add_cost(attribution[label], tokens, nano_usd)
        if not matching:
            continue
        g_start, _, g_end, _, _ = groups[matching[0]]
        overlaps = any((start is None or start < g_end) and g_start < end for start, end, _ in other_matches)
        if len(matching) != 1 or (other_matches if attribution is not None else overlaps):
            for idx in matching:
                ambiguous[idx] += tokens
            continue
        _add_cost(buckets[matching[0]][(provider, model)], tokens, nano_usd)

    out = []
    for idx, (start, end, _eff_end, aids, active) in enumerate(groups):
        bucket = buckets[idx]
        total_tokens = sum(cell[0] for cell in bucket.values())
        priced_tokens = sum(cell[1] for cell in bucket.values())
        priced_nano = sum(cell[2] for cell in bucket.values())
        ambig_tokens = ambiguous[idx]
        is_partial = bool(ambig_tokens) or (week_floor is not None and start < week_floor)
        out.append({
            'round': idx + 1,
            'assignment': aids[0] if len(aids) == 1 else None,
            'assignments': list(aids),
            'review_started_at': _iso_china(start),
            'review_ended_at': _iso_china(end) if end is not None else None,
            'active': active,
            'tokens': total_tokens,
            'usd': _bucket_usd(total_tokens, priced_tokens, priced_nano),
            'models': _format_models(bucket, include_provider=True),
            **({'partial': True} if is_partial else {}),
            **({'ambiguous_tokens': ambig_tokens} if ambig_tokens else {}),
        })
    return out


def _add_cost(cell, tokens, nano_usd):
    cell[0] += tokens
    if nano_usd is None:
        cell[3] += tokens
    else:
        cell[1] += tokens
        cell[2] += nano_usd


def _task_cost(meta, events, *, week_floor, now, partial):
    start = max(week_floor, meta['task_opened_at'])
    events = [event for event in events if event[0] >= start]
    if not events:
        return None
    models, attribution = defaultdict(lambda: [0, 0, 0, 0]), defaultdict(lambda: [0, 0, 0, 0])
    for _, provider, model, tokens, nano_usd in events:
        _add_cost(models[provider, model], tokens, nano_usd)
    spec = meta.get('rounds')
    rounds = (_bucket_worktree_rounds(spec, events, week_floor=start, attribution=attribution)
              if spec is not None else None)
    tokens, priced, nano, unpriced = map(sum, zip(*models.values()))
    return {
        'work_id': meta['task_id'], 'window_start': _iso_china(start), 'window_end': _iso_china(now),
        'tokens': tokens, 'usd': _bucket_usd(tokens, priced, nano),
        'partial': bool(partial or start > meta['task_opened_at']),
        'unpriced_tokens': unpriced, 'models': _format_models(models, include_provider=True),
        'rounds': rounds,
        'attribution': {label: {'tokens': n, 'usd': _bucket_usd(n, p, v), 'unpriced_tokens': u}
                        for label, (n, p, v, u) in attribution.items()} if spec is not None else None,
    }


def _output(rows, partial, registered, *, now=None, week_daily=None, history_daily=None,
            recent_output=None, worktree_meta=None, round_events=None, week_floor=None):
    wt_meta = worktree_meta or {}
    standing_wts = {w for w, meta in wt_meta.items() if meta.get('standing')}
    task_wts = {w for w, meta in wt_meta.items() if meta.get('task')}
    by_place = defaultdict(Counter)
    providers = Counter()
    unpriced = defaultdict(Counter)
    provider_prices, place_prices, worktree_prices = Counter(), Counter(), Counter()
    worktree_tokens = Counter()
    provider_models = {p: defaultdict(lambda: [0, 0, 0, 0]) for p in PROVIDERS}
    worktree_models = defaultdict(lambda: defaultdict(lambda: [0, 0, 0, 0]))
    # [fresh, output, cache_read, cache_write, split_missing_events, split_measured_events]
    provider_cache = {p: [0, 0, 0, 0, 0, 0] for p in PROVIDERS}
    agy_claude_cache_write_unsplit = False
    for row in rows:
        (provider, place, worktree, model, tokens, nano_usd,
         fresh, output, cache_read, cache_write, split_missing, split_measured) = row
        task_wt = '' if _is_standing_worktree(worktree, standing_wts, task_wts) else worktree
        providers[provider] += tokens
        by_place[place][provider] += tokens
        pc = provider_cache[provider]
        pc[0] += fresh
        pc[1] += output
        pc[2] += cache_read
        pc[3] += cache_write
        pc[4] += split_missing
        pc[5] += split_measured
        pm = provider_models[provider][(provider, model)]
        pm[0] += tokens
        if task_wt:
            worktree_tokens[task_wt] += tokens
            wm = worktree_models[task_wt][(provider, model)]
            wm[0] += tokens
        if nano_usd is None:
            unpriced[provider][model] += tokens
            pm[3] += tokens
            if task_wt:
                wm[3] += tokens
        else:
            provider_prices[provider] += nano_usd
            place_prices[place] += nano_usd
            pm[1] += tokens
            pm[2] += nano_usd
            if task_wt:
                worktree_prices[task_wt] += nano_usd
                wm[1] += tokens
                wm[2] += nano_usd
            if provider == 'agy' and model.startswith('claude-'):
                agy_claude_cache_write_unsplit = True

    # Build the 14-day local breakdown: live 7-day events + aged retained history.
    today = _china_midnight(time.time() if now is None else now).date()
    daily_keys = [(today - timedelta(days=offset)).isoformat() for offset in range(DAILY_DAYS - 1, -1, -1)]
    today_key = daily_keys[-1]
    history_cutoff_idx = DAILY_DAYS - WEEK_DAYS
    week_map = week_daily or {}
    hist_map = history_daily or {}
    daily_measured = {p for p in PROVIDERS if providers[p]}
    for (_day_key, p), stats in hist_map.items():
        if p in PROVIDERS and stats[0] > 0:
            daily_measured.add(p)

    def unavailable_day(is_partial):
        return {'tokens': None, 'usd': None, **_cache_fields(available=False), 'partial': is_partial}

    def format_day(stats, base_partial):
        tok, priced_tok, nano, fresh, output, cache_read, cache_write, split_missing, split_measured = stats
        split_avail = tok == 0 or split_measured > 0
        return {
            'tokens': tok,
            'usd': _bucket_usd(tok, priced_tok, nano),
            **_cache_fields(fresh, output, cache_read, cache_write, available=split_avail),
            'partial': bool(base_partial or split_missing > 0),
        }

    daily = []
    for idx, day_key in enumerate(daily_keys):
        prov_map = {}
        is_history_day = idx < history_cutoff_idx
        for p in PROVIDERS:
            if p not in daily_measured:
                prov_map[p] = unavailable_day(p in partial)
            elif is_history_day:
                h_stats = hist_map.get((day_key, p))
                if h_stats is None:
                    prov_map[p] = unavailable_day(True)
                else:
                    prov_map[p] = format_day(h_stats[:9], bool(h_stats[9]))
            else:
                if p in partial and not providers[p]:
                    prov_map[p] = unavailable_day(True)
                else:
                    w_stats = week_map.get((day_key, p), (0, 0, 0, 0, 0, 0, 0, 0, 0))
                    prov_map[p] = format_day(w_stats, p in partial)
        day_partial = (
            day_key == today_key
            or (is_history_day and (not daily_measured or any(prov_map[p]['partial'] for p in daily_measured)))
        )
        daily.append({'date': day_key, 'partial': day_partial, 'providers': prov_map})

    recent = recent_output or {}
    r_events = round_events or {}

    def provider_cache_view(p):
        if not providers[p]:
            return _cache_fields(available=False)
        fresh, output, cache_read, cache_write, split_missing, split_measured = provider_cache[p]
        if split_missing > 0:
            fields = _cache_fields(fresh, output, cache_read, cache_write, available=split_measured > 0)
            return {**fields, 'partial': True}
        return _cache_fields(fresh, output, cache_read, cache_write, available=True)

    def provider_recent_15m(p):
        if p not in daily_measured or (p in partial and not providers[p]):
            return None
        entry = recent.get(p)
        if entry is None:
            return 0
        total_out, missing_out = entry
        return None if missing_out > 0 else int(total_out)

    def wt_label(w):
        meta = wt_meta.get(w)
        if not meta or meta.get('standing'):
            return {}
        out = {}
        if 'issue' in meta:
            out['issue'] = meta['issue']
        if 'title' in meta:
            out['title'] = meta['title']
        return out

    top_wt_items = sorted(worktree_prices.items(), key=lambda row: (-row[1], row[0]))[:TOP_WORKTREES]
    ranked_worktrees = sorted(
        worktree_tokens.keys(),
        key=lambda w: (-(worktree_prices.get(w, -1)), -worktree_tokens[w], w),
    )
    by_worktree = []
    for w in ranked_worktrees:
        meta = wt_meta.get(w) or {}
        rounds_spec = meta.get('rounds')
        events = r_events.get(w, ())
        rounds_out = (
            _bucket_worktree_rounds(rounds_spec, events, week_floor=week_floor)
            if rounds_spec and rounds_spec[0] else None
        )
        task_cost = (_task_cost(meta, events, week_floor=week_floor, now=now, partial=partial)
                     if week_floor is not None and 'task_id' in meta else None)
        by_worktree.append({
            'worktree': w,
            'tokens': worktree_tokens[w],
            'usd': _usd(worktree_prices[w]) if w in worktree_prices else None,
            'partial': bool(partial),
            **wt_label(w),
            'models': _format_models(worktree_models[w], include_provider=True),
            'rounds': rounds_out,
            **({'task_cost': task_cost} if task_cost else {}),
        })

    unattributed = sum(tokens for provider, models in unpriced.items() for model, tokens in models.items()
                       if model in token_prices.RATES[provider])
    return {
        'api_value': {
            'total_usd': _usd(sum(provider_prices.values())) if provider_prices else None,
            'left_out_tokens': sum(sum(models.values()) for models in unpriced.values()),
            'unattributed_tokens': unattributed,
            'partial': bool(partial),
            'providers': [
                {'provider': p, 'tokens': providers[p] or None, 'usd': _usd(provider_prices.get(p)),
                 'partial': p in partial,
                 **({'cache_write_unsplit': True} if p == 'agy' and agy_claude_cache_write_unsplit else {}),
                 'unpriced': [{'model': m, 'tokens': t, **(
                     {'attribution_missing': True} if m in token_prices.RATES[p] else {}
                 )} for m, t in sorted(unpriced[p].items())],
                 'models': _format_models(provider_models[p]),
                 'cache': provider_cache_view(p),
                 'output_tokens_15m': provider_recent_15m(p)}
                for p in PROVIDERS
            ],
        },
        'daily': daily,
        'by_project': [
            {**({'project': name} if kind == 'project' else
                {'kind': kind, 'name': name} if kind == 'seat' else {'kind': kind}),
             'usd': _usd(place_prices.get((kind, name))), **{
                f'{p}_tokens': counts[p] if providers[p] else None for p in PROVIDERS
            }, **{
                f'{p}_share_percent': round(100 * counts[p] / providers[p]) if providers[p] else None
                for p in PROVIDERS
            }} for (kind, name), counts in sorted(by_place.items(), key=lambda row: (-row[1].total(), row[0]))
            if counts.total() > 0
        ],
        'top_worktrees': [{'worktree': w, 'usd': _usd(n), **wt_label(w)} for w, n in top_wt_items],
        'worktree_summary': {
            'task_count': len(worktree_tokens) if providers else None,
            'priced_task_count': len(worktree_prices) if providers else None,
            'median_usd': _median_usd(worktree_prices.values()),
            'partial': bool(partial),
        },
        'by_worktree': by_worktree,
        'idle_projects': (sorted(set(filter(_name, registered)) - {name for kind, name in by_place if kind == 'project'})
                          if providers and not partial else []),
        'prices_as_of': token_prices.AS_OF,
    }


def _china_midnight(at):
    return datetime.fromtimestamp(at, display_tz()).replace(hour=0, minute=0, second=0, microsecond=0)


def _ensure_schema(db):
    """Create or migrate the private SQLite cache in place without losing totals, cursors or discovery."""
    db.execute(
        'CREATE TABLE IF NOT EXISTS files (id TEXT PRIMARY KEY, inode TEXT, stamp INTEGER, '
        'size INTEGER, offset INTEGER, cursor TEXT, mtime REAL)'
    )
    db.execute('CREATE TABLE IF NOT EXISTS price_pin (as_of TEXT PRIMARY KEY)')
    db.execute('CREATE TABLE IF NOT EXISTS discovery (provider TEXT PRIMARY KEY, position INTEGER)')
    db.execute(
        'CREATE TABLE IF NOT EXISTS daily_history ('
        'day TEXT NOT NULL, provider TEXT NOT NULL, '
        'tokens INTEGER NOT NULL, priced_tokens INTEGER NOT NULL, nano_usd INTEGER NOT NULL, '
        'fresh_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, '
        'cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL, '
        'split_missing INTEGER NOT NULL DEFAULT 0, split_measured INTEGER NOT NULL DEFAULT 0, '
        'partial INTEGER NOT NULL DEFAULT 0, '
        'PRIMARY KEY (day, provider))'
    )
    existing_cols = tuple(row[1] for row in db.execute('PRAGMA table_info(events)').fetchall())
    if not existing_cols:
        db.execute(
            'CREATE TABLE events (provider TEXT, event TEXT, file TEXT, at REAL, '
            'project TEXT, worktree TEXT, model TEXT, tokens INTEGER, nano_usd INTEGER, '
            'fresh_tokens INTEGER, output_tokens INTEGER, '
            'cache_read_tokens INTEGER, cache_write_tokens INTEGER, '
            'PRIMARY KEY (provider, event))'
        )
    elif existing_cols != _EVENT_COLUMNS:
        if len(existing_cols) < len(_EVENT_COLUMNS) and _EVENT_COLUMNS[:len(existing_cols)] == existing_cols:
            for col in _EVENT_COLUMNS[len(existing_cols):]:
                db.execute(f'ALTER TABLE events ADD COLUMN {col} INTEGER')
        else:
            db.execute('DROP TABLE IF EXISTS events')
            db.execute('DELETE FROM files')
            db.execute('DELETE FROM discovery')
            db.execute('DELETE FROM daily_history')
            db.execute('DELETE FROM price_pin')
            db.execute(
                'CREATE TABLE events (provider TEXT, event TEXT, file TEXT, at REAL, '
                'project TEXT, worktree TEXT, model TEXT, tokens INTEGER, nano_usd INTEGER, '
                'fresh_tokens INTEGER, output_tokens INTEGER, '
                'cache_read_tokens INTEGER, cache_write_tokens INTEGER, '
                'PRIMARY KEY (provider, event))'
            )
    db.execute('CREATE INDEX IF NOT EXISTS events_file ON events(file)')
    db.execute('CREATE INDEX IF NOT EXISTS events_at ON events(at)')
    db.execute('CREATE INDEX IF NOT EXISTS events_worktree_at ON events(worktree, at)')
    if db.execute('PRAGMA user_version').fetchone()[0] != CACHE_SCHEMA_VERSION:
        db.execute(f'PRAGMA user_version = {CACHE_SCHEMA_VERSION}')


def _archive_expiring_events(db, week_floor, codex_floor, agy_floor, now, daily_floor_date):
    """Roll expiring events into bounded daily_history before 7-day pruning deletes them."""
    expiring = db.execute('''
        SELECT provider, at, tokens, nano_usd,
               fresh_tokens, output_tokens, cache_read_tokens, cache_write_tokens
        FROM events
        WHERE ((provider = 'claude' AND at < ?)
            OR (provider = 'codex' AND at < ?)
            OR (provider = 'agy' AND at < ?))
          AND at <= ?
    ''', (week_floor, codex_floor, agy_floor, now)).fetchall()
    if not expiring:
        return
    buckets = defaultdict(lambda: [0, 0, 0, 0, 0, 0, 0, 0, 0])
    for provider, at, tokens, nano_usd, fresh, output, cache_read, cache_write in expiring:
        if provider not in PROVIDERS or not tokens:
            continue
        day_key = _china_midnight(at).date().isoformat()
        if day_key < daily_floor_date:
            continue
        cell = buckets[(day_key, provider)]
        cell[0] += tokens
        if nano_usd is not None:
            cell[1] += tokens
            cell[2] += nano_usd
        if fresh is None or output is None or cache_read is None or cache_write is None:
            cell[7] += 1
        else:
            cell[3] += fresh
            cell[4] += output
            cell[5] += cache_read
            cell[6] += cache_write
            cell[8] += 1
    for (day_key, provider), stats in buckets.items():
        existing = db.execute(
            'SELECT tokens, partial FROM daily_history WHERE day = ? AND provider = ?',
            (day_key, provider),
        ).fetchone()
        if existing is not None:
            if existing[1] == 0:
                if stats[0] <= existing[0]:
                    continue
                row_partial = 1 if stats[7] > 0 else 0
            else:
                if existing[0] > stats[0]:
                    continue
                row_partial = 1
        else:
            row_partial = 1
        db.execute(
            'INSERT OR REPLACE INTO daily_history VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (day_key, provider, *stats, row_partial),
        )


def _update_daily_history(db, week_keys, today_key, week_daily, measured_providers, scan_partial):
    """Persist observations from the current 7-day scan so days survive as they age into days 8..14."""
    for provider in measured_providers:
        if provider not in scan_partial:
            for day_key in week_keys:
                stats = week_daily.get((day_key, provider), (0, 0, 0, 0, 0, 0, 0, 0, 0))
                row_partial = 1 if (day_key == today_key or stats[7] > 0) else 0
                db.execute(
                    'INSERT OR REPLACE INTO daily_history VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (day_key, provider, *stats, row_partial),
                )
        else:
            for day_key in week_keys:
                stats = week_daily.get((day_key, provider))
                if not stats or stats[0] <= 0:
                    continue
                existing = db.execute(
                    'SELECT tokens, partial FROM daily_history WHERE day = ? AND provider = ?',
                    (day_key, provider),
                ).fetchone()
                if existing is not None and (existing[1] == 0 or existing[0] > stats[0]):
                    continue
                db.execute(
                    'INSERT OR REPLACE INTO daily_history VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (day_key, provider, *stats, 1),
                )


_DAILY_EVENT_SELECT = '''
    SELECT CAST((at - ?) / 86400 AS INTEGER) AS day_idx, provider,
           sum(tokens),
           sum(CASE WHEN nano_usd IS NOT NULL THEN tokens ELSE 0 END),
           sum(COALESCE(nano_usd, 0)),
           sum(COALESCE(fresh_tokens, 0)), sum(COALESCE(output_tokens, 0)),
           sum(COALESCE(cache_read_tokens, 0)), sum(COALESCE(cache_write_tokens, 0)),
           sum(CASE WHEN fresh_tokens IS NULL OR output_tokens IS NULL
                         OR cache_read_tokens IS NULL OR cache_write_tokens IS NULL
                    THEN 1 ELSE 0 END),
           sum(CASE WHEN fresh_tokens IS NOT NULL AND output_tokens IS NOT NULL
                         AND cache_read_tokens IS NOT NULL AND cache_write_tokens IS NOT NULL
                    THEN 1 ELSE 0 END)
    FROM events WHERE {where}
    GROUP BY day_idx, provider
'''


def _reprice_retained_events(db, week_floor):
    """Refresh or clear old-pin USD on retained pre-window events without new provider reads."""
    retained = db.execute('''
        SELECT provider, event, model, nano_usd,
               fresh_tokens, output_tokens, cache_read_tokens, cache_write_tokens
        FROM events WHERE at < ?
    ''', (week_floor,)).fetchall()
    if not retained:
        return
    updates = []
    for provider, event, model, nano_usd, fresh, output, cache_read, cache_write in retained:
        new_nano = None
        if (fresh is not None and output is not None and cache_read is not None and cache_write is not None
                and ((provider == 'agy' and cache_write == 0)
                     or (provider == 'codex' and nano_usd is not None))):
            new_nano = token_prices.estimate_nano_usd(provider, model, (fresh, output, cache_read, cache_write, 0))
        if new_nano != nano_usd:
            updates.append((new_nano, provider, event))
    if updates:
        db.executemany('UPDATE events SET nano_usd = ? WHERE provider = ? AND event = ?', updates)


def collect(db, *, home, owner, now, registered=(), budget=MAX_BYTES, worktrees=None,
            roles=(), orchestration=None):
    """Return the Usage fields and bytes read. The private cache holds no message content."""
    today_midnight = _china_midnight(now)
    today_date = today_midnight.date()
    week_floor = (today_midnight - timedelta(days=WEEK_DAYS - 1)).timestamp()
    daily_floor = (today_midnight - timedelta(days=DAILY_DAYS - 1)).timestamp()
    week_keys = [(today_date - timedelta(days=offset)).isoformat() for offset in range(WEEK_DAYS - 1, -1, -1)]
    week_floor_date = week_keys[0]
    today_key = week_keys[-1]
    daily_floor_date = (today_date - timedelta(days=DAILY_DAYS - 1)).isoformat()
    wall_midnight = _china_midnight(time.time())
    # The projection clock selects what to display. Retain Codex counters by
    # the reader's clock, with an extra local day for a scan crossing midnight.
    codex_floor = (wall_midnight - timedelta(days=WEEK_DAYS)).timestamp()
    agy_floor = min(week_floor, codex_floor)
    retention_floors = {'claude': week_floor, 'codex': codex_floor, 'agy': agy_floor}
    roots = {
        'claude': home / '.local/state/claude/projects',
        'codex': home / '.config/orca/codex-runtime-home/home/sessions',
        'agy': home / '.gemini/antigravity-cli/conversations',
    }
    wt_meta = _normalize_worktrees(worktrees, home, now)
    standing_wts = {w for w, meta in wt_meta.items() if meta.get('standing')}
    task_wts = {w for w, meta in wt_meta.items() if meta.get('task')}
    folders, coordinators = _seat_records(roles, home)
    dispatchers = _dispatcher_groups(orchestration, coordinators)
    with db:
        _ensure_schema(db)
        _archive_expiring_events(db, week_floor, codex_floor, agy_floor, now, daily_floor_date)
        db.execute("DELETE FROM events WHERE provider = 'claude' AND (at < ? OR at > ?)", (week_floor, now))
        db.execute("DELETE FROM events WHERE provider = 'codex' AND at < ?", (codex_floor,))
        db.execute("DELETE FROM events WHERE provider = 'agy' AND at < ?", (agy_floor,))
        if db.execute('SELECT as_of FROM price_pin').fetchone() != (token_prices.AS_OF,):
            db.execute('DELETE FROM files')
            db.execute('DELETE FROM events WHERE at >= ?', (week_floor,))
            _reprice_retained_events(db, week_floor)
            db.execute('DELETE FROM discovery')
            db.execute('DELETE FROM daily_history WHERE day >= ?', (week_floor_date,))
            db.execute('UPDATE daily_history SET priced_tokens = 0, nano_usd = 0 WHERE day < ?', (week_floor_date,))
            db.execute('DELETE FROM price_pin')
            db.execute('INSERT INTO price_pin VALUES (?)', (token_prices.AS_OF,))
        db.execute(
            "DELETE FROM files WHERE mtime < CASE WHEN id LIKE 'codex:%' THEN ? "
            "WHEN id LIKE 'agy:%' THEN ? ELSE ? END",
            (codex_floor, agy_floor, week_floor),
        )
        scan = _Scan(db, home, owner, retention_floors, now, budget)
        for index, (provider, root) in enumerate(roots.items()):
            scan.start_provider(len(roots) - index)
            try:
                for size, path in scan.files(provider, root):
                    if provider == 'agy':
                        try:
                            if not agy_token_usage.scan_file(scan, path, _set_place):
                                break
                        except OSError:
                            scan.partial.add(provider)
                    elif size:
                        try:
                            if not scan.file(provider, path):
                                break
                        except OSError:
                            scan.partial.add(provider)
            except OSError:
                scan.partial.add(provider)
        rows = db.execute('''
            SELECT provider, project, worktree, model,
                   sum(tokens), sum(nano_usd),
                   sum(COALESCE(fresh_tokens, 0)), sum(COALESCE(output_tokens, 0)),
                   sum(COALESCE(cache_read_tokens, 0)), sum(COALESCE(cache_write_tokens, 0)),
                   sum(CASE WHEN fresh_tokens IS NULL OR output_tokens IS NULL
                                 OR cache_read_tokens IS NULL OR cache_write_tokens IS NULL
                            THEN 1 ELSE 0 END),
                   sum(CASE WHEN fresh_tokens IS NOT NULL AND output_tokens IS NOT NULL
                                 AND cache_read_tokens IS NOT NULL AND cache_write_tokens IS NOT NULL
                            THEN 1 ELSE 0 END),
                   json_extract(files.cursor, '$.session'), json_extract(files.cursor, '$.cwd')
            FROM events LEFT JOIN files ON files.id = events.file
            WHERE at BETWEEN ? AND ?
            GROUP BY provider, project, worktree, model, nano_usd IS NULL, events.file
        ''', (week_floor, now)).fetchall()
        week_daily = {}
        for row in db.execute(
            _DAILY_EVENT_SELECT.format(where='at BETWEEN ? AND ?'),
            (week_floor, week_floor, now),
        ):
            day_idx, provider = row[0], row[1]
            if provider in PROVIDERS and 0 <= day_idx < WEEK_DAYS:
                week_daily[(week_keys[int(day_idx)], provider)] = row[2:]
        # Persist any retained codex/agy events before week_floor (including late finalized events
        # on an already-complete local day) so counts advance idempotently and survive pruning.
        for row in db.execute(
            _DAILY_EVENT_SELECT.format(where='at >= ? AND at < ?'),
            (daily_floor, daily_floor, week_floor),
        ):
            day_idx, provider = row[0], row[1]
            if provider in PROVIDERS and 0 <= day_idx < DAILY_DAYS - WEEK_DAYS:
                day_key = (today_date - timedelta(days=DAILY_DAYS - 1 - int(day_idx))).isoformat()
                day_start = daily_floor + int(day_idx) * 86400
                prev = db.execute(
                    'SELECT tokens, priced_tokens, partial FROM daily_history WHERE day = ? AND provider = ?',
                    (day_key, provider),
                ).fetchone()
                if (prev is None
                        or row[2] > prev[0]
                        or (row[2] == prev[0] and (prev[2] == 1 or (prev[1] == 0 and row[3] > 0)))):
                    row_partial = int(provider in scan.partial or row[9] > 0 or retention_floors[provider] > day_start)
                    db.execute(
                        'INSERT OR REPLACE INTO daily_history VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (day_key, provider, *row[2:], row_partial),
                    )
        observed_week = {row[0] for row in rows if row[4]}
        history_providers = {
            row[0] for row in db.execute('SELECT DISTINCT provider FROM daily_history WHERE tokens > 0')
        }
        _update_daily_history(db, week_keys, today_key, week_daily, observed_week | history_providers, scan.partial)
        wall_daily_floor_date = (wall_midnight.date() - timedelta(days=DAILY_DAYS - 1)).isoformat()
        db.execute('DELETE FROM daily_history WHERE day < ?', (min(daily_floor_date, wall_daily_floor_date),))
        db.execute(
            'DELETE FROM daily_history WHERE rowid NOT IN '
            '(SELECT rowid FROM daily_history ORDER BY day DESC, provider ASC LIMIT ?)',
            (_MAX_HISTORY_ROWS,),
        )
        history_daily = {
            (row[0], row[1]): row[2:]
            for row in db.execute('''
                SELECT day, provider, tokens, priced_tokens, nano_usd,
                       fresh_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
                       split_missing, split_measured, partial
                FROM daily_history WHERE day >= ? AND day < ?
            ''', (daily_floor_date, week_floor_date))
        }
        recent_rows = db.execute('''
            SELECT provider, sum(COALESCE(output_tokens, 0)),
                   sum(CASE WHEN output_tokens IS NULL THEN 1 ELSE 0 END)
            FROM events WHERE at BETWEEN ? AND ?
            GROUP BY provider
        ''', (now - RECENT_SECONDS, now)).fetchall()
        recent_output = {provider: (total, missing) for provider, total, missing in recent_rows}
        observed_wts = {row[2] for row in rows if row[2] and not _is_standing_worktree(row[2], standing_wts, task_wts)}
        round_targets = sorted(w for w in observed_wts if {'rounds', 'task_id'} & wt_meta.get(w, {}).keys())
        round_events = defaultdict(list)
        for start in range(0, len(round_targets), 500):
            batch = round_targets[start:start + 500]
            placeholders = ', '.join('?' for _ in batch)
            for wt, at, provider, model, tokens, nano_usd in db.execute(
                f'SELECT worktree, at, provider, model, tokens, nano_usd '
                f'FROM events WHERE worktree IN ({placeholders}) AND at BETWEEN ? AND ? '
                f'ORDER BY worktree, at',
                (*batch, week_floor, now),
            ):
                round_events[wt].append((at, provider, model, tokens, nano_usd))
        attributed_rows = (
            (provider, _attribution(provider, session, cwd, project, wt, home, folders, dispatchers, task_wts),
             wt, *usage)
            for provider, project, wt, *usage, session, cwd in rows
        )
        return _output(
            attributed_rows, scan.partial, registered,
            now=now, week_daily=week_daily, history_daily=history_daily,
            recent_output=recent_output, worktree_meta=wt_meta, round_events=round_events,
            week_floor=week_floor,
        ), scan.bytes_read


def _usage_roles(store):
    from om_coordinator_launch import scan_folder_analyst_records
    from om_roles_thin import RoleRecords

    roles = RoleRecords(store).rows() if store is not None else []
    try:
        roles.extend(scan_folder_analyst_records()['records'])
    except (KeyError, OSError, ValueError):
        pass
    return roles


def snapshot(state_dir, now, registered, *, worktrees=None, role_store=None, orca_db=None):
    """Project onto Usage during an existing Workboard rebuild, using its private state."""
    import om_core as config
    from om_work.live_feed import CommsTailer

    path = Path(state_dir) / 'usage-tokens.sqlite3'
    try:
        owner, _ = config.uidgid()
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077):
                raise OSError('Usage cache permissions')
        finally:
            os.close(fd)
        roles = _usage_roles(role_store)
        with closing(sqlite3.connect(path, timeout=.1)) as db:
            orchestration = CommsTailer(orca_db)._open_ro() if orca_db is not None else None
            with closing(orchestration) if orchestration is not None else nullcontext():
                if orchestration is not None:
                    orchestration.execute('PRAGMA trusted_schema = OFF')
                    deadline = time.monotonic() + .15
                    orchestration.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
                output, _ = collect(db, home=config.HOME, owner=owner, now=now, registered=registered,
                                    worktrees=worktrees, roles=roles, orchestration=orchestration)
                return output
    except (KeyError, OSError, sqlite3.Error):
        return _output((), set(PROVIDERS), (), now=now)
