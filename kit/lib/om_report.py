"""ce.report/1: one fact model for what CE tells a person, rendered for Telegram and the terminal.

A report is plain JSON-ready data. The monitor builds one per notice, and approvals, receipts and
readiness views can do the same. Two renderers read it:

- render_html: Telegram HTML. Escaped, summary first, at most 3,800 UTF-16 units, no tables, no
  ANSI. A report that would not fit loses detail in a fixed order (healthy lines, model text,
  long lists, limitations) and never a tag halfway.
- render_text: the terminal, through omctl.style, so it has the kit's one look.

`--json` prints the report itself: JSON stays the interface, and neither rendering can say
something the facts do not.

Every string is scrubbed (om_redact) and stripped of control and bidirectional characters when
the report is built, so no renderer has to remember to. Standard library only.
"""
from __future__ import annotations

import datetime as dt
import html
import re

from om_shared_fmt import display_tz

SCHEMA = 'ce.report/1'
NETWORK_TITLE = 'Network'
KINDS = ('health', 'incident', 'recovery', 'investigation', 'repair', 'receipt', 'approval', 'readiness', 'notice')
#: Worst first. UNKNOWN is never healthy; DEFERRED, PAUSED and MAINTENANCE are deliberate states.
LEVELS = ('FAIL', 'WARN', 'UNKNOWN', 'MAINTENANCE', 'PAUSED', 'INFO', 'DEFERRED', 'PASS')
RANK = {'PASS': 0, 'DEFERRED': 0, 'INFO': 1, 'PAUSED': 2, 'MAINTENANCE': 3, 'UNKNOWN': 4, 'WARN': 5, 'FAIL': 6}
#: Telegram marks: restrained, one per level, and always followed by words.
MARKS = {'PASS': '✅', 'INFO': 'ℹ️', 'WARN': '⚠️', 'FAIL': '❌', 'UNKNOWN': '❔', 'DEFERRED': '◌', 'PAUSED': '⏸',
         'MAINTENANCE': '🔧'}
#: The headline word for a report whose worst level is this one.
HEADLINE = {'PASS': 'Healthy', 'DEFERRED': 'Healthy', 'INFO': 'Healthy', 'PAUSED': 'Paused',
            'MAINTENANCE': 'Maintenance', 'UNKNOWN': 'Attention', 'WARN': 'Attention', 'FAIL': 'Failing'}
WORDS = {'PASS': 'Healthy', 'INFO': 'Info', 'WARN': 'Attention', 'FAIL': 'Failing', 'UNKNOWN': 'Unknown',
         'DEFERRED': 'Deferred', 'PAUSED': 'Paused', 'MAINTENANCE': 'Maintenance'}
TELEGRAM_LIMIT = 3800
MODEL_LABEL = 'Hermes wrote (model text; OS has not verified it)'
#: Where the whole report is when Telegram's copy had to drop detail.
MORE = 'sudo omctl host admin monitor'
_KEYS = {'schema', 'kind', 'title', 'level', 'summary', 'impact', 'doing', 'action', 'items', 'model', 'limitations',
         'refs', 'checked_at'}
_REF = re.compile(r'[a-z][a-z_]{0,31}\Z')


def clean(text, limit=600) -> str:
    """Text fit for a report: credentials scrubbed, no control or bidirectional characters, bounded."""
    from om_redact import sanitize
    text = sanitize(str(text if text is not None else ''))[0]
    text = ''.join(ch for ch in text if ch in '\n' or (ord(ch) >= 32 and ord(ch) != 127 and not 0x80 <= ord(ch) <= 0x9f
                                                       and not 0x200b <= ord(ch) <= 0x200f
                                                       and not 0x202a <= ord(ch) <= 0x202e
                                                       and not 0x2066 <= ord(ch) <= 0x2069 and ord(ch) != 0xfeff))
    return clip(text.strip(), limit)


def clip(text, limit) -> str:
    """At most limit characters for a reader: everything up to the last whole word that fits, then '…' (AC19 run 2:
    "…external CE Her", "…is onli…"). Any whitespace ends a word. Only a single word longer than the limit is cut
    inside itself. A limit below 1 leaves nothing (Q4322-01, Q4322-03)."""
    text = str(text)
    if limit < 1:
        return ''
    if len(text) <= limit:
        return text
    head = text[:limit - 1]
    if not text[limit - 1].isspace():          # the cut falls inside a word: go back to where it began
        # Any whitespace, Unicode's too (a no-break or em space ends a word as a space does, Q4322-01).
        boundary = next((i for i in range(len(head) - 1, 0, -1) if head[i].isspace()), -1)
        if boundary > 0:
            head = head[:boundary]
    while head and (head[-1].isspace() or head[-1] in ',;:·-–—'):
        head = head[:-1]
    return head + '…'


