"""Neutral shared time and rollout-name formatting helpers."""
from __future__ import annotations

import datetime as dt
import re
from zoneinfo import ZoneInfo

import om_settings as _settings


def display_timezone_name() -> str:
    return _settings.display_time_zone()


def display_tz() -> ZoneInfo:
    return ZoneInfo(display_timezone_name())


def zone_short_name(tz_name: str | None = None) -> str:
    return _settings.display_zone_short_name(tz_name)


def zone_suffix(tz_name: str | None = None) -> str:
    short = zone_short_name(tz_name)
    return f' {short} time' if short else ''


#: Original v1 stored-file clock (UTC+8, Asia/Shanghai) for reading pre-settings history and receipts (#2).
LEGACY_STORAGE_TZ = ZoneInfo('Asia/Shanghai')

CHINA = display_tz()  # Backward-compatible export. Formatters read the current settings.
MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
TIME_FORWARD_SKEW = 60  # New records may arrive while a sweep reads its sources.
_ROLLOUT_NAME = re.compile(r'rollout-[0-9T-]+-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl\Z')

#: Shared work/agent status constants.
WORK_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z')
AGENT_STATES = ('needs-you', 'working', 'blocked', 'in-review', 'idle', 'delivered', 'failed')
WORK_STATES = ('recorded', 'sending', 'delivered', 'working', 'blocked', 'in-review', 'needs-you',
               'done', 'failed', 'unknown', 'superseded')
WORK_OPEN = ('recorded', 'sending', 'delivered', 'working', 'blocked', 'in-review', 'needs-you')
WORK_ACTIVE = ('working', 'in-review', 'needs-you', 'blocked')
STATUS_REPORT_TEXT_FIELDS = ('reason', 'blocker', 'next_step')
ANALYST_KINDS = ('analyst', 'one-off')


def short_time(value, now):
    try:
        if isinstance(value, str):
            parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
            value = parsed.timestamp() if parsed.tzinfo else None
        if type(value) not in (int, float) or not 0 < value <= now + TIME_FORWARD_SKEW:
            return ''
        tz = display_tz()
        at, today = (dt.datetime.fromtimestamp(t, tz) for t in (value, now))
    except (ValueError, OverflowError, OSError):
        return ''
    days = (today.date() - at.date()).days
    return (at.strftime('%H:%M') if days == 0 else at.strftime('%a %H:%M') if days < 7
            else f'{MONTHS[at.month - 1]} {at.day}')
