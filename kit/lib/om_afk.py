"""The owner's AFK state and its one transition path."""
from __future__ import annotations

import datetime as dt
import hashlib
import re

import om_admin_store as st
from om_redact import credential_literals
from om_shared_fmt import CHINA, TIME_FORWARD_SKEW, short_time

_SOURCES = ('switch', 'telegram')
# Pre-upgrade ended records stay readable; live transitions end only via _SOURCES.
_READABLE_END_REASONS = (*_SOURCES, 'backstop_0900', 'restart')
_START = re.compile(r"afk mode(?: on)?[.!]?", re.IGNORECASE)
_RETURN = re.compile(r"(?:i['’]?m back|afk(?: mode)? off)[.!]?", re.IGNORECASE)
_PROMPT = re.compile(r"afk", re.IGNORECASE | re.ASCII)


def afk_path(store):
    return store.root / 'afk-state.json'


def _valid_words(value):
    return (isinstance(value, str) and 0 < len(value) <= 240 and bool(value.strip())
            and not credential_literals(value))


def _valid_boot_id(value):
    return isinstance(value, str) and 0 < len(value) <= 128 and bool(value.strip())


def telegram_switch_words(value):
    if not _valid_words(value):
        return None
    phrase = ' '.join(value.split())
    return value if _START.fullmatch(phrase) or _RETURN.fullmatch(phrase) else None


def telegram_prompt_word(value):
    return isinstance(value, str) and bool(_PROMPT.fullmatch(value.strip()))


def _time(value):
    return type(value) in (int, float) and 0 < value < 253402214400


def _read(store, now, boot, ticks, *, raise_io=False):
    try:
        row = st.read_json(afk_path(store), strict=True)
    except FileNotFoundError:
        return {'v': 1}
    except (OSError, st.StoreError):
        if raise_io:
            raise
        return None
    except ValueError:
        return None
    if (not isinstance(row, dict) or type(row.get('v')) is not int or row['v'] != 1
            or set(row) - {'v', 'started_at', 'boot_id', 'started_ticks', 'source', 'words',
                          'ended_at', 'end_reason', 'telegram', 'switch_at'}):
        return None
    last = row.get('telegram')
    if ('boot_id' in row and not _valid_boot_id(row['boot_id'])
            or 'switch_at' in row and not _time(row['switch_at'])
            or 'telegram' in row and not _valid_event(last)):
        return None
    start, end = row.get('started_at'), row.get('ended_at')
    if start is None and set(row) - {'v', 'boot_id', 'telegram', 'switch_at'}:
        return None
    if start is not None and (not _time(start) or start > now + TIME_FORWARD_SKEW
                              or not _valid_boot_id(row.get('boot_id'))
                              or type(row.get('started_ticks')) is not int or row['started_ticks'] < 0
                              or row['boot_id'] == boot and row['started_ticks'] > ticks
                              or row.get('source') not in _SOURCES or not _valid_words(row.get('words'))):
        return None
    if end is not None and (not _time(end) or end < start or end > now + TIME_FORWARD_SKEW
                            or row.get('end_reason') not in _READABLE_END_REASONS):
        return None
    if end is None and ('end_reason' in row or 'ended_at' in row):
        return None
    return row


def _view(row):
    if row is None:
        return {'active': False, 'unclear': True, 'end_reason': 'unclear'}
    start = row.get('started_at')
    return {**row, 'active': start is not None and 'ended_at' not in row, 'unclear': False}


def delegated_window_locked(store, *, clock, raise_io=False):
    """Project the active interval while the caller holds the admin store lock."""
    try:
        boot = st.boot_id()
        now = clock()
        ticks = st.boottime_ns()
    except (OSError, ValueError):
        if raise_io:
            raise
        return None
    if not boot or not _time(now) or type(ticks) is not int or ticks < 0:
        return None
    row = _read(store, now, boot, ticks, raise_io=raise_io)
    if row is None or not _view(row)['active']:
        return None
    return {
        'id': st.digest([row['boot_id'], row['started_ticks'], row['started_at']]),
        'started_at': dt.datetime.fromtimestamp(row['started_at'], CHINA).isoformat(),
        'start_words': row['words'],
    }