def worst(levels) -> str:
    levels = [lv for lv in levels if lv in RANK]
    return max(levels, key=lambda lv: RANK[lv]) if levels else 'PASS'


def item(name, level, text='', *, key=None) -> dict:
    if level not in RANK:
        raise ValueError('Unknown report level: ' + str(level))
    out = {'name': clean(name, 60), 'level': level, 'text': clean(text, 300)}
    if key:
        out['key'] = clean(key, 160)
    return out


def action(text, command=None, *, needed=True) -> dict:
    return {'needed': bool(needed), 'text': clean(text, 400), 'command': clean(command, 200) if command else None}


def build(kind, title, *, summary, level=None, items=(), impact='', doing='', action=None, model=None,
          limitations=(), refs=None, checked_at=None) -> dict:
    """One report. `level` defaults to the worst item; `model` is {'text': …} written by a model,
    always shown labelled and quoted, never as CE's own words."""
    items = [dict(i) for i in items]
    report = {'schema': SCHEMA, 'kind': kind, 'title': clean(title, 80), 'level': level or worst(i['level'] for i in items),
              'summary': clean(summary, 600), 'impact': clean(impact, 400) or None, 'doing': clean(doing, 400) or None,
              'action': action, 'items': items,
              'model': ({'label': clean(model.get('label') or MODEL_LABEL, 80), 'text': clean(model['text'], 6000)}
                        if model and str(model.get('text') or '').strip() else None),
              'limitations': [clean(x, 300) for x in limitations if str(x).strip()][:10],
              'refs': {k: clean(v, 80) for k, v in (refs or {}).items() if v},
              'checked_at': checked_at or dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')}
    check(report)
    return report


def check(report) -> dict:
    """The schema, enforced: unknown keys, kinds and levels are refused, never ignored."""
    if not isinstance(report, dict) or set(report) != _KEYS or report['schema'] != SCHEMA:
        raise ValueError('Not a ' + SCHEMA + ' report.')
    if report['kind'] not in KINDS or report['level'] not in RANK:
        raise ValueError('Unknown report kind or level.')
    for i in report['items']:
        if set(i) - {'name', 'level', 'text', 'key'} or i.get('level') not in RANK:
            raise ValueError('A report item has unknown keys or an unknown level.')
    a = report['action']
    if a is not None and (set(a) != {'needed', 'text', 'command'} or type(a['needed']) is not bool):
        raise ValueError('A report action is {needed, text, command}.')
    if any(not _REF.fullmatch(k) for k in report['refs']):
        raise ValueError('Report references are short lowercase names.')
    return report


def when(value, *, short_china=False) -> str:
    """Format a human time while stored values stay ISO."""
    try:
        moment = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=dt.timezone.utc)
        if short_china:
            return moment.astimezone(display_tz()).strftime('%a %H:%M')
        return moment.astimezone().strftime('%Y-%m-%d %H:%M %Z').strip()
    except (TypeError, ValueError, OverflowError, OSError):
        if short_china:
            return 'unknown'
        return str(value or 'unknown')


def footer(report) -> str:
    refs = report['refs']
    parts = ['Checked ' + when(report['checked_at'], short_china=report['title'] == NETWORK_TITLE)]
    for key, label in (('operation', 'Operation'), ('incident', 'Incident'), ('sweep', 'Sweep'), ('release', 'Release')):
        if refs.get(key):
            parts.append(label + ' ' + refs[key])
    return ' · '.join(parts)


# ---------- Telegram ----------

def utf16_len(text) -> int:
    return len(text.encode('utf-16-le')) // 2


def _e(text) -> str:
    return html.escape(str(text), quote=False)


def _item_html(i) -> str:
    return MARKS[i['level']] + ' <b>' + _e(i['name']) + '</b>' + (' · ' + _e(i['text']) if i['text'] else '')


def _cut(text, n) -> str:
    return clip(text, n)


