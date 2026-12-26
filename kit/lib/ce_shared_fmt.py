"""Neutral shared time and rollout-name formatting helpers."""
from __future__ import annotations

import datetime as dt
import re

CHINA = dt.timezone(dt.timedelta(hours=8))  # j3w1 reads times in China time; China keeps no daylight saving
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
        at, today = (dt.datetime.fromtimestamp(t, CHINA) for t in (value, now))
    except (ValueError, OverflowError, OSError):
        return ''
    days = (today.date() - at.date()).days
    return (at.strftime('%H:%M') if days == 0 else at.strftime('%a %H:%M') if days < 7
            else f'{MONTHS[at.month - 1]} {at.day}')