def ended_window_locked(store, *, clock, max_age=86400):
    """The last AFK interval for a day (by default) after it ended, or None."""
    try:
        boot, now, ticks = st.boot_id(), clock(), st.boottime_ns()
    except (OSError, ValueError):
        return None
    if not boot or not _time(now) or type(ticks) is not int or ticks < 0:
        return None
    row = _read(store, now, boot, ticks)
    if row is None or row.get('started_at') is None or 'ended_at' not in row:
        return None
    if row['ended_at'] <= now - max_age:
        return None
    return {'id': st.digest([row['boot_id'], row['started_ticks'], row['started_at']]),
            **{key: row[key] for key in ('started_at', 'ended_at', 'end_reason')}}


def unreadable_key_locked(store, *, clock):
    """Stable dedupe key when afk-state.json exists and is unreadable, or None when absent or valid."""
    try:
        boot, now, ticks = st.boot_id(), clock(), st.boottime_ns()
    except (OSError, ValueError):
        return None
    if not boot or not _time(now) or type(ticks) is not int or ticks < 0:
        return None
    row = _read(store, now, boot, ticks, raise_io=True)
    if row is not None:
        return None
    try:
        data = st._read_json_bytes(afk_path(store), strict=True)
    except (OSError, st.StoreError):
        return None
    return 'afk-unreadable:' + hashlib.sha256(data).hexdigest()[:32]


def unreadable_notice():
    """Telegram HTML notice sent once when the saved AFK record is unreadable."""
    return ('⚠️ <b>AFK mode is off</b>\n'
            'The saved AFK record is unreadable, so AFK mode reads as off. '
            'Send "AFK mode" to turn it on again.')


def _valid_event(event):
    return (isinstance(event, (tuple, list)) and len(event) == 2 and type(event[0]) is int
            and 0 <= event[0] < 2**52 and _time(event[1]))


def _telegram_order(row, event, now):
    update, at = event
    last = row.get('telegram')
    if at > now + TIME_FORWARD_SKEW or (last and update <= last[0] and at - last[1] < 7 * 86400):
        return False
    row['telegram'] = [update, max(at, last[1]) if last else at]
    # Telegram message timestamps cannot order two events in the same second.
    return at > int(row.get('switch_at', 0))


def transition(store, *, now, source=None, words=None, check=None, event=None):
    """Return the effective state and its clock sample from the same admin lock."""
    if source is not None and source not in _SOURCES:
        raise ValueError('Invalid AFK source.')
    if (source == 'telegram') != (event is not None) or event is not None and not _valid_event(event):
        raise ValueError('Invalid AFK Telegram activity.')
    if words is not None and (source is None or not _valid_words(words)):
        raise ValueError('AFK switch words must be bounded nonsecret text.')
    if event is not None and words is not None and telegram_switch_words(words) is None:
        raise ValueError('Invalid AFK Telegram switch words.')
    returning = event is not None and words is not None and bool(_RETURN.fullmatch(' '.join(words.split())))
    start_words = None if returning else words
    with store.lock():
        try:
            boot = st.boot_id()
        except (OSError, ValueError):
            boot = None
        now = now() if callable(now) else now
        if not _time(now):
            raise ValueError('Invalid AFK clock.')
        try:
            ticks = st.boottime_ns()
        except (OSError, ValueError):
            ticks = None
        if not boot or type(ticks) is not int or ticks < 0:
            if source is not None:
                raise ValueError('AFK boot clock is unavailable.')
            return _view(None), now
        old = _read(store, now, boot, ticks)
        read_only = source is None or (event is not None and words is None)
        if old is None and read_only:
            return _view(None), now
        row = dict(old or {'v': 1})
        if read_only:
            return _view(row), now
        started_at = now
        if event is not None:
            applies = _telegram_order(row, event, now)
            started_at = min(event[1], now)
            if not applies or _view(row)['active']:
                start_words = None
        else:
            applies = True
            row['switch_at'] = now
        if start_words is not None:
            row.pop('ended_at', None)
            row.pop('end_reason', None)
            row.update(boot_id=boot, started_at=started_at, started_ticks=ticks, words=start_words, source=source)
        elif applies and (returning or event is None) and _view(row)['active']:
            row.update(ended_at=max(now, row['started_at']), end_reason=source)

        if row != old:
            st.write_atomic(afk_path(store), st.canonical(row) + b'\n', before_replace=check)
        elif check is not None:
            check()
        return _view(row), now


def format_status_line(state, now):
    if state['unclear']:
        return 'AFK mode: off (state unclear)'
    if not state['active']:
        return 'AFK mode: off'
    words = ' '.join(state['words'].split())
    return f"AFK mode: on since {short_time(state['started_at'], now)} via {state['source']} · {words}"