def _html_blocks(report, *, items, model_chars, show_limits, text_chars) -> list:
    blocks = ['<b>' + _e(report['title']) + ' · ' + HEADLINE[report['level']] + '</b>\n' + _e(_cut(report['summary'], text_chars))
              + ('\nImpact: ' + _e(_cut(report['impact'], text_chars)) if report['impact'] else '')]
    if items:
        blocks.append('\n'.join(items))
    if report['doing']:
        blocks.append('<b>Doing</b>\n' + _e(_cut(report['doing'], text_chars)))
    a = report['action']
    if a:
        blocks.append(('<b>Your action</b>\n' if a['needed'] else '<b>Action</b>\n') + _e(_cut(a['text'], text_chars))
                      + ('\n<code>' + _e(a['command']) + '</code>' if a['command'] else ''))
    m = report['model']
    if m and model_chars:
        blocks.append('<i>' + _e(m['label']) + '</i>\n<blockquote>' + _e(_cut(m['text'], model_chars)) + '</blockquote>')
    elif m:
        blocks.append('<i>' + _e(m['label']) + ': too long for one message; ' + _e(MORE) + ' shows it.</i>')
    if report['limitations'] and show_limits:
        blocks.append('<i>Limits: ' + _e('; '.join(report['limitations'])) + '</i>')
    blocks.append('<i>' + _e(footer(report)) + '</i>')
    return blocks


def render_html(report, limit=TELEGRAM_LIMIT) -> str:
    """Telegram HTML within `limit` UTF-16 units. Detail goes first in a fixed order: healthy lines
    collapse to a count, model text shortens, then long lists, then the limitations; the headline,
    the summary, the action and the footer always stay."""
    check(report)
    lines = [_item_html(i) for i in report['items']]
    problems = [i for i in report['items'] if i['level'] not in ('PASS', 'INFO')]
    healthy = len(report['items']) - len(problems)
    collapsed = [_item_html(i) for i in problems] + ([MARKS['PASS'] + ' ' + str(healthy) + ' more healthy'] if healthy else [])
    model_len = len((report['model'] or {}).get('text', ''))
    attempts = [dict(items=lines, model_chars=model_len, show_limits=True, text_chars=600),
                dict(items=collapsed, model_chars=model_len, show_limits=True, text_chars=600)]
    for chars in (2400, 1600, 900, 400):
        if chars < model_len:
            attempts.append(dict(items=collapsed, model_chars=chars, show_limits=True, text_chars=600))
    for keep in (12, 6, 3):
        if len(collapsed) > keep:
            short = collapsed[:keep] + ['… ' + str(len(collapsed) - keep) + ' more: ' + _e(MORE)]
            attempts.append(dict(items=short, model_chars=min(model_len, 400), show_limits=False, text_chars=400))
    attempts.append(dict(items=collapsed[:3], model_chars=0, show_limits=False, text_chars=200))
    attempts.append(dict(items=[], model_chars=0, show_limits=False, text_chars=120))
    for a in attempts:
        text = '\n\n'.join(_html_blocks(report, **a))
        if utf16_len(text) <= limit:
            return text
    # Unreachable with the bounds clean() sets; kept so the limit is a guarantee, not a hope.
    return '<b>' + _e(report['title'][:40]) + ' · ' + HEADLINE[report['level']] + '</b>'


# ---------- the terminal ----------

def render_text(report, style=None) -> str:
    """The same facts for a terminal, in the kit's style (plain in a pipe)."""
    from omctl import style as st
    style = style or st.PLAIN
    check(report)
    out = [style.title(report['title'] + ' · ' + HEADLINE[report['level']], icon='plan')]
    out += style.wrap(report['summary'])
    if report['impact']:
        out += style.wrap('Impact: ' + report['impact'])
    if report['items']:
        out.append('')
        width = max(len(i['level']) for i in report['items'])
        names = min(max(len(i['name']) for i in report['items']), 24)
        for i in report['items']:
            out.append('  ' + style.level(i['level']) + ' ' * (width - len(i['level'])) + '  '
                       + style.label(i['name'].ljust(names)) + ('  ' + i['text'] if i['text'] else ''))
    if report['doing']:
        out += ['', style.heading('Doing')] + style.wrap(report['doing'])
    a = report['action']
    if a:
        out += ['', style.heading('Your action' if a['needed'] else 'Action')] + style.wrap(a['text'])
        if a['command']:
            out.append('  ' + style.command(a['command']))
    if report['model']:
        out += ['', style.heading(report['model']['label'])]
        out += ['  > ' + line if line else '  >' for line in report['model']['text'].splitlines()]
    if report['limitations']:
        out += ['', style.heading('Limits')] + [w for x in report['limitations'] for w in style.wrap('- ' + x, hang=4)]
    out += ['', style.muted(footer(report))]
    return '\n'.join(out)
