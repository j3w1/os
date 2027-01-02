"""Surviving fast-Telegram result store and media handover inbox (FB-9 Row 1).

Holds the lightweight 30s result pickup (FA-12), one-bubble tracking (FF-3),
and root-admission media handover inbox (FA-13).
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import html
import json
import os
import pathlib
import re
import stat
import time
from types import SimpleNamespace

import om_admin_store as st
from om_owner_requests import (
    Refused, check_owner_wording, check_post_format, markdown_to_owner_html, owner_text_style_warnings,
    owner_wording_fixes, plain_owner_html_fix, post_format_fixes,
)

RESULTS_ROOT = st.ROOT / 'telegram-results'
RESULT_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z')
RESULT_STATES = ('sent', 'unknown')
FOLLOW_UP_SECONDS = 15 * 60
FOLLOW_UP_READ_GAP = 'Director follow-ups could not be read'
RESULT_TEXT_MAX = 3500
RESULT_WIRE_FORMAT = 2
_LEGACY_RESULT_KEYS = frozenset({
    'id', 'dedupe_key', 'text_html', 'result', 'recorded_at',
    'reply_to', 'ack_message', 'chat', 'result_receipt', 'result_message', 'source',
})
PLAN_SO_FAR_POSTS_FILE = 'plan-so-far-posts.json'
PLAN_SO_FAR_POSTS_LIMIT = 20
POST_ANALYST_MAX = 80
POST_TLDR_MAX = 200
POST_PATH_MAX = 240
POST_EVIDENCE_PATH = re.compile(r'[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+){1,8}\.md\Z')
_MIN_POST_EPOCH = 946_684_800
#: The receiving agent's one holding line for a chat answer still pending (tasks result --interim, #635).
HOLD_TEXT_MAX = 200
HOLD_SUFFIX = '.hold'
#: The Telegram text standard (docs/agents/HERMES.md#telegram-text-standard, #635). A line that is only one of these
#: acknowledgements carries no fact; the 👍 reaction and typing already say it.
FILLER = frozenset({'delivered', 'received', 'message received', 'got it', 'noted', 'on it',
                    'hope this helps', 'let me know if you need anything else',
                    'let me know if you have any questions'})
#: A paragraph longer than this without a line break is a wall of text.
WALL_CHARS = 400
#: Soft length target for a post-install release notice (#938 c6).
RELEASE_NOTICE_MAX_CHARS = 1500
#: Maximum line count (including blank lines) and anchor for generated network alerts (#951).
NETWORK_ALERT_MAX_LINES = 8
NETWORK_ALERT_ANCHOR = 'docs/agents/HERMES.md#network-alert'
NETWORK_ALERT_INTERNAL_TERMS = re.compile(
    r'\b(?:boundary|broker|probe|sweep)\b|unknown is not healthy',
    re.IGNORECASE,
)
#: Every `--post-kind` value and its canonical HERMES.md anchor (#938 c6).
POST_KIND_ANCHORS = {
    'plan_so_far': 'docs/agents/HERMES.md#telegram-text-standard',
    'release_notice': 'docs/agents/HERMES.md#release-notice',
}
RAW_ENTITY_HINT = re.compile(r'&(?:amp;)?(?:#[0-9]{1,7}|#[xX][0-9A-Fa-f]{1,6}|quot|apos|nbsp);')
THE_OWNER_HINT = re.compile(r'\bthe owner\b', re.IGNORECASE)
STYLE_HINTS = {
    'filler_line': 'a line is only an acknowledgement word; it was kept, since Delivered or Received can be a real state, '
                   'so drop it yourself if it only acknowledges',
    'filler': 'the text is only filler; say the fact instead (the 👍 already confirms receipt)',
    'wall_of_text': 'a paragraph is a wall of text; use short lines with bold key words',
    'repeated_line': 'a line is repeated; say each fact once',
    'raw_entity': 'text contains a raw HTML entity (such as &#39; or &quot;); type the character itself',
    'the_owner': 'write "j3w1", never "the owner"',
}


def _visible(text: str) -> str:
    return re.sub(r'<[^>]*>', '', text)


def _filler_line(line: str) -> bool:
    return _visible(line).strip().rstrip('.!…').strip().lower() in FILLER


def style_warnings(text: str) -> list[str]:
    """Name what breaks the Telegram text standard in text (HTML or plain). It never changes the text."""
    plain = _visible(text)
    warnings = []
    lines = [line.strip() for line in plain.split('\n') if line.strip()]
    if lines and all(_filler_line(line) for line in lines):
        warnings.append('filler')
    elif any(_filler_line(line) for line in lines):
        warnings.append('filler_line')
    if any(len(block.strip()) > WALL_CHARS and '\n' not in block.strip() for block in re.split(r'\n\s*\n', plain)):
        warnings.append('wall_of_text')
    if len(lines) != len(set(lines)):
        warnings.append('repeated_line')
    if RAW_ENTITY_HINT.search(plain):
        warnings.append('raw_entity')
    if THE_OWNER_HINT.search(plain):
        warnings.append('the_owner')
    return warnings


def release_notice_warnings(raw_text: str, visible: str) -> list[str]:
    """Return non-blocking style warnings for `--post-kind release_notice` (#938 c6, #1018)."""
    anchor = POST_KIND_ANCHORS['release_notice']
    warnings = []
    non_empty_raw = [line.strip() for line in raw_text.splitlines() if line.strip()]
    first_raw = non_empty_raw[0] if non_empty_raw else ''
    has_emoji = bool(first_raw) and ord(first_raw[0]) > 127
    has_bold = '<b>' in first_raw and '</b>' in first_raw
    has_version = bool(re.search(r'\b\d+\.\d+\.\d+\b', first_raw))
    if not (has_emoji and has_bold and has_version):
        warnings.append(
            f'release notice line 1 should start with an emoji, bold title and version '
            f'(e.g. "🚀 <b>OS 5.0.N installed</b>") ({anchor})'
        )
    second_raw = non_empty_raw[1] if len(non_empty_raw) >= 3 else ''
    if not (second_raw.startswith('<i>') and second_raw.endswith('</i>')):
        warnings.append(
            f'release notice line 2 should be an italic one-line summary '
            f'(e.g. "<i>Dev · all tests passed (N).</i>") ({anchor})'
        )
    body_raw = non_empty_raw[2:-1] if len(non_empty_raw) >= 4 else []
    has_section = any(
        bool(line) and ord(line[0]) > 127 and not line.startswith('•') and '<b>' in line and '</b>' in line
        for line in body_raw
    )
    has_bullet = any(line.lstrip().startswith('•') for line in visible.splitlines())
    if not (has_section and has_bullet):
        warnings.append(
            f'release notice should group changes under emoji-led bold section headings with "•" bullets ({anchor})'
        )
    visible_len = len(visible.strip())
    if visible_len > RELEASE_NOTICE_MAX_CHARS:
        warnings.append(
            f'release notice is {visible_len} characters (over ~{RELEASE_NOTICE_MAX_CHARS}); keep it concise ({anchor})'
        )
    return warnings


def network_alert_warnings(raw_text: str, visible: str | None = None) -> list[str]:
    """Return non-blocking style warnings for generated network alerts (#951)."""
    anchor = NETWORK_ALERT_ANCHOR
    plain = _visible(raw_text) if visible is None else visible
    warnings = []
    raw_lines = raw_text.strip().splitlines()
    if len(raw_lines) > NETWORK_ALERT_MAX_LINES:
        warnings.append(
            f'network alert has {len(raw_lines)} lines (at most {NETWORK_ALERT_MAX_LINES}) ({anchor})'
        )
    non_empty_raw = [line.strip() for line in raw_lines if line.strip()]
    first_raw = non_empty_raw[0] if non_empty_raw else ''
    has_emoji = bool(first_raw) and ord(first_raw[0]) > 127
    has_bold = '<b>' in first_raw and '</b>' in first_raw
    if not (has_emoji and has_bold):
        warnings.append(
            f'network alert line 1 should start with an emoji and bold plain problem ({anchor})'
        )
    if any(line.lstrip().startswith('•') for line in plain.splitlines()):
        warnings.append(
            f'network alert uses a "•" bullet; use short plain lines instead ({anchor})'
        )
    last_raw = non_empty_raw[-1] if non_empty_raw else ''
    if not (last_raw.startswith('<i>') and last_raw.endswith('</i>')):
        warnings.append(
            f'network alert should end with an italic IDs/time line (e.g. <i>Checked Thu 12:36 · inc-…</i>) ({anchor})'
        )
    seen_terms = set()
    for match in NETWORK_ALERT_INTERNAL_TERMS.finditer(plain):
        term = match.group(0)
        key = term.lower()
        if key not in seen_terms:
            seen_terms.add(key)
            warnings.append(
                f'network alert contains internal term "{term}"; use its plain name instead ({anchor})'
            )
    return warnings


def tidy_owner_text(text: str) -> tuple[str, list[str]]:
    """Apply the Telegram text standard to an agent's words before they are escaped or rendered (#635).

    Only whitespace changes: trailing spaces and runs of blank lines. No line is ever deleted, because a word
    such as Delivered or Received can be a real order or payment state ("<b>Received.</b>\n¥1,240 ..."); a
    filler-only line or message is only named in the warnings. Text with a code block is left whole. Returns
    the text and the style warnings (STYLE_HINTS keys) for the agent."""
    if '<pre' not in text and '```' not in text:
        text = re.sub(r'\n{3,}', '\n\n', '\n'.join(line.rstrip() for line in text.split('\n'))).strip()
    return text, style_warnings(text)

HANDOVER_MEDIA_INBOX = pathlib.Path('/var/lib/om/admin/telegram-inbox')
PHOTO_MEDIA_MAX_BYTES = 10 * 1024 * 1024
HANDOVER_MEDIA_MAX_BYTES = 20_000_000
HANDOVER_MEDIA_EXTS = frozenset({
    '.jpg', '.jpeg', '.png', '.webp', '.gif', '.pdf', '.txt', '.md', '.json', '.csv', '.log', '.yaml', '.yml'})
PHOTO_MEDIA_EXTS = frozenset({'.jpg', '.jpeg', '.png', '.webp', '.gif'})
HANDOVER_MEDIA_MIMES = frozenset({
    'image/jpeg', 'image/png', 'image/webp', 'image/gif', 'application/pdf',
    'text/plain', 'text/markdown', 'application/json', 'text/csv', 'text/yaml', 'application/x-yaml'})
VOICE_MEDIA_EXTS = frozenset({'.ogg', '.oga', '.opus', '.mp3', '.m4a', '.wav'})
VOICE_MEDIA_MIMES = frozenset({
    'audio/ogg', 'audio/opus', 'audio/mpeg', 'audio/mp4', 'audio/wav', 'audio/x-wav', 'audio/webm'})
VOICE_TRANSCRIPT_MAX = 2000
GENERIC_MEDIA_KINDS = frozenset({'document', 'video', 'video_note', 'audio', 'sticker', 'animation'})
ALL_MEDIA_KINDS = frozenset({'photo', 'voice'}) | GENERIC_MEDIA_KINDS
_MEDIA_FILENAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._ +-]{0,127}\Z')
DOCUMENT_FILENAME_MAX = 128
_SAFE_DOCUMENT_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z')
_DOCUMENT_MIME = re.compile(r'[A-Za-z0-9][A-Za-z0-9.+-]{0,63}/[A-Za-z0-9][A-Za-z0-9.+_-]{0,127}\Z')


def valid_document_name(name) -> bool:
    """Whether name is a shell- and path-safe ASCII basename for a stored Telegram document (#681)."""
    return (isinstance(name, str) and '/' not in name and '\\' not in name and '..' not in name
            and not name.endswith('.') and _SAFE_DOCUMENT_NAME.fullmatch(name) is not None)


def sanitize_document_name(raw_name, *, fallback='document') -> str:
    """Return a shell- and path-safe ASCII basename for an untrusted Telegram document (#681)."""
    if not isinstance(raw_name, str):
        return fallback
    segment = re.split(r'[/\\]', raw_name)[-1]
    if segment in ('', '.', '..'):
        return fallback
    cleaned = re.sub(r'[^A-Za-z0-9._-]+', '_', segment)
    cleaned = re.sub(r'\.{2,}', '.', cleaned)
    cleaned = re.sub(r'_+', '_', cleaned)
    if '.' in cleaned:
        stem, _, ext = cleaned.rpartition('.')
        ext = ext.strip('._-')
        stem = stem.strip('._-')
        if not stem and ext:
            stem = fallback
        if stem and ext:
            if len(ext) <= 32 and len(stem) + 1 + len(ext) > DOCUMENT_FILENAME_MAX:
                stem = stem[:DOCUMENT_FILENAME_MAX - 1 - len(ext)].rstrip('._-') or fallback
            name = f'{stem}.{ext}'
        else:
            name = stem or ext
    else:
        name = cleaned.strip('._-')
    name = name[:DOCUMENT_FILENAME_MAX].strip('._-')
    return name if valid_document_name(name) else fallback


def sanitize_document_mime(raw_mime) -> str:
    """Return a bounded syntax-checked MIME string without trusting it, defaulting to application/octet-stream."""
    if isinstance(raw_mime, str):
        token = raw_mime.split(';', 1)[0].strip().lower()
        if _DOCUMENT_MIME.fullmatch(token):
            return token
    return 'application/octet-stream'


def _single_line_post_field(value, limit: int, label: str) -> str:
    if not isinstance(value, str):
        raise Refused(f'{label} must be a non-empty single-line string.')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise Refused(f'{label} must be a single line without control characters.')
    cleaned = ' '.join(value.split())
    if not cleaned or len(cleaned) > limit:
        raise Refused(f'{label} must be 1..{limit} characters.')
    return cleaned


def validate_plan_so_far_post(raw, *, check_secrets: bool = True) -> dict:
    """Validate structured Plan so far post metadata passed by the poster (never parsed from text_html)."""
    if not isinstance(raw, dict):
        raise Refused('Plan so far post metadata must be a JSON object.')
    if set(raw) != {'kind', 'analyst', 'tldr', 'evidence_path'}:
        raise Refused('Plan so far post metadata requires exact keys: kind, analyst, tldr, evidence_path.')
    if raw.get('kind') != 'plan_so_far':
        raise Refused('Unsupported post kind; expected plan_so_far.')
    analyst = _single_line_post_field(raw.get('analyst'), POST_ANALYST_MAX, 'Post analyst')
    tldr = _single_line_post_field(raw.get('tldr'), POST_TLDR_MAX, 'Post TL;DR')
    ev_path = raw.get('evidence_path')
    if (not isinstance(ev_path, str) or not ev_path or len(ev_path) > POST_PATH_MAX
            or not POST_EVIDENCE_PATH.fullmatch(ev_path)
            or any(seg in ('.', '..') for seg in ev_path.split('/'))):
        raise Refused('Post evidence_path must be a relative .md path under ~/evidence (no .. or leading /).')
    if check_secrets:
        from om_redact import credential_literals
        for field_val in (analyst, tldr, ev_path):
            if credential_literals(field_val):
                raise Refused('Plan so far post metadata contains secret-shaped material.')
    return {'kind': 'plan_so_far', 'analyst': analyst, 'tldr': tldr, 'evidence_path': ev_path}


def _valid_stored_post_row(row, *, now: float | None = None) -> dict | None:
    if not isinstance(row, dict):
        return None
    ident = row.get('id')
    if not isinstance(ident, str) or not RESULT_ID.fullmatch(ident):
        return None
    recorded_at = row.get('recorded_at')
    if type(recorded_at) is not int or recorded_at < _MIN_POST_EPOCH:
        return None
    if now is not None and recorded_at > now:
        return None
    try:
        meta = validate_plan_so_far_post(
            {k: row.get(k) for k in ('kind', 'analyst', 'tldr', 'evidence_path')},
            check_secrets=False,
        )
    except Refused:
        return None
    return {'id': ident, **meta, 'recorded_at': recorded_at}


def validate_result_receipt(ident, state, message_id=None) -> tuple[str, str, int | None]:
    """Validate a relay result-receipt payload (FA-12 / A5)."""
    if (not isinstance(ident, str) or not RESULT_ID.fullmatch(ident)
            or state not in RESULT_STATES
            or (message_id is not None and type(message_id) is not int)):
        raise Refused('Invalid work result receipt.')
    return ident, state, message_id


def pending_result_item(row, render_message) -> dict | None:
    """Build one pending-results wire item from a recorded message row (FA-12 / FF-3)."""
    if not isinstance(row, dict) or not row.get('result') or row.get('result_receipt'):
        return None
    ident = row.get('id')
    if not isinstance(ident, str) or not RESULT_ID.fullmatch(ident):
        return None
    item = {
        'id': ident,
        'dedupe_key': row.get('dedupe_key') or ('work:' + ident + ':result'),
        'text_html': render_message(row),
    }
    reply_to = row.get('reply_to')
    if reply_to is None:
        reply_to = (row.get('source') or {}).get('message_id')
    if type(reply_to) is int:
        item['reply_to'] = reply_to
    ack_msg = row.get('ack_message')
    if type(ack_msg) is int:
        item['ack_message'] = ack_msg
    if row.get('chat') is True and type(item.get('reply_to')) is int:
        item['chat'] = True
        if row.get('interim') is True:
            item['interim'] = True
    return item


def collect_pending_results(rows, render_message) -> list[dict]:
    """Collect all undelivered result items from an iterable of message rows (FA-12).

    A holding line is dropped once its answer is recorded: the answer replaces it, never follows it (#635)."""
    rows = list(rows)
    answered = {row.get('id') for row in rows if isinstance(row, dict) and row.get('interim') is not True}
    # A posted holding line's bubble, from its receipt, so the answer can replace it after a relay restart.
    holds = {row.get('answer_id'): (row.get('result_receipt') or {}).get('message_id') for row in rows
             if isinstance(row, dict) and row.get('interim') is True and isinstance(row.get('result_receipt'), dict)}
    items = []
    for row in rows:
        if isinstance(row, dict) and row.get('interim') is True and row.get('answer_id') in answered:
            continue
        item = pending_result_item(row, render_message)
        if item is not None:
            if item.get('chat') is True and 'interim' not in item and type(holds.get(item['id'])) is int:
                item['hold_message'] = holds[item['id']]
            items.append(item)
    return items


def _is_legacy_result_row(row: dict, ident: str) -> bool:
    """Whether a stored result row is positively recognized as a pre-wire_format=2 row."""
    return (
        isinstance(row, dict)
        and 'wire_format' not in row
        and row.get('result') is True
        and row.get('id') == ident
        and isinstance(row.get('text_html'), str)
        and type(row.get('recorded_at')) is int
        and set(row) <= _LEGACY_RESULT_KEYS
    )


class ResultStore:
    """Lightweight standalone JSON store for fast-Telegram 30s result pickup and one-bubble tracking."""

    def __init__(self, root=RESULTS_ROOT):
        self.root = pathlib.Path(root)

    def _path(self, ident: str) -> pathlib.Path:
        if not isinstance(ident, str) or not RESULT_ID.fullmatch(ident):
            raise Refused('Invalid work result identifier.')
        return self.root / (ident + '.json')

    def _lock_path(self, ident: str) -> str:
        self.root.mkdir(mode=0o750, parents=True, exist_ok=True)
        return str(self.root / (ident + '.lock'))

    def _read(self, path: pathlib.Path) -> dict | None:
        try:
            raw = path.read_text(encoding='utf-8')
        except FileNotFoundError:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def record(self, ident: str, text_html: str, *, reply_to: int | None = None,
               ack_message: int | None = None, dedupe_key: str | None = None, chat: bool = False,
               post: dict | None = None, follow_up_owed: bool = False, validate_new=None,
               legacy_text_html: str | None = None) -> dict:
        """Record a pending result for 30s relay pickup and optional FF-3 one-bubble editing."""
        import om_core as c
        path = self._path(ident)
        if ident.endswith(HOLD_SUFFIX):
            raise Refused('A result identifier may not end in .hold; that name is the holding line.')
        if not isinstance(text_html, str) or not text_html.strip():
            raise Refused('Result text must be non-empty HTML.')
        if reply_to is not None and type(reply_to) is not int:
            raise Refused('reply_to must be an integer message ID.')
        if follow_up_owed and (reply_to is None or reply_to <= 0):
            raise Refused('An owed follow-up needs the original Telegram message ID (--reply-to).')
        if ack_message is not None and type(ack_message) is not int:
            raise Refused('ack_message must be an integer message ID.')
        validated_post = validate_plan_so_far_post(post) if post is not None else None
        if validated_post is not None and not chat:
            raise Refused('Plan so far post metadata requires --chat.')
        with c.lock(self._lock_path(ident)):
            existing = self._read(path)
            if existing and existing.get('result'):
                stored_html = existing.get('text_html')
                if stored_html == text_html or (
                    _is_legacy_result_row(existing, ident)
                    and legacy_text_html is not None
                    and stored_html == legacy_text_html
                ):
                    if (existing.get('follow_up_owed') is True) != follow_up_owed:
                        raise Refused('Reuse the original --follow-up-owed choice on retry. Use a new ID for a new reply.')
                    if validated_post is not None:
                        self.record_plan_so_far_post(
                            ident, validated_post, recorded_at=int(existing.get('recorded_at') or time.time()),
                        )
                    # The relay may already have sent part of the result using these delivery fields.
                    return existing
                # One ID is one message: a retry repeats its text; new text would never reach j3w1 (#635).
                state = 'already sent' if existing.get('result_receipt') else 'waiting to send'
                raise Refused(f'Result {ident} already holds different text ({state}); nothing was changed.\n'
                              f'fix: record the new text under a new ID such as {ident[:60]}-2, '
                              'or rerun with the same text to retry.')
            if validate_new is not None:
                validate_new()
            now_s = int(time.time())
            row = {
                'id': ident,
                'dedupe_key': dedupe_key or ('work:' + ident + ':result'),
                'text_html': text_html,
                'result': True,
                'recorded_at': now_s,
                'wire_format': RESULT_WIRE_FORMAT,
                **({'reply_to': reply_to, 'thread_order_ns': time.time_ns()} if reply_to is not None else {}),
                **({'ack_message': ack_message} if ack_message is not None else {}),
                **({'chat': True} if chat else {}),
                **({'follow_up_owed': True} if follow_up_owed else {}),
            }
            st.write_atomic(path, (json.dumps(row, sort_keys=True) + '\n').encode('utf-8'), mode=0o640)
        if validated_post is not None:
            self.record_plan_so_far_post(ident, validated_post, recorded_at=now_s)
        return row

    def record_plan_so_far_post(self, ident: str, post: dict, *, recorded_at: int) -> dict:
        """Append one validated Plan so far post row to the bounded rolling list (newest first, deduped by id)."""
        import om_core as c
        if not isinstance(ident, str) or not RESULT_ID.fullmatch(ident):
            raise Refused('Invalid work result identifier.')
        if type(recorded_at) is not int or recorded_at < _MIN_POST_EPOCH:
            raise Refused('Invalid Plan so far post timestamp.')
        meta = validate_plan_so_far_post(post)
        entry = {'id': ident, **meta, 'recorded_at': recorded_at}
        posts_path = self.root / PLAN_SO_FAR_POSTS_FILE
        with c.lock(self._lock_path('_plan_so_far_posts')):
            existing = []
            try:
                raw = json.loads(posts_path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                raw = []
            if isinstance(raw, list):
                for item in raw:
                    valid = _valid_stored_post_row(item)
                    if valid is not None and valid['id'] != ident:
                        existing.append(valid)
            merged = [entry, *existing]
            merged.sort(key=lambda item: item['recorded_at'], reverse=True)
            del merged[PLAN_SO_FAR_POSTS_LIMIT:]
            st.write_atomic(posts_path, (json.dumps(merged, sort_keys=True) + '\n').encode('utf-8'), mode=0o640)
        return entry

    def plan_so_far_posts(self, *, now: float | None = None, limit: int = PLAN_SO_FAR_POSTS_LIMIT) -> list[dict]:
        """Read validated recent Plan so far posts newest-first; fail closed to [] on missing or corrupt store."""
        posts_path = self.root / PLAN_SO_FAR_POSTS_FILE
        try:
            raw = json.loads(posts_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return []
        if not isinstance(raw, list):
            return []
        out = []
        seen = set()
        cap = max(0, min(int(limit), PLAN_SO_FAR_POSTS_LIMIT))
        for item in raw:
            valid = _valid_stored_post_row(item, now=now)
            if valid is None or valid['id'] in seen:
                continue
            seen.add(valid['id'])
            out.append(valid)
        out.sort(key=lambda item: item['recorded_at'], reverse=True)
        return out[:cap]

    def record_hold(self, ident: str, text_html: str, *, reply_to: int, validate_new=None) -> dict:
        """Record the one holding line for chat answer ident (#635). It never replaces an earlier holding line and
        is never recorded after the answer: the relay posts it after CHAT_HOLD_AFTER seconds, and the answer
        then edits that bubble in place."""
        import om_core as c
        hold = ident + HOLD_SUFFIX
        path = self._path(hold)
        if not isinstance(text_html, str) or not text_html.strip() or type(reply_to) is not int:
            raise Refused('A holding line needs text and the Telegram message it answers.')
        key = 'work:' + ident + ':hold'
        with c.lock(self._lock_path(ident)):
            if self._read(self._path(ident)) is not None:
                return {'ok': True, 'recorded': False, 'id': hold, 'dedupe_key': key, 'reason': 'answered'}
            with c.lock(self._lock_path(hold)):
                if self._read(path) is not None:
                    return {'ok': True, 'recorded': False, 'id': hold, 'dedupe_key': key, 'reason': 'one_line_only'}
                if validate_new is not None:
                    validate_new()
                row = {'id': hold, 'answer_id': ident, 'dedupe_key': key, 'text_html': text_html, 'result': True,
                       'interim': True, 'chat': True, 'reply_to': reply_to, 'recorded_at': int(time.time()),
                       'wire_format': RESULT_WIRE_FORMAT}
                st.write_atomic(path, (json.dumps(row, sort_keys=True) + '\n').encode('utf-8'), mode=0o640)
        return {'ok': True, 'recorded': True, 'id': hold, 'dedupe_key': key}

    def get(self, ident: str) -> dict | None:
        return self._read(self._path(ident))

    def overdue_follow_ups(self, now: float) -> dict[str, int]:
        """Return overdue result IDs and their original Telegram threads, using confirmed sends to clear debt."""
        marks = []
        sent = {}
        try:
            paths = list(self.root.iterdir())
        except FileNotFoundError:
            return {}
        for path in paths:
            if (path.suffix != '.json' or path.name == PLAN_SO_FAR_POSTS_FILE
                    or not RESULT_ID.fullmatch(path.stem)):
                continue
            try:
                row = st.read_json(path, strict=True)
            except FileNotFoundError:
                continue
            if not isinstance(row, dict) or row.get('id') != path.stem or row.get('result') is not True:
                raise ValueError(f'Unreadable Telegram result record {path.name}')
            marked = 'follow_up_owed' in row
            if marked and (row['follow_up_owed'] is not True or row.get('interim') is True):
                raise ValueError(f'Unreadable owed follow-up marker in {path.name}')
            if row.get('interim') is True:
                continue
            fine_order = row.get('thread_order_ns', 0)
            if (marked or 'thread_order_ns' in row) and (type(fine_order) is not int or fine_order <= 0):
                raise ValueError(f'Unreadable Telegram result order in {path.name}')
            thread, at = row.get('reply_to'), row.get('recorded_at')
            if type(thread) is not int or thread <= 0 or type(at) is not int or at <= 0:
                if marked:
                    raise ValueError(f'Unreadable owed follow-up fields in {path.name}')
                continue
            order = (at, fine_order, path.stem)
            if marked:
                marks.append((thread, order))
            else:
                receipt = row.get('result_receipt')
                if (isinstance(receipt, dict) and receipt.get('state') == 'sent'
                        and receipt.get('delivered_reply_to') == thread
                        and (thread not in sent or order > sent[thread])):
                    sent[thread] = order
        first_owed = {}
        for thread, order in marks:
            if (thread not in sent or order > sent[thread]) and (thread not in first_owed or order < first_owed[thread]):
                first_owed[thread] = order
        return {order[2]: thread for thread, order in first_owed.items() if order[0] + FOLLOW_UP_SECONDS <= now}

    def pending(self) -> list[dict]:
        """Return all undelivered results in wire format for relay pickup (FA-12)."""
        if not self.root.is_dir():
            return []
        rows = []
        for entry in sorted(self.root.iterdir()):
            if entry.suffix == '.json' and entry.is_file():
                row = self._read(entry)
                if row is not None:
                    rows.append(row)
        return collect_pending_results(rows, lambda r: r['text_html'])

    def director_result(self, message_id) -> str | None:
        """The result ID of the Director chat answer OS sent as Telegram message message_id, or None (#635).

        Only a chat answer is a Director result (work.result refuses --chat from any other role). A holding line
        names its answer, which replaces it in the same bubble."""
        if type(message_id) is not int or message_id <= 0 or not self.root.is_dir():
            return None
        for entry in sorted(self.root.iterdir()):
            if entry.suffix != '.json' or not entry.is_file():
                continue
            row = self._read(entry)
            receipt = row.get('result_receipt') if isinstance(row, dict) else None
            if (not isinstance(receipt, dict) or row.get('chat') is not True or row.get('result') is not True
                    or type(receipt.get('message_id')) is not int or receipt['message_id'] != message_id):
                continue
            ident = row.get('answer_id') if row.get('interim') is True else row.get('id')
            if isinstance(ident, str) and RESULT_ID.fullmatch(ident) and not ident.endswith(HOLD_SUFFIX):
                return ident
        return None

    def acknowledge(self, ident: str, state: str, *, message_id: int | None = None,
                    delivered_reply_to: int | None = None) -> dict:
        """Record a relay delivery receipt idempotently (FA-12 / A5)."""
        import om_core as c
        ident, state, message_id = validate_result_receipt(ident, state, message_id)
        path = self._path(ident)
        with c.lock(self._lock_path(ident)):
            row = self._read(path)
            if not row or not row.get('result'):
                raise Refused('No work result to acknowledge yet.')
            if delivered_reply_to is not None and (state != 'sent' or type(delivered_reply_to) is not int
                    or delivered_reply_to <= 0 or delivered_reply_to != row.get('reply_to')):
                raise Refused('Thread proof must name the recorded reply target of a sent result.')
            if row.get('result_receipt'):
                return {'ok': True, 'recorded': False}
            receipt = {'state': state, **({'message_id': message_id} if message_id is not None else {})}
            if delivered_reply_to is not None:
                receipt['delivered_reply_to'] = delivered_reply_to
            row['result_receipt'] = receipt
            if message_id is not None:
                row['result_message'] = message_id
            st.write_atomic(path, (json.dumps(row, sort_keys=True) + '\n').encode('utf-8'), mode=0o640)
            return {'ok': True, 'recorded': True}


def validate_handover_media(meta, fds):
    """Validate root-admission media metadata and sealed memfd bytes (FA-13 / #681)."""
    if len(fds) != 1 or not isinstance(meta, dict):
        raise Refused('Media handover requires one sealed file and bounded metadata.')
    if set(meta) != {'kind', 'filename', 'mime_type', 'size', 'sha256'}:
        raise Refused('Media handover metadata is malformed.')
    kind, name, mime, size, digest = (
        meta['kind'], meta['filename'], meta['mime_type'], meta['size'], meta['sha256'])
    if kind not in ALL_MEDIA_KINDS:
        raise Refused('Media handover only accepts supported Telegram media files.')
    is_generic = kind in GENERIC_MEDIA_KINDS
    is_voice = kind == 'voice'
    limit = HANDOVER_MEDIA_MAX_BYTES if (is_generic or is_voice) else PHOTO_MEDIA_MAX_BYTES
    if type(size) is not int or not 0 < size <= limit:
        raise Refused('Media handover file exceeds the 20 MB limit.' if (is_generic or is_voice)
                      else 'Media handover file exceeds the 10 MiB limit.')
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise Refused('Media handover digest is malformed.')
    if is_generic:
        if not isinstance(mime, str) or not _DOCUMENT_MIME.fullmatch(mime):
            raise Refused('Media handover MIME type is malformed.')
        if not valid_document_name(name):
            raise Refused('Media handover filename is not allowed.')
        ext = pathlib.Path(name).suffix.lower()
    elif is_voice:
        if not isinstance(mime, str) or mime not in VOICE_MEDIA_MIMES:
            raise Refused('Media handover MIME type is not allowed.')
        if (not isinstance(name, str) or '/' in name or '\\' in name or '..' in name
                or not _MEDIA_FILENAME.fullmatch(name)):
            raise Refused('Media handover filename is not allowed.')
        ext = pathlib.Path(name).suffix.lower()
        if ext not in VOICE_MEDIA_EXTS:
            raise Refused('Media handover file extension is not allowed.')
    else:
        if not isinstance(mime, str) or mime not in HANDOVER_MEDIA_MIMES:
            raise Refused('Media handover MIME type is not allowed.')
        if (not isinstance(name, str) or '/' in name or '\\' in name or '..' in name
                or not _MEDIA_FILENAME.fullmatch(name)):
            raise Refused('Media handover filename is not allowed.')
        ext = pathlib.Path(name).suffix.lower()
        if ext not in HANDOVER_MEDIA_EXTS:
            raise Refused('Media handover file extension is not allowed.')
    from om_telegram_relay import _Bad, sealed_bytes
    try:
        data = sealed_bytes(fds[0], size, limit)
    except _Bad as error:
        raise Refused(str(error)) from None
    if hashlib.sha256(data).hexdigest() != digest:
        raise Refused('Media handover bytes do not match their digest.')
    return ext, digest, data


_validate_handover_media = validate_handover_media


def _open_media_inbox(inbox, *, top=pathlib.Path('/')):
    """Open the fixed tmpfiles media inbox without following symlinks on any component (R1/R2/N2)."""
    import om_core as c
    folder, anchor = pathlib.Path(inbox), pathlib.Path(top)
    if ('..' in folder.parts or '..' in anchor.parts
            or not folder.is_absolute() or not anchor.is_absolute()
            or (folder != anchor and anchor not in folder.parents)):
        raise Refused('Media handover inbox path is untrusted.')
    is_root = os.geteuid() == 0
    expected_gid = c.uidgid()[1] if is_root else None
    path_flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(anchor, path_flags)
    except OSError:
        raise Refused('Media handover inbox is unavailable or untrusted.') from None
    try:
        parts = folder.relative_to(anchor).parts
        for part in (None, *parts):
            if part is not None:
                try:
                    nxt = os.open(part, path_flags, dir_fd=fd)
                except OSError:
                    raise Refused('Media handover inbox is unavailable or untrusted.') from None
                os.close(fd)
                fd = nxt
            info = os.fstat(fd)
            if not stat.S_ISDIR(info.st_mode):
                raise Refused('Media handover inbox is unavailable or untrusted.')
            if is_root and (info.st_uid != 0 or info.st_mode & 0o022):
                raise Refused('Media handover inbox is unavailable or untrusted.')
        try:
            dfd = os.open('.', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        except OSError:
            raise Refused('Media handover inbox is unavailable or untrusted.') from None
    finally:
        os.close(fd)
    try:
        info = os.fstat(dfd)
        if not stat.S_ISDIR(info.st_mode):
            raise Refused('Media handover inbox is unavailable or untrusted.')
        if is_root:
            if info.st_uid != 0 or info.st_gid != expected_gid or stat.S_IMODE(info.st_mode) != 0o2750:
                raise Refused('Media handover inbox ownership or mode is untrusted.')
        else:
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise Refused('Media handover inbox ownership or mode is untrusted.')
        return dfd, expected_gid
    except BaseException:
        os.close(dfd)
        raise


def _read_inbox_media(dfd, filename, expected_gid, *, sync=False, limit=HANDOVER_MEDIA_MAX_BYTES) -> bytes | None:
    fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=dfd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= limit:
            return None
        if expected_gid is not None:
            if info.st_uid != 0 or info.st_gid != expected_gid or stat.S_IMODE(info.st_mode) != 0o640:
                return None
        elif info.st_uid != os.geteuid() or info.st_mode & 0o022:
            return None
        with os.fdopen(fd, 'rb', closefd=False) as handle:
            data = handle.read(limit + 1)
        if sync:
            os.fsync(fd)
        return data if 0 < len(data) <= limit else None
    finally:
        os.close(fd)


def _reuse_existing_media(dfd, filename, digest, data, expected_gid, *, limit=HANDOVER_MEDIA_MAX_BYTES) -> bool:
    """Return True if an already-present regular inbox file matches digest and bytes (N1)."""
    try:
        return (_read_inbox_media(dfd, filename, expected_gid, limit=limit) == data
                and hashlib.sha256(data).hexdigest() == digest)
    except OSError:
        return False


def _handover_media_filename(update_id, ext, digest, *, filename=None) -> str:
    if filename is not None:
        if not valid_document_name(filename):
            raise Refused('Media handover filename is not allowed.')
        return f'tg-{update_id}-{digest[:12]}-{filename}'
    return f'tg-{update_id}-{digest[:12]}{ext}'


def _expected_handover_media_path(inbox, update_id, ext, digest, *, top=pathlib.Path('/'),
                                  filename=None) -> pathlib.Path:
    """Compute the deterministic inbox path for recovery without creating, updating, or deleting files."""
    folder = pathlib.Path(inbox)
    dfd, _ = _open_media_inbox(folder, top=top)
    os.close(dfd)
    return folder / _handover_media_filename(update_id, ext, digest, filename=filename)


def store_handover_media(inbox, update_id, ext, digest, data, *, top=pathlib.Path('/'),
                         filename=None, limit=None) -> pathlib.Path:
    """Write one 0640 group-readable media file into the root-owned setgid inbox without chown or path chmod (FA-13).

    On FileExistsError (e.g., retry of the same Telegram update), reuses the existing file only when
    it is a trusted regular file whose SHA-256 and bytes match ``digest`` and ``data`` (N1).
    """
    effective_limit = HANDOVER_MEDIA_MAX_BYTES if limit is None else limit
    if not 0 < len(data) <= effective_limit:
        raise Refused('Media handover file exceeds the allowed size limit.')
    folder = pathlib.Path(inbox)
    dfd, expected_gid = _open_media_inbox(folder, top=top)
    stored_name = _handover_media_filename(update_id, ext, digest, filename=filename)
    created = False
    try:
        try:
            fd = os.open(stored_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o640, dir_fd=dfd)
        except FileExistsError:
            if _reuse_existing_media(dfd, stored_name, digest, data, expected_gid, limit=effective_limit):
                return folder / stored_name
            raise Refused('Media handover file already exists.') from None
        except OSError:
            raise Refused('Media handover file could not be created.') from None
        created = True
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fchmod(fd, 0o640)
            os.fsync(fd)
            if expected_gid is not None and os.fstat(fd).st_gid != expected_gid:
                raise Refused('Media handover file did not inherit the owner group.')
        finally:
            os.close(fd)
    except BaseException:
        if created:
            with contextlib.suppress(OSError):
                os.unlink(stored_name, dir_fd=dfd)
        raise
    finally:
        os.close(dfd)
    return folder / stored_name


def cleanup_handover_media(path) -> bool:
    """Remove a settled handover media file if it still exists (FA-13)."""
    if not path:
        return False
    try:
        os.unlink(path)
        return True
    except OSError:
        return False


# ---------- Relocated Telegram & work-routing pure helpers (R3) ----------

TARGET_ROLE = {'director': 'director', 'lead': 'lead'}
_RECORD_ROLE = {target: record for record, target in TARGET_ROLE.items()}
ROLE_TARGETS = tuple(TARGET_ROLE.values())


def line(value, limit=240):
    from om_owner_requests import text
    value = text(value, limit)
    if any(ord(ch) < 32 or ord(ch) in (127, 0x2028, 0x2029) or 0x200b <= ord(ch) <= 0x200f
           or 0x202a <= ord(ch) <= 0x202e or 0x2066 <= ord(ch) <= 0x2069 for ch in value):
        raise Refused('Work records hold short nonsecret lines, never transcripts.')
    return value


def owner_words(value):
    """Validate without stripping: the protected source digest covers every byte, including whitespace."""
    from om_owner_requests import text
    text(value, 4096)
    if len(value) > 4096:
        raise Refused('The exact owner message is too long for an ordinary handover.')
    return value


def _bounded_summary(words: str, limit: int = 700) -> str:
    """Normalize a single-line bounded summary separately from exact owner words."""
    cleaned = ''.join(
        ' ' if (ord(ch) < 32 or ord(ch) in (127, 0x2028, 0x2029)
                or 0x200b <= ord(ch) <= 0x200f
                or 0x202a <= ord(ch) <= 0x202e
                or 0x2066 <= ord(ch) <= 0x2069)
        else ch
        for ch in words
    )
    compact = ' '.join(cleaned.split())[:limit].strip()
    return line(compact or 'Owner handover', limit)


REPLY_QUOTE_MAX = 400


def reply_quote_text(raw, limit: int = REPLY_QUOTE_MAX) -> str | None:
    """Return one bounded, single-line nonsecret quote of a replied-to bot message, or None."""
    from om_redact import credential_literals
    if not isinstance(raw, str) or not raw.strip() or credential_literals(raw):
        return None
    cleaned = ''.join(
        ' ' if (ord(ch) < 32 or ord(ch) in (127, 0x2028, 0x2029)
                or 0x200b <= ord(ch) <= 0x200f
                or 0x202a <= ord(ch) <= 0x202e
                or 0x2066 <= ord(ch) <= 0x2069)
        else ch
        for ch in raw
    )
    compact = ' '.join(cleaned.split())
    if not compact:
        return None
    if len(compact) > limit:
        compact = compact[:limit - 1].rstrip() + '…'
    if credential_literals(compact):
        return None
    return compact


def _validate_default_route(req, who, fds, *, media_allowed=False, result_for=None,
                            photo_stage=False) -> tuple[str, int | None]:
    """Validate an authenticated fresh default-Director request and its exact words/digest.

    Returns the exact words and the attested replied-to message id. Empty words require a sealed
    file on the legacy prefix route. Text may reply as the plain
    prefix action to an OS bot message (reply_bot=True, #658)
    or naming, as reply_result, the recorded Director result (result_for: Telegram message id -> result id)
    that its attested reply_to is (#635); its words stay required, and every other check is unchanged.
    """
    from om_telegram_relay import SERVED_BASE
    if not isinstance(who, dict) or who.get('kind') != 'relay':
        raise Refused('Default Telegram handover requires the authenticated relay.')
    has_media = photo_stage
    if not photo_stage and (fds or req.get('media') is not None):
        if not media_allowed:
            raise Refused('Default Telegram handover accepts plain text only.')
        validate_handover_media(req.get('media'), fds)  # Refused unless one sealed, allowed, digest-bound file.
        has_media = True
    if req.get('identity') != 'ok':
        raise Refused('Default Telegram handover requires an accepted bot identity.')
    uid, mid = req.get('update_id'), req.get('message_id')
    if not telegram_update_pair([uid, mid]) or uid >= SERVED_BASE:
        raise Refused('Default Telegram handover requires exact Telegram update and message IDs.')
    ingress = req.get('ingress')
    if not isinstance(ingress, dict) or ingress.get('ok') is not True:
        raise Refused('Default Telegram handover requires attested relay ingress.')
    msg = ingress.get('message')
    if not isinstance(msg, dict):
        raise Refused('Default Telegram handover requires an attested owner message.')
    if (type(msg.get('update_id')) is not int or type(msg.get('message_id')) is not int
            or msg['update_id'] != uid or msg['message_id'] != mid):
        raise Refused('Default Telegram handover source IDs do not match.')
    if msg.get('kind') != 'message' or msg.get('explanation_only') is True:
        raise Refused('Default Telegram handover accepts fresh owner messages only.')
    reply_to = msg.get('reply_to')
    if 'reply_bot' in req and req['reply_bot'] is not True:
        raise Refused('Default Telegram handover reply marker is invalid.')
    reply_bot = req.get('reply_bot') is True
    if reply_bot:
        if not media_allowed or has_media or type(reply_to) is not int or reply_to <= 0:
            raise Refused('Default Telegram handover replies only to a Telegram bot message.')
        if 'reply_result' in req:
            result = req['reply_result']
            if (result_for is None or not isinstance(result, str)
                    or not RESULT_ID.fullmatch(result) or result_for(reply_to) != result):
                raise Refused('Default Telegram handover replies only to a recorded Director result.')
    elif 'reply_result' in req:
        result = req['reply_result']
        if (not media_allowed or has_media or result_for is None or type(reply_to) is not int or reply_to <= 0
                or not isinstance(result, str) or not RESULT_ID.fullmatch(result) or result_for(reply_to) != result):
            raise Refused('Default Telegram handover replies only to a recorded Director result.')
    elif reply_to is not None and not (has_media and type(reply_to) is int and reply_to > 0):
        raise Refused('Default Telegram handover excludes replies.')
    if 'reply_quote' in req:
        quote = req['reply_quote']
        if (not media_allowed or type(reply_to) is not int or reply_to <= 0
                or not (photo_stage or (not has_media and (reply_bot or 'reply_result' in req)))
                or not isinstance(quote, str) or not 0 < len(quote) <= REPLY_QUOTE_MAX):
            raise Refused('Default Telegram handover reply quote is invalid.')
        if line(quote, REPLY_QUOTE_MAX) != quote:
            raise Refused('Default Telegram handover reply quote is invalid.')
    if 'reply_to' in req and req['reply_to'] != reply_to:
        raise Refused('Default Telegram handover reply does not match attested ingress.')
    if 'reply_owner' in req and (req['reply_owner'] is not True or not has_media):
        raise Refused('Default Telegram handover owner-reply marker is invalid.')
    if 'voice_transcript' in req:
        transcript = req['voice_transcript']
        if (not has_media or not isinstance(req.get('media'), dict) or req['media'].get('kind') != 'voice'
                or not isinstance(transcript, str) or not 0 < len(transcript.strip()) <= VOICE_TRANSCRIPT_MAX):
            raise Refused('Default Telegram handover voice transcript is invalid.')
        owner_words(transcript)
    if msg.get('forwarded') is not False or msg.get('via_bot') is not False:
        raise Refused('Default Telegram handover excludes forwarded or bot-supplied messages.')
    if 'delivery' in msg:
        raise Refused('Default Telegram handover excludes messages already in OM Hermes custody.')
    words = msg.get('owner_words')
    if words is None and has_media and 'owner_words' not in msg:
        words = ''                        # A caption-less photo; the digest below must attest empty words.
    if not isinstance(words, str) or not (words or has_media):
        raise Refused('Default Telegram handover requires exact owner words.')
    if words:
        owner_words(words)
    if req.get('owner_words') is not None and req.get('owner_words') != words:
        raise Refused('Default Telegram handover words do not match attested ingress.')
    if req.get('text') is not None and req.get('text') != words:
        raise Refused('Default Telegram handover words do not match attested ingress.')
    digest = msg.get('text_sha256')
    if not isinstance(digest, str) or digest != hashlib.sha256(words.encode()).hexdigest():
        raise Refused('Default Telegram handover words do not match their attested digest.')
    if words.lstrip().startswith('/'):
        raise Refused('Default Telegram handover excludes commands.')
    return words, reply_to


def telegram_update_pair(pair):
    return (isinstance(pair, list) and len(pair) == 2 and type(pair[0]) is int and type(pair[1]) is int
            and 0 <= pair[0] < 2**63 and 0 < pair[1] < 2**63)


PREFIX_ALIAS_ACTION = 'prefix-alias-v1'
PREFIX_ALIAS_PROJECTS = {'dir': None, 'dev': 'os'}


def retired_meta_alias(words):
    """Recognize the old alias only for recovery of persisted alias requests."""
    if isinstance(words, str) and re.match(r'^[ \t]*(?ai:meta):(?=[ \t\n]|\Z)', words):
        return 'alias', 'demo-app'
    return None


def prefix_addressee(words, registered=None, *, aliases=False):
    """A literal opening addressee; without a registry this is only a relay lookup candidate."""
    if not isinstance(words, str):
        return None
    if aliases and (match := re.match(r'^[ \t]*((?ai:dir|dev)):(?=[ \t\n]|\Z)', words)):
        return 'alias', PREFIX_ALIAS_PROJECTS[match[1].lower()]
    from om_orca_names import COORDINATOR_TAB_PREFIXES
    coord_words = '|'.join(re.escape(p.lower()) for p in COORDINATOR_TAB_PREFIXES)
    if coord_match := re.match(
            r'^[ \t]*(?i:to[ \t]+(?:the[ \t]+)?(?:' + coord_words + r')[ \t]+of[ \t]+)'
            r'(?:(?P<owner>[A-Za-z0-9_.-]+)/)?(?P<project>[a-z0-9][a-z0-9_.-]*)#(?P<issue>[1-9][0-9]*)[ \t]*:(?=[ \t\r\n]|\Z)',
            words):
        import om_core as c
        owner = coord_match['owner']
        if owner is not None and owner.lower() != c.OWNER.lower():
            return None
        project = coord_match['project']
        if registered is not None and project not in registered:
            return None
        return 'coordinator', f'{project}#{int(coord_match["issue"])}'
    match = re.match(r'^[ \t]*(?:(?i:(?:to|ask|tell)[ \t]+(?:the[ \t]+)?Director)(?![\w-]|\.\w)'
                     r'|(?i:(?:the[ \t]+)?Director)[ \t]*[:,]'
                     r'|(?:(?i:the)[ \t]+)?(?P<project>[a-z0-9][a-z0-9_.-]*)'
                     r'(?:[ \t]+(?i:lead)[ \t]*[:,]|:))', words)
    if not match:
        return None
    project = match['project']
    return (('lead', project) if registered is None or project in registered else None) if project else ('director', None)


def valid_alias_selection(selection, project):
    from om_roles_thin import RUN
    return (isinstance(selection, dict) and selection.keys() == {'v', 'project', 'run'}
            and type(selection['v']) is int and selection['v'] == 1
            and selection['project'] in (None, project)
            and isinstance(selection['run'], str) and RUN.fullmatch(selection['run']) is not None)


def prefix_reference(words):
    """Syntax only: opening issue/PR/task reference check."""
    return isinstance(words, str) and bool(re.match(
        r'^[ \t]*(?:T[1-9][0-9]*(?:\.[1-9][0-9]*)?|'
        r'(?:https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:issues|pull)/'
        r'|(?:[A-Za-z0-9_.-]+/)?[A-Za-z0-9_.-]+#|(?i:issue|pr|pull request)[ \t]*#?[ \t]*|#)'
        r'[1-9][0-9]*)(?![\w./-])', words))


def record_role(target_role):
    if target_role not in _RECORD_ROLE:
        raise Refused('That work target names no role record.')
    return _RECORD_ROLE[target_role]


def target_ref(target):
    from om_shared_fmt import WORK_NAME
    if not isinstance(target, dict) or target.get('role') not in ROLE_TARGETS + ('coordinator', 'unassigned'):
        raise Refused('No current exact role recipient is recorded.')
    out = {k: target.get(k) for k in ('role', 'project', 'run', 'terminal', 'worktree')}
    if out['role'] == 'director' and out['project'] != 'os':
        raise Refused('The Director role belongs to os.')
    if out['role'] == 'unassigned':
        if any(out[k] is not None for k in ('project', 'run', 'terminal', 'worktree')):
            raise Refused('An unassigned request has no invented native identity.')
        return out
    for k in ('run', 'terminal', 'worktree'):
        out[k] = line(out[k], 400)
    if (out['run'] is not None and not re.fullmatch(r'run_[A-Za-z0-9-]{1,96}', out['run'])) or not re.fullmatch(
            r'term_[A-Za-z0-9-]{1,96}', out['terminal']):
        raise Refused('The role recipient has no exact native Run and terminal.')
    if not pathlib.PurePosixPath(out['worktree']).is_absolute():
        raise Refused('The role worktree must be absolute.')
    if out['project'] is not None and (not isinstance(out['project'], str) or not WORK_NAME.fullmatch(out['project'])):
        raise Refused('Invalid project name.')
    return out


# ---------- Direct root -> Run handover & relay.work endpoint (R3) ----------

class _RoleRecordUnavailable(RuntimeError):
    """The canonical role record could not be read or validated."""


def _target_role_run(admin, role: str, project: str | None = None) -> tuple[str | None, str]:
    """Resolve the active Run ID for a target fixed role ('director' or 'lead').

    Returns (None, project) only after a real successful read confirms the role record is absent or
    inactive. Raises _RoleRecordUnavailable when the role record is unreadable, locked, corrupt or
    in an unknown state.
    """
    import om_roles_thin as roles_mod
    from om_peer import Refusal
    try:
        row = roles_mod.read_role(admin.store, role, project, strict=True)
    except (OSError, ValueError, st.StoreError, TypeError, AttributeError, Refusal) as error:
        raise _RoleRecordUnavailable(f'Could not read {role} role record: {type(error).__name__}') from None
    if row is None:
        return None, (project or 'os')
    if not isinstance(row, dict):
        raise _RoleRecordUnavailable(f'Role record for {role} is malformed.')
    state = row.get('state')
    if state not in roles_mod.STATES:
        raise _RoleRecordUnavailable(f'Role record for {role} has invalid state.')
    if state == 'running':
        run_id = row.get('run')
        if isinstance(run_id, str) and run_id.strip():
            return run_id, (project or 'os')
        raise _RoleRecordUnavailable(f'Running {role} role record is missing a valid Run ID.')
    if state == 'unknown':
        raise _RoleRecordUnavailable(f'Role record for {role} is in unknown state.')
    return None, (project or 'os')


def _target_coordinator_run(native, project: str, issue: int) -> tuple[str | None, str | None]:
    """Resolve and verify the active Orca coordinator Run for one open Pod objective of ``project#issue``.

    Returns ``(run_id, None)`` when exactly one open objective for ``project#issue`` has a bound Run
    whose recorded Orca coordinator is connected now; otherwise ``(None, reason)``.
    """
    import om_core as c
    import om_pod_reads
    from om_admin_fam_pod import run_coordinator

    repo = f'{c.OWNER}/{project}'
    try:
        rows = native.pod_objectives()
        listed = om_pod_reads.listed(rows, repo)
    except om_pod_reads.Problem as error:
        return None, str(error)
    prefix = f'issue-{issue}'
    matches = [
        row for row in listed
        if row.objective == prefix or row.objective.startswith(prefix + '-') or row.pr == issue
    ]
    if not matches:
        return None, f'no open Pod objective for {project}#{issue}'
    runs = set()
    for row in matches:
        if not row.run or not om_pod_reads.RUN.fullmatch(row.run):
            return None, f'objective {row.objective} has no bound Run'
        runs.add(row.run)
    if len(runs) > 1:
        return None, f'multiple open Pod objectives match {project}#{issue} on different Runs'
    run_id = next(iter(runs))
    handle, why = run_coordinator(native, run_id)
    if not handle:
        return None, why or f'Run {run_id} has no connected coordinator'
    return run_id, None


def _parked_director_mailbox(store, native):
    """Prove the protected parked role still owns an open local Orca Run."""
    import om_roles_thin as roles
    from om_admin_fam_pod import _reply_runtime

    row = roles.read_role(store, 'director', 'os', strict=True)
    place = roles.placement('director')
    if (row is None or row['state'] != 'parked' or row.get('pending') is not None
            or row.get('retire_close') is not None or row.get('host') != 'local'
            or any(row.get(key) != place[key] for key in ('project', 'worktree', 'branch'))
            or not roles.RUN.fullmatch(str(row.get('run')))
            or not roles.HANDLE.fullmatch(str(row.get('terminal')))
            or not isinstance(row.get('incarnation'), str) or not row['incarnation']
            or row.get('boot_id') != st.boot_id()):
        return None
    shown = native.orca('orchestration', 'run-show', '--id', row['run'], '--environment', 'local', timeout=5)
    runtime = _reply_runtime(shown)
    result = shown.get('result') if runtime and shown.get('ok') is True else None
    run = result.get('run') if isinstance(result, dict) else None
    ended = ('completed', 'cancelled', 'canceled', 'ended', 'failed', 'closed', 'retired')
    if (not isinstance(run, dict) or run.get('id') != row['run']
            or 'coordinator_handle' not in run or run['coordinator_handle'] not in (None, row['terminal'])
            or type(run.get('legacy')) not in (int, bool) or run['legacy'] != 0
            or type(run.get('consumer_generation')) is not int or run['consumer_generation'] < 0
            or any(str(run.get(key)).lower() in ended for key in ('state', 'status'))
            or any(run.get(key) for key in ('ended_at', 'endedAt', 'closed_at', 'closedAt', 'retired_at', 'retiredAt'))):
        return None
    return row, runtime


def _prefix_receipt_run(msg, *, subject, body, expected_run=None, mailbox=False):
    from om_admin_fam_pod import SERVICE_SENDERS

    if (not isinstance(msg, dict) or not isinstance(msg.get('id'), str) or not msg['id'].strip()
            or msg.get('from_handle') not in SERVICE_SENDERS or msg.get('subject') != subject or msg.get('body') != body):
        return None
    target = msg.get('to_handle')
    if not isinstance(target, str) or not target.startswith('run:') or not target[4:].strip():
        return None
    run = target[4:]
    if expected_run is not None and run != expected_run.removeprefix('run:'):
        return None
    if mailbox:
        if (not re.fullmatch(r'run_[0-9a-f]{12}', run) or not re.fullmatch(r'msg_[0-9a-f]{12}', msg['id'])
                or msg.get('run_id') != run):
            return None
        return run
    return run if msg.get('run_id') in (None, run) else None


def _recover_prefix_receipt(native, retry_request: str, *, subject: str, body: str,
                            expected_run: str | None = None, label: str = 'the Director',
                            mailbox_body: str | None = None, alt_body: str | None = None,
                            alt_media_path: str | None = None, fallback_prefix: str | None = None,
                            fallback_body: str | None = None, fallback_mailbox_body: str | None = None,
                            fallback_label: str = 'the Director') -> dict | None:
    """Read-only request-show receipt recovery for an already-attempted prefix send."""
    import html as _html
    from om_admin_fam_pod import _reply_runtime, clean
    if not isinstance(retry_request, str) or not retry_request:
        return None
    local = ('--environment', 'local') if (mailbox_body is not None or fallback_mailbox_body is not None) else ()
    shown = native.orca('orchestration', 'request-show', '--request', retry_request, *local)
    if not isinstance(shown, dict) or shown.get('ok') is not True:
        return None
    saved = shown.get('result')
    if (not isinstance(saved, dict)
            or saved.get('requestId') != retry_request
            or saved.get('method') != 'orchestration.send'
            or saved.get('state') != 'completed'):
        return None
    receipt = saved.get('receipt')
    msg = receipt.get('message') if isinstance(receipt, dict) else None
    actual_run = _prefix_receipt_run(msg, subject=subject, body=body, expected_run=expected_run)
    matched_media_path = None
    mailbox_only = False
    matched_label = label
    if actual_run is None and alt_body is not None:
        actual_run = _prefix_receipt_run(msg, subject=subject, body=alt_body, expected_run=expected_run)
        if actual_run is not None:
            matched_media_path = alt_media_path
    if actual_run is None and mailbox_body is not None and _reply_runtime(shown):
        actual_run = _prefix_receipt_run(
            msg, subject=subject, body=mailbox_body, expected_run=expected_run, mailbox=True)
        mailbox_only = actual_run is not None
    if (actual_run is None and fallback_prefix is not None and fallback_body is not None
            and isinstance(msg, dict) and isinstance(msg.get('body'), str)):
        first_line, sep, rest = msg['body'].partition('\n')
        if sep == '\n' and first_line.startswith(fallback_prefix) and first_line.endswith('.'):
            if rest == fallback_body:
                actual_run = _prefix_receipt_run(msg, subject=subject, body=msg['body'], expected_run=expected_run)
                if actual_run is not None:
                    matched_label = fallback_label
            elif fallback_mailbox_body is not None and rest == fallback_mailbox_body and _reply_runtime(shown):
                actual_run = _prefix_receipt_run(
                    msg, subject=subject, body=msg['body'], expected_run=expected_run, mailbox=True)
                if actual_run is not None:
                    matched_label = fallback_label
                    mailbox_only = True
    if actual_run is None:
        return None
    return {
        'ok': True,
        'delivered': True,
        'state': 'delivered',
        'run': actual_run,
        'target': matched_label,
        'message': clean(msg['id'], 64),
        **({'mailbox_only': True} if mailbox_only else {}),
        **({'media_path': matched_media_path} if matched_media_path else {}),
        'reply_html': f'<b>Handed your request to {_html.escape(matched_label)}.</b>\n- Work overview: <code>/os_work</code>.',
    }


def _direct_handover(admin, *, summary: str, words: str | None = None, project: str | None = None,
                     media_path: str | None = None, update_id: int | None = None,
                     message_id: int | None = None, retry_request: str | None = None,
                     prior_attempt: bool = False, prior_run: str | None = None,
                     prefix: bool = False, require_message_receipt: bool = False,
                     alias_route: bool = False, selection: dict | None = None,
                     reply_card: int | None = None, reply_result: str | None = None,
                     reply_bot: bool = False, reply_quote: str | None = None,
                     mailbox_time: str | None = None, literal_media: bool = False,
                     legacy_media_path: str | None = None,
                     voice_transcript: str | None = None) -> dict:
    """Route one verified owner handover directly to Director/Lead Run via thin root -> Run sender."""
    import html as _html
    import subprocess
    from om_admin_fam_pod import OUTAGE, _reply_runtime, Native, send_to_run
    from om_hermes_broker import ReadCleanupUnknown, Refusal as BrokerRefusal
    from om_peer import Refusal as PeerRefusal

    native_obs_errors = (
        PeerRefusal, BrokerRefusal, ReadCleanupUnknown, Refused,
        st.StoreError, OSError, subprocess.SubprocessError,
    )
    body_text = words or summary
    retired_recovery = prior_attempt and selection is not None and retired_meta_alias(body_text) is not None
    if retired_recovery:
        project = selection['project']
    # A reply to an OS bot message goes to the Director, whatever its words address (#635 / #658).
    addressee = (None if alias_route or reply_result or reply_bot or literal_media
                 else prefix_addressee(body_text, getattr(admin, 'registered', None)))
    coord_issue = None
    if addressee and addressee[0] == 'coordinator' and addressee[1]:
        coord_proj, coord_num = addressee[1].split('#', 1)
        role, target_proj, coord_issue = 'coordinator', coord_proj, int(coord_num)
        label = f'the {coord_proj}#{coord_issue} coordinator'
    elif addressee and addressee[0] == 'lead' and addressee[1]:
        role, target_proj, label = 'lead', addressee[1], f'the {addressee[1]} lead'
    elif project and (retired_recovery or project in (getattr(admin, 'registered', None) or ())):
        role, target_proj, label = 'lead', project, f'the {project} lead'
    else:
        role, target_proj, label = 'director', 'os', 'the Director'

    def _handover_body(path, *, for_role=None):
        effective_role = role if for_role is None else for_role
        if path and words == '':
            if voice_transcript:
                body = f'Voice transcript (local STT): {voice_transcript}\nAttached media (read-only inbox): {path}'
            else:
                body = f'Attached media (read-only inbox): {path}'   # A caption-less photo, document or voice note: the path alone.
        else:
            body = body_text
            if voice_transcript:
                body += f'\nVoice transcript (local STT): {voice_transcript}'
            if path:
                body += f'\nAttached media (read-only inbox): {path}'
        if path and type(reply_card) is int and reply_card > 0:
            body += f'\nreply to card {reply_card}'
        if isinstance(reply_quote, str) and reply_quote:
            body += f'\nQuoted: {reply_quote}'
        if isinstance(reply_result, str) and RESULT_ID.fullmatch(reply_result):
            body += f'\nreply to result {reply_result}'
        if effective_role == 'director' and type(message_id) is int and message_id > 0:
            body += ("\nIf this touches an open Analyst plan, forward j3w1's words to it first."
                     f"\nTelegram message ID: {message_id}. Answer in this chat with: "
                     f"omctl tasks result tg-{message_id} 'TEXT' --reply-to {message_id} --chat")
        return body

    full_body = _handover_body(media_path)
    legacy_body = (_handover_body(legacy_media_path)
                   if legacy_media_path and legacy_media_path != media_path else None)
    if retired_recovery and project is None:
        # The old alias could format its body for the lead before falling back to the Director.
        legacy_body = body_text
    subject = 'CE owner handover' + (f' (tg:{update_id})' if update_id is not None else '')
    mailbox_body = f'{full_body}\nTelegram sent {mailbox_time} China time.' if mailbox_time else None
    coord_fallback_prefix = (
        f'OS could not verify the named recipient ({target_proj}#{coord_issue} coordinator): '
        if role == 'coordinator' else None
    )
    coord_fallback_body = _handover_body(media_path, for_role='director') if role == 'coordinator' else None
    coord_fallback_mailbox = (
        f'{coord_fallback_body}\nTelegram sent {mailbox_time} China time.'
        if coord_fallback_body is not None and mailbox_time else None
    )
    if prior_attempt:
        if selection is not None:
            prior_run = selection['run']
            target_proj = selection['project'] or 'os'
            label = f'the {target_proj} lead' if selection['project'] else 'the Director'
        if retry_request:
            try:
                recovered = _recover_prefix_receipt(
                    Native(target_proj), retry_request, subject=subject, body=full_body,
                    expected_run=prior_run, label=label, mailbox_body=mailbox_body,
                    alt_body=legacy_body, alt_media_path=legacy_media_path,
                    fallback_prefix=coord_fallback_prefix, fallback_body=coord_fallback_body,
                    fallback_mailbox_body=coord_fallback_mailbox,
                )
            except native_obs_errors as error:
                return {
                    'ok': True,
                    'delivered': False,
                    'state': 'failed',
                    **({'run': prior_run} if prior_run else {}),
                    'target': label,
                    'reason': getattr(error, 'code', None) or 'orca_unavailable',
                    'detail': str(error) or 'Native receipt check interrupted; delivery is uncertain.',
                    'uncertain': True,
                    'reply_html': (
                        f'<b>Delivery to {_html.escape(label)} is unconfirmed.</b>\n'
                        '- Work overview: <code>/os_work</code>.'
                    ),
                }
            if recovered is not None:
                return recovered
        return {
            'ok': True,
            'delivered': False,
            'state': 'failed',
            **({'run': prior_run} if prior_run else {}),
            'target': label,
            'reason': 'delivery_unconfirmed',
            'detail': f'Earlier delivery attempt to {label} is not confirmed by native receipt; not resending.',
            'uncertain': True,
            'reply_html': (
                f'<b>Delivery to {_html.escape(label)} is unconfirmed.</b>\n'
                '- Work overview: <code>/os_work</code>.'
            ),
        }
    mailbox = native = None
    try:
        if role == 'coordinator':
            coord_native = Native(target_proj)
            try:
                run_id, coord_why = _target_coordinator_run(coord_native, target_proj, coord_issue)
            except (ValueError, *native_obs_errors) as error:
                run_id, coord_why = None, str(error) or type(error).__name__
            if run_id:
                native, native_proj = coord_native, target_proj
            else:
                clean_why = ' '.join(str(coord_why or '').split()).rstrip('.') or 'verification failed'
                fallback_note = f'{coord_fallback_prefix}{clean_why}.'
                run_id, native_proj = _target_role_run(admin, 'director', 'os')
                role, label = 'director', 'the Director'
                full_body = f'{fallback_note}\n{_handover_body(media_path)}'
                if mailbox_time:
                    mailbox_body = f'{full_body}\nTelegram sent {mailbox_time} China time.'
        else:
            run_id, native_proj = _target_role_run(admin, role, target_proj)
            if not run_id and role == 'lead':
                run_id, native_proj = _target_role_run(admin, 'director', 'os')
                role, label = 'director', 'the Director'
        if not run_id and mailbox_body is not None:
            native = Native(native_proj)
            mailbox = _parked_director_mailbox(admin.store, native)
            if mailbox is not None:
                run_id = mailbox[0]['run']
    except (_RoleRecordUnavailable, ValueError, *native_obs_errors) as error:
        return {
            'ok': True,
            'delivered': False,
            'state': 'failed',
            'target': label,
            'reason': 'role_record_unavailable',
            'detail': str(error),
            'uncertain': True,
            'attempted': False,
            'reply_html': (
                f'<b>Delivery to {_html.escape(label)} is currently unavailable.</b>\n'
                '- Could not read the role record; check <code>/os_work</code>.'
            ),
        }
    if alias_route:
        observed = {'v': 1, 'project': native_proj if role == 'lead' else None, 'run': run_id}
        if selection is not None and selection != observed:
            return {'ok': False, 'error': 'unavailable', 'reason': 'alias_selection_changed'}
        if selection is None and run_id:
            return {'ok': True, 'selection': observed}
        if selection is not None:
            prior_run = selection['run']
    if not run_id:
        return {
            'ok': True,
            'delivered': False,
            'state': 'failed',
            'target': label,
            'reason': 'role_not_running',
            'detail': f'{label} is not currently running.',
            'reply_html': (
                f'<b>Not delivered: {_html.escape(label)} is not currently running.</b>\n'
                '- Send again once the seat is running, or check <code>/os_work</code>.'
            ),
        }
    native = native if native is not None else Native(native_proj)
    try:
        if mailbox is None:
            outcome = send_to_run(
                native, run_id, subject, full_body, retry_request=retry_request,
                **({'require_message_receipt': True} if require_message_receipt else {}),
            )
        else:
            from om_roles_thin import RoleRecords

            record, runtime = mailbox

            def send_local(*args, write):
                # Orca reads a separate body starting with '--' as a flag.
                body_index = args.index('--body')
                sent = native.orca(*args[:body_index], f'--body={args[body_index + 1]}', *args[body_index + 2:],
                                   '--environment', 'local', write=write, timeout=5)
                if sent.get('ok') is True:
                    result = sent.get('result')
                    msg = result.get('message') if isinstance(result, dict) else None
                    if (_reply_runtime(sent) != runtime or not _prefix_receipt_run(
                            msg, subject=subject, body=mailbox_body, expected_run=run_id, mailbox=True)):
                        return {'ok': False, 'code': 'orca_contract',
                                'message': 'Orca did not prove the stored mailbox message.'}
                return sent

            # Recheck the role under the lock that publishes replacements and retirements.
            with st.admission_lock(admin.store):
                current = RoleRecords(admin.store).get_locked('director', strict=True)
                if current == record:
                    outcome = send_to_run(SimpleNamespace(orca=send_local), run_id, subject, mailbox_body,
                                          retry_request=retry_request, require_message_receipt=True)
                else:
                    outcome = {'state': 'failed', 'code': 'role_record_changed'}
    except native_obs_errors as error:
        if not prefix:
            raise
        return {
            'ok': True,
            'delivered': False,
            'state': 'failed',
            'run': run_id,
            'target': label,
            'reason': getattr(error, 'code', None) or 'orca_unavailable',
            'detail': str(error) or 'Native send interrupted after possible effect; delivery is uncertain.',
            'uncertain': True,
            'reply_html': (
                f'<b>Request delivery to {_html.escape(label)} is unconfirmed.</b>\n'
                '- Work overview: <code>/os_work</code>.'
            ),
        }
    if outcome.get('state') == 'verified':
        msg_id = outcome.get('message')
        if prefix and not (isinstance(msg_id, str) and msg_id.strip()):
            return {
                'ok': True,
                'delivered': False,
                'state': 'failed',
                'run': run_id,
                'target': label,
                'reason': 'missing_message_receipt',
                'detail': 'Orca returned no native message receipt; delivery is uncertain.',
                'uncertain': True,
                'reply_html': (
                    f'<b>Request delivery to {_html.escape(label)} is unconfirmed.</b>\n'
                    '- Work overview: <code>/os_work</code>.'
                ),
            }
        return {
            'ok': True,
            'delivered': True,
            'state': 'delivered',
            'run': run_id,
            'target': label,
            'message': msg_id,
            **({'mailbox_only': True} if mailbox is not None else {}),
            'reply_html': f'<b>Handed your request to {_html.escape(label)}.</b>\n- Work overview: <code>/os_work</code>.',
        }
    if outcome.get('code') == 'request_mismatch' and retry_request:
        try:
            recovered = _recover_prefix_receipt(
                native, retry_request, subject=subject, body=full_body,
                expected_run=prior_run or (run_id if mailbox or literal_media else None),
                label=label, mailbox_body=mailbox_body,
            )
        except native_obs_errors as error:
            if not prefix:
                raise
            recovered = None
        if recovered is not None:
            return recovered
        return {
            'ok': True,
            'delivered': False,
            'state': 'failed',
            'run': prior_run or run_id,
            'target': label,
            'reason': 'request_mismatch',
            'detail': outcome.get('detail') or 'Retry request already exists with different parameters; delivery is uncertain.',
            'uncertain': True,
            'reply_html': (
                f'<b>Request delivery to {_html.escape(label)} is unconfirmed.</b>\n'
                '- Work overview: <code>/os_work</code>.'
            ),
        }
    is_uncertain = (
        outcome.get('state') in ('uncertain', 'recover')
        or outcome.get('outage') is True
        or (prefix and outcome.get('code') == 'orca_contract')
        or (literal_media and outcome.get('code') in OUTAGE)
    )
    if literal_media and is_uncertain:
        reply_html = (f'<b>Request delivery to {_html.escape(label)} is unconfirmed.</b>\n'
                      '- Work overview: <code>/os_work</code>.')
    else:
        reply_html = (f'<b>Request delivery to {_html.escape(label)} failed.</b>\n'
                      f'- {_html.escape(str(outcome.get("detail") or "Send refused."))}\n'
                      '- Work overview: <code>/os_work</code>.')
    return {
        'ok': True,
        'delivered': False,
        'state': 'failed',
        'run': run_id,
        'target': label,
        'reason': outcome.get('code') or 'send_failed',
        'detail': outcome.get('detail'),
        **({'uncertain': True} if is_uncertain else {}),
        'reply_html': reply_html,
    }


def _relay_photo(admin, req, who, fds):
    """Store, verify or deliver one attested owner photo using the fixed inbox and Director route."""
    import om_core as c
    from om_admin_fam_pod import REQUEST_ID_SCOPE_SENDER, request_id

    required = {'v', 'op', 'action', 'photo_stage', 'identity', 'ingress', 'update_id', 'message_id'}
    stage = req['photo_stage']
    if stage == 'save':
        c.checked_keys(req, required | {'media'})
        ext, digest, data = validate_handover_media(req['media'], fds)
        if req['media']['kind'] != 'photo':
            raise Refused('Photo save requires a sealed photo.')
    elif stage in ('read', 'send'):
        c.checked_keys(req, required | {'saved_photo'},
                       {'prior_attempt', 'prior_run', 'reply_quote', 'reply_card'} if stage == 'send' else set())
        ref = req['saved_photo']
        if (fds or not isinstance(ref, dict) or set(ref) != {'ext', 'sha256'}
                or not isinstance(ref['ext'], str) or not isinstance(ref['sha256'], str)
                or not re.fullmatch(r'[0-9a-f]{64}', ref['sha256'])):
            raise Refused('Photo read or handover requires an exact saved photo reference.')
        ext, digest = ref['ext'], ref['sha256']
    else:
        raise Refused('Unknown Telegram photo stage.')
    if req['v'] != 1 or type(req['v']) is not int or ext not in PHOTO_MEDIA_EXTS:
        raise Refused('Invalid Telegram photo version or extension.')
    words, parent = _validate_default_route(req, who, fds, media_allowed=True, photo_stage=True)
    if not words.strip():
        raise Refused('Photo staging requires a plain caption.')
    prior = req.get('prior_attempt') is True
    prior_run = req.get('prior_run')
    if ('reply_card' in req and (req['reply_card'] is not True or parent is None)
            or ('prior_attempt' in req and not prior)
            or ('prior_run' in req and (not prior or not isinstance(prior_run, str) or not prior_run.strip()))):
        raise Refused('Invalid photo handover marker.')
    uid, mid = req['update_id'], req['message_id']
    inbox = pathlib.Path(getattr(admin, 'media_inbox', None) or
                        getattr(admin, 'handover_media_inbox', HANDOVER_MEDIA_INBOX))
    top = pathlib.Path('/') if inbox == HANDOVER_MEDIA_INBOX else inbox.parent
    if stage == 'save':
        store_handover_media(inbox, uid, ext, digest, data, top=top, limit=PHOTO_MEDIA_MAX_BYTES)

    filename = _handover_media_filename(uid, ext, digest)
    if not prior:
        dfd, gid = _open_media_inbox(inbox, top=top)
        try:
            saving = stage in ('save', 'read')
            try:
                stored = _read_inbox_media(dfd, filename, gid, sync=saving, limit=PHOTO_MEDIA_MAX_BYTES)
            except FileNotFoundError:
                return {'ok': True, 'saved': False}
            if stored is None or hashlib.sha256(stored).hexdigest() != digest:
                raise Refused('Saved Telegram photo failed inbox verification.')
            if saving:
                os.fsync(dfd)  # Readback must also survive a lost save response followed by a restart.
        finally:
            os.close(dfd)
    path = str(inbox / filename)
    if stage != 'send':
        return {'ok': True, 'saved': True, 'media_path': path}
    return _direct_handover(
        admin, summary=_bounded_summary(words), words=words, media_path=path, update_id=uid, message_id=mid,
        retry_request=request_id(f'tg:{uid}:{mid}', 'prefix-handover', REQUEST_ID_SCOPE_SENDER),
        prior_attempt=prior, prior_run=prior_run, prefix=True, require_message_receipt=True, literal_media=True,
        reply_card=parent if req.get('reply_card') else None, reply_quote=req.get('reply_quote'),
    )


def relay_work(admin, req, who, peer=None, *, fds=()):
    """Root admission handler for `op='relay.work'` (replaces om_admin_fam_work.relay_work in R3)."""
    import om_core as c
    from om_work import projection as om_proj

    action = req.get('action', 'overview')
    if 'photo_stage' in req:
        if action != 'prefix':
            raise Refused('Photo staging requires the Telegram prefix handover.')
        return _relay_photo(admin, req, who, fds)
    results_store = ResultStore(admin.store.root / 'telegram-results')

    if action in ('status', 'overview'):
        details = bool(req.get('details', False))
        doc = om_proj.read_published()
        board = (doc or {}).get('board') or {}
        if not board:
            try:
                from om_work import status as om_st
                snap = st.read_json(admin.store.root.parent / 'monitor' / 'om-status.json')
                board = (snap or {}).get('board') or {}
            except (OSError, ValueError, st.StoreError):
                board = {}
        report = om_proj.render_overview_html(board, details=details)
        return {'ok': True, 'overview': {'projects': []}, 'board': board, 'reply_html': report}

    if action == 'pending-results':
        c.checked_keys(req, {'v', 'op', 'action'})
        return {'ok': True, 'results': results_store.pending()}

    if action == 'result-receipt':
        c.checked_keys(req, {'v', 'op', 'action', 'id', 'state'}, {'message_id', 'delivered_reply_to'})
        return results_store.acknowledge(req.get('id'), req.get('state'), message_id=req.get('message_id'),
                                         delivered_reply_to=req.get('delivered_reply_to'))

    if action == 'lookup':
        if 'result_message' in req:
            # Which Director result OS sent as this Telegram message (#635); ids only, never its text.
            c.checked_keys(req, {'v', 'op', 'action', 'result_message'})
            mid = req['result_message']
            if type(mid) is not int or mid <= 0:
                raise Refused('Invalid Telegram message ID.')
            found = results_store.director_result(mid)
            return {'ok': True, 'found': found is not None, **({'id': found} if found else {})}
        ident = req.get('id')
        if isinstance(ident, str) and RESULT_ID.fullmatch(ident):
            row = results_store.get(ident)
            if row is not None:
                return {'ok': True, 'found': True, 'result': row}
        return {'ok': True, 'found': False}

    if action == 'reply-proof':
        pairs = req.get('updates') or []
        if not isinstance(pairs, list) or not all(telegram_update_pair(p) for p in pairs):
            raise Refused('Invalid Telegram update proof list.')
        matched = []
        if results_store.root.is_dir():
            known_mids = set()
            for entry in sorted(results_store.root.iterdir()):
                if entry.suffix == '.json' and entry.is_file():
                    row = results_store._read(entry)
                    if isinstance(row, dict):
                        for key in ('reply_to', 'ack_message', 'result_message'):
                            if type(row.get(key)) is int:
                                known_mids.add(row[key])
            matched = [pair for pair in pairs if pair[1] in known_mids]
        return {'ok': True, 'updates': matched}

    if action in ('prefix', 'handover', PREFIX_ALIAS_ACTION):
        from om_admin_fam_pod import OUTAGE, REQUEST_ID_SCOPE_SENDER, request_id
        alias_route = action == PREFIX_ALIAS_ACTION
        if alias_route:
            c.checked_keys(req, {'v', 'op', 'action', 'update_id', 'message_id', 'identity', 'ingress'},
                           {'summary', 'selection', 'prior_attempt'})
            if type(req['v']) is not int or req['v'] != 1:
                raise Refused('Alias handover requires request version 1.')
        prefix = alias_route or action == 'prefix'
        default_director = alias_route or (prefix and req.get('default_director') is True)
        reply_card = reply_result = reply_quote = voice_transcript = None
        reply_bot = req.get('reply_bot') is True
        is_bot_reply = action == 'prefix' and default_director and ('reply_result' in req or reply_bot)
        if ('reply_result' in req or 'reply_bot' in req or 'reply_quote' in req) and not (default_director and action == 'prefix'):
            raise Refused('Only the default Director route replies to a Telegram bot message.')
        if default_director:
            words, reply_card = _validate_default_route(req, who, fds, media_allowed=action == 'prefix',
                                                        result_for=results_store.director_result)
            if req.get('reply_owner') is True:
                reply_card = None
            if isinstance(req.get('voice_transcript'), str):
                voice_transcript = req['voice_transcript']
            if is_bot_reply:
                reply_result = req.get('reply_result') or results_store.director_result(reply_card)
                reply_quote = req.get('reply_quote')
                reply_card = None
        else:
            ingress_msg = (req.get('ingress') or {}).get('message') if isinstance(req.get('ingress'), dict) else None
            ingress_words = (ingress_msg.get('owner_words')
                             if isinstance(ingress_msg, dict) and isinstance(ingress_msg.get('owner_words'), str) else None)
            words = req.get('owner_words') or ingress_words or req.get('text') or req.get('summary') or ''
            if isinstance(words, str) and words:
                owner_words(words)
        registered = getattr(admin, 'registered', None)
        addressee = None if is_bot_reply else (prefix_addressee(words, registered, aliases=alias_route) if prefix else None)
        is_default_delivery = alias_route or (default_director and addressee is None)
        bare_media = is_default_delivery and words == ''   # Only valid media passes empty default words.
        prior_attempt = prefix and req.get('prior_attempt') is True
        selection = None
        if alias_route:
            if not addressee or addressee[0] != 'alias':
                retired = retired_meta_alias(words)
                if retired is None:
                    raise Refused('Alias handover requires a supported opening in the exact owner words.')
                # A saved selection is read-only. Requests still selecting go to the Director.
                addressee = retired if prior_attempt else ('alias', None)
            selection = req.get('selection')
            if ('selection' in req and not valid_alias_selection(selection, addressee[1])) or (
                    'prior_attempt' in req and (not prior_attempt or selection is None)):
                raise Refused('Alias handover requires a valid versioned recipient selection.')
        if prefix and addressee is None and not is_default_delivery:
            return {'ok': True, 'handled': False}
        if is_default_delivery or (addressee and addressee[0] == 'coordinator'):
            summary_text = _bounded_summary(words, 700)
        else:
            try:
                summary_text = line(words or 'Media handover', 700)
            except Refused:
                if default_director and addressee[0] == 'lead' and not prior_attempt:
                    return {'ok': False, 'error': 'refused', 'reason': 'prefix_summary_refused', 'attempted': False}
                raise
        target_project = None if is_default_delivery else req.get('project')
        if alias_route and addressee[1] in (registered or ()):
            target_project = addressee[1]
        retry_request = req.get('retry_request')
        source_request = None
        if prefix and type(req.get('update_id')) is int:
            uid = req['update_id']
            mid = req.get('message_id')
            scope = f'tg:{uid}:{mid}' if type(mid) is int else f'tg:{uid}'
            source_request = request_id(scope, 'prefix-handover', REQUEST_ID_SCOPE_SENDER)
            retry_request = retry_request or source_request
        mailbox_time = None
        if (action == 'prefix' and is_default_delivery and not is_bot_reply and not fds
                and req.get('media') is None and retry_request == source_request):
            from om_shared_fmt import CHINA, MONTHS

            stamp = req['ingress']['message'].get('date')
            if type(stamp) is int and stamp > 0:
                try:
                    sent = dt.datetime.fromtimestamp(stamp, CHINA)
                except (ValueError, OverflowError, OSError):
                    pass
                else:
                    mailbox_time = f'{MONTHS[sent.month - 1]} {sent.day}, {sent:%H:%M}'
        raw_prior_run = req.get('prior_run') if action == 'prefix' else None
        prior_run = raw_prior_run if isinstance(raw_prior_run, str) and raw_prior_run.strip() else None
        if prior_attempt:
            media_path = None
            legacy_media_path = None
            if fds or req.get('media') is not None:
                if type(req.get('update_id')) is not int:
                    return {
                        'ok': False,
                        'error': 'unavailable',
                        'reason': 'media_binding_unavailable',
                        'detail': 'Media handover recovery requires an exact update identifier.',
                        **({'run': prior_run} if prior_run else {}),
                    }
                try:
                    meta = req.get('media')
                    ext, digest, _data = validate_handover_media(meta, fds)
                    doc_name = meta['filename'] if isinstance(meta, dict) and meta.get('kind') == 'document' else None
                    inbox = getattr(admin, 'media_inbox', None) or getattr(admin, 'handover_media_inbox', HANDOVER_MEDIA_INBOX)
                    top = pathlib.Path('/') if inbox == HANDOVER_MEDIA_INBOX else pathlib.Path(inbox).parent
                    media_path = str(_expected_handover_media_path(
                        inbox, req['update_id'], ext, digest, top=top, filename=doc_name))
                    if doc_name is not None and ext in HANDOVER_MEDIA_EXTS and len(_data) <= PHOTO_MEDIA_MAX_BYTES:
                        legacy_media_path = str(pathlib.Path(inbox) / _handover_media_filename(req['update_id'], ext, digest))
                except Refused as error:
                    return {
                        'ok': False,
                        'error': 'unavailable',
                        'reason': 'media_binding_unavailable',
                        'detail': str(error) or 'Media handover recovery has no exact media binding.',
                        **({'run': prior_run} if prior_run else {}),
                    }
            out = _direct_handover(
                admin,
                summary=summary_text,
                words='' if bare_media else words or None,
                project=target_project,
                media_path=media_path,
                update_id=req.get('update_id'),
                message_id=req.get('message_id'),
                retry_request=retry_request,
                prior_attempt=True,
                prior_run=prior_run,
                prefix=True,
                require_message_receipt=is_default_delivery,
                alias_route=alias_route,
                selection=selection,
                reply_card=reply_card,
                reply_result=reply_result,
                reply_bot=is_bot_reply,
                reply_quote=reply_quote,
                mailbox_time=mailbox_time,
                legacy_media_path=legacy_media_path,
                voice_transcript=voice_transcript,
            )
            if out.get('delivered') is True:
                out.pop('uncertain', None)
                out.pop('attempted', None)
                out['handled'] = True
                if is_default_delivery:
                    out['default_director'] = True
                if media_path:
                    out['media_path'] = out.get('media_path') or media_path
                return out
            return {
                'ok': False,
                'error': 'unavailable',
                'reason': out.get('reason') or 'delivery_unconfirmed',
                'detail': out.get('detail'),
                **({'run': out['run']} if isinstance(out.get('run'), str) and out['run'] else {}),
            }
        media_path = None
        if fds or req.get('media') is not None:
            meta = req.get('media')
            ext, digest, data = validate_handover_media(meta, fds)
            kind = meta.get('kind') if isinstance(meta, dict) else None
            is_doc = kind == 'document'
            doc_name = meta['filename'] if is_doc else None
            media_limit = PHOTO_MEDIA_MAX_BYTES if kind == 'photo' else HANDOVER_MEDIA_MAX_BYTES
            inbox = getattr(admin, 'media_inbox', None) or getattr(admin, 'handover_media_inbox', HANDOVER_MEDIA_INBOX)
            top = pathlib.Path('/') if inbox == HANDOVER_MEDIA_INBOX else pathlib.Path(inbox).parent
            media_path = str(store_handover_media(
                inbox, req.get('update_id', 0), ext, digest, data, top=top, filename=doc_name, limit=media_limit))
        try:
            out = _direct_handover(
                admin,
                summary=summary_text,
                words='' if bare_media else words or None,
                project=target_project,
                media_path=media_path,
                update_id=req.get('update_id'),
                message_id=req.get('message_id'),
                retry_request=retry_request,
                prior_attempt=False,
                prior_run=prior_run,
                prefix=prefix,
                require_message_receipt=is_default_delivery,
                alias_route=alias_route,
                selection=selection,
                reply_card=reply_card,
                reply_result=reply_result,
                reply_bot=is_bot_reply,
                reply_quote=reply_quote,
                mailbox_time=mailbox_time,
                voice_transcript=voice_transcript,
            )
            if alias_route and ('selection' in out or out.get('ok') is False):
                return out
            if prefix and out.get('delivered') is not True and (
                    out.get('uncertain') is True or out.get('reason') in OUTAGE):
                return {
                    'ok': False,
                    'error': 'unavailable',
                    'reason': out.get('reason') or 'orca_unavailable',
                    'detail': out.get('detail'),
                    **({'run': out['run']} if isinstance(out.get('run'), str) and out['run'] else {}),
                    **({'attempted': False} if out.get('attempted') is False else {}),
                }
            out.pop('uncertain', None)
            out.pop('attempted', None)
            out['handled'] = True
            if is_default_delivery:
                out['default_director'] = True
            if media_path:
                if out.get('delivered') is True:
                    out['media_path'] = media_path
                else:
                    cleanup_handover_media(media_path)
            return out
        except BaseException:
            if media_path:
                cleanup_handover_media(media_path)
            raise

    if action in ('edit', 'forward'):
        from om_admin_fam_pod import OUTAGE, REQUEST_ID_SCOPE_SENDER, request_id
        from om_telegram_relay import SERVED_BASE
        c.checked_keys(req, {'v', 'op', 'action', 'update_id', 'message_id', 'identity', 'text', 'text_sha256'},
                       {'project', 'forward_source'})
        uid, mid, raw_text = req.get('update_id'), req.get('message_id'), req.get('text')
        if (req.get('v') != 1 or type(req.get('v')) is not int or req.get('identity') != 'ok'
                or not telegram_update_pair([uid, mid]) or uid >= SERVED_BASE
                or not isinstance(raw_text, str) or not raw_text.strip()
                or hashlib.sha256(raw_text.encode()).hexdigest() != req.get('text_sha256')):
            raise Refused('Invalid attested edit or forward handover.')
        owner_words(raw_text)
        if action == 'edit':
            if raw_text.lstrip().startswith('/') or 'forward_source' in req:
                raise Refused('Edit handover requires a non-command owner edit.')
            labelled = f'j3w1 edited: {raw_text}'
            proj = req.get('project')
            target_project = proj if isinstance(proj, str) and proj in (getattr(admin, 'registered', None) or ()) else None
        else:
            if 'project' in req:
                raise Refused('Forward handover routes only to the Director.')
            labelled, target_project = f'forwarded from {line(req.get("forward_source") or "unknown source", 120)}: {raw_text}', None
        out = _direct_handover(
            admin, summary=_bounded_summary(labelled, 700), words=labelled, project=target_project,
            update_id=uid, message_id=mid,
            retry_request=request_id(f'tg:{uid}:{mid}', f'{action}-handover', REQUEST_ID_SCOPE_SENDER),
            prefix=True, require_message_receipt=True, reply_bot=True,
        )
        if out.get('delivered') is not True and (out.get('uncertain') is True or out.get('reason') in OUTAGE):
            return {'ok': False, 'error': 'unavailable', 'reason': out.get('reason') or 'orca_unavailable',
                    'detail': out.get('detail')}
        out.pop('uncertain', None)
        out.pop('attempted', None)
        out['handled'] = True
        return out

    raise Refused('Unknown relay.work action: ' + str(action))


def _prepare_result_text(raw_text, *, use_html: bool = False, interim: bool = False,
                         post_kind: str | None = None, chat: bool = False,
                         has_post: bool = False,
                         draft_fixes: list[str] | None = None) -> tuple[str, str, str | None, str, dict, str | None]:
    """Validate, tidy, render and compute style notes for a Telegram result draft."""
    from om_redact import credential_literals

    if not isinstance(raw_text, str) or not raw_text.strip() or len(raw_text) > RESULT_TEXT_MAX:
        raise Refused('Result text must be 1..3500 characters.')
    if credential_literals(raw_text):
        raise Refused('Result text contains secret-shaped material.')

    def bad_holding_line(message):
        if draft_fixes is None:
            raise Refused(message)
        if message not in draft_fixes:
            draft_fixes.append(message)

    line_fix = f'A holding line is one short line (at most {HOLD_TEXT_MAX} characters).'
    if interim and '\n' in raw_text.strip():
        bad_holding_line(line_fix)
    if interim and 'filler' in style_warnings(raw_text):
        bad_holding_line('A holding line says what is happening for this request, never a canned word such as "On it."')
    # The text standard: whitespace and filler-only lines are tidied before escaping; facts never change.
    raw_text, style = tidy_owner_text(raw_text)
    legacy_text_html = None
    if use_html:
        # The same flat <b>, <i>, <code> and optional <blockquote expandable> as tasks ask --html,
        # plus explicit \<, \>, \& and \\ escapes.
        from om_owner_requests import render_owner_html, text as checked_text
        checked_raw = checked_text(raw_text, RESULT_TEXT_MAX)
        text_html, visible = render_owner_html(
            checked_raw, RESULT_TEXT_MAX, literal_escapes=True, allow_blockquote=not interim,
        )
        try:
            legacy_wire = render_owner_html(
                checked_raw, RESULT_TEXT_MAX, literal_escapes=False, allow_blockquote=False,
            )[0]
        except Refused:
            legacy_wire = None
        if legacy_wire is not None and legacy_wire != text_html:
            legacy_text_html = legacy_wire
    else:
        visible = raw_text
        text_html = html.escape(raw_text.strip(), quote=False)
    if interim and len(visible.strip()) > HOLD_TEXT_MAX:
        bad_holding_line(line_fix)
    if draft_fixes is None:
        check_owner_wording(visible)
    notes = {'style': style} if style else {}
    if post_kind == 'release_notice':
        rn_warnings = release_notice_warnings(raw_text, visible)
        if rn_warnings:
            notes['release_notice_warnings'] = rn_warnings
    if not interim:
        text_warnings = owner_text_style_warnings(visible)
        if text_warnings:
            notes['owner_text_warnings'] = text_warnings
    kind = post_kind or ('plan_so_far' if has_post else (None if chat else 'notice'))
    return raw_text, text_html, legacy_text_html, visible, notes, kind


def check_result_draft(raw_text, *, use_html: bool = False, interim: bool = False,
                       post_kind: str | None = None, chat: bool = False) -> dict:
    """Run the shared Telegram result format, wording and style checks locally without recording or sending."""
    fixes = []
    raw_text, text_html, _legacy_text_html, visible, notes, kind = _prepare_result_text(
        raw_text,
        use_html=use_html,
        interim=interim,
        post_kind=post_kind if post_kind == 'release_notice' else None,
        chat=chat,
        has_post=(post_kind == 'plan_so_far'),
        draft_fixes=fixes,
    )
    if not use_html and (fix := plain_owner_html_fix(raw_text)):
        fixes.append(fix)
    fixes.extend(owner_wording_fixes(visible))
    fixes.extend(post_format_fixes(
        raw_text,
        visible,
        wire=text_html if use_html else None,
        kind=kind,
        literal_escapes=use_html,
        allow_blockquote=use_html and not interim,
    ))
    if fixes:
        return {'ok': False, 'checked': True, 'error': 'refused', 'message': fixes[0], 'fixes': fixes, **notes}
    return {'ok': True, 'checked': True, 'fixes': [], 'html': use_html,
            'text_html': text_html, 'visible': visible, **notes}


def _print_result_style_warnings(reply, stream) -> None:
    style = reply.get('style') if isinstance(reply, dict) else None
    for note in style if isinstance(style, list) else ():
        if note in STYLE_HINTS:
            print('Telegram style: ' + STYLE_HINTS[note] + ' (docs/agents/HERMES.md#telegram-text-standard).', file=stream)
    rn_warnings = reply.get('release_notice_warnings') if isinstance(reply, dict) else None
    for warn in rn_warnings if isinstance(rn_warnings, list) else ():
        if isinstance(warn, str) and warn:
            print('Telegram style: ' + warn, file=stream)
    text_warnings = reply.get('owner_text_warnings') if isinstance(reply, dict) else None
    for warn in text_warnings if isinstance(text_warnings, list) else ():
        if isinstance(warn, str) and warn:
            print('Telegram style: ' + warn + ' (docs/agents/HERMES.md#telegram-text-standard).', file=stream)


def work_internal(admin, req, who, peer=None):
    """Root-admission endpoint for `work.overview` and verified-role `work.result` recording (R4/FA-12)."""
    import om_core as c
    from om_work import projection as om_proj

    op_name = req.get('op')
    if op_name == 'work.status':
        from om_work.status import read_text

        if who.get('kind') not in ('orca-question', 'owner-question-view') or peer is None:
            raise Refused('Work status requires a verified owner or Orca peer.')
        peer.check()
        if req.get('v') != 1 or set(req) != {'v', 'op'}:
            raise Refused('Unknown work status protocol.')
        root = admin.store.root.parent / 'monitor'
        return {'ok': True, 'text': read_text(root).rstrip()}
    if op_name == 'work.overview':
        board = (om_proj.read_published() or {}).get('board') or {}
        return {'ok': True, 'overview': {'projects': []},
                'report': om_proj.render_overview_html(board, details=bool(req.get('details', False)))}
    if op_name == 'work.result':
        if req.get('v') != 1 or who.get('kind') != 'orca-question' or peer is None:
            raise Refused('Recording a work result requires a verified native Director or Lead peer.')
        c.checked_keys(req, {'v', 'op', 'sender', 'id', 'text'},
                       {'reply_to', 'ack_message', 'dedupe_key', 'chat', 'html', 'interim', 'post', 'post_kind',
                        'follow_up_owed'})
        if 'html' in req and req['html'] is not True:
            raise Refused('Invalid HTML opt-in.')
        post_kind = req.get('post_kind')
        if post_kind is not None and post_kind != 'release_notice':
            raise Refused('Unsupported post_kind; expected release_notice.')
        interim = req.get('interim', False)
        if type(interim) is not bool or (interim and (req.get('chat') is not True or 'ack_message' in req
                                                      or 'dedupe_key' in req or 'post' in req or 'post_kind' in req)):
            raise Refused('A holding line (--interim) is one chat line: it needs --chat and --reply-to only.')
        from om_admin_callers import CallerFlow, _role_sender
        sender = _role_sender(CallerFlow(admin), {'sender': req['sender']}, peer)
        if sender.get('role') not in ('director', 'lead'):
            raise Refused('Only the running Director or a repository Lead may record a Telegram result.')
        follow_up_owed = req.get('follow_up_owed', False)
        if type(follow_up_owed) is not bool or (follow_up_owed and (
                sender['role'] != 'director' or interim
                or type(req.get('reply_to')) is not int or req['reply_to'] <= 0)):
            raise Refused('--follow-up-owed needs a Director result with --reply-to and cannot be used with --interim.')
        dedupe_key = req.get('dedupe_key')
        if dedupe_key is not None and (not isinstance(dedupe_key, str) or not re.fullmatch(r'[A-Za-z0-9._:-]{1,128}', dedupe_key)):
            raise Refused('Invalid dedupe_key format.')
        chat = req.get('chat', False)
        if type(chat) is not bool or (chat and (sender.get('role') != 'director' or type(req.get('reply_to')) is not int)):
            raise Refused('A chat answer needs the Director and the Telegram message it answers (--reply-to).')
        post = validate_plan_so_far_post(req['post']) if 'post' in req else None
        if post is not None and (not chat or post_kind is not None):
            raise Refused('Plan so far post metadata requires --chat and cannot be combined with post_kind.')
        use_html = req.get('html') is True
        authored = req.get('text')
        plain_fix = plain_owner_html_fix(authored) if not use_html and isinstance(authored, str) else None
        if plain_fix:
            # Compute the old Markdown wire for exact retries. validate_new still refuses this draft.
            converted = markdown_to_owner_html(authored, RESULT_TEXT_MAX, literal_escapes=True)
            if converted is not None:
                authored, use_html = converted, True
        raw_text, text_html, legacy_text_html, visible, notes, kind = _prepare_result_text(
            authored,
            use_html=use_html,
            interim=interim,
            post_kind=post_kind,
            chat=chat,
            has_post=(post is not None),
        )
        store = ResultStore(admin.store.root / 'telegram-results')

        def validate_new():
            if plain_fix:
                raise Refused(plain_fix)
            check_post_format(
                raw_text,
                visible,
                wire=text_html if use_html else None,
                kind=kind,
                literal_escapes=use_html,
                allow_blockquote=use_html and not interim,
            )

        if interim:
            return {**store.record_hold(req['id'], text_html, reply_to=req['reply_to'], validate_new=validate_new),
                    **notes}
        row = store.record(
            req['id'],
            text_html,
            reply_to=req.get('reply_to'),
            ack_message=req.get('ack_message'),
            dedupe_key=dedupe_key,
            chat=chat,
            post=post,
            follow_up_owed=follow_up_owed,
            validate_new=validate_new,
            legacy_text_html=legacy_text_html,
        )
        ident = row['id']
        return {'ok': True, 'recorded': True, 'id': ident,
                'dedupe_key': row.get('dedupe_key') or ('work:' + ident + ':result'), **notes}
    raise Refused('WorkRecords CLI was retired in R3; use Orca/Pod, tasks result, and the Workboard at /.')


def record_result_cli(argv=None) -> int:
    """Format a Telegram draft or record a result for delivery."""
    import argparse
    import sys
    from om_owner_requests import SOCKET
    from om_telegram_relay import exchange

    ap = argparse.ArgumentParser(prog='omctl tasks result')
    ap.add_argument('id', help='Stable result identifier (e.g. tg-12345 or work-ref), or draft text with --check.')
    ap.add_argument('text', nargs='?', default=None, help='Short nonsecret result text to deliver to j3w1 on Telegram.')
    ap.add_argument('--check', action='store_true',
                    help='Run the Telegram format, wording and style checks locally without requiring a role, '
                         'opening sockets, recording or sending anything.')
    ap.add_argument('--reply-to', type=int, default=None, help='Original Telegram message ID to reply to.')
    ap.add_argument('--ack-message', type=int, default=None, help='Acknowledgement message ID for FF-3 one-bubble edit.')
    ap.add_argument('--dedupe-key', default=None, help='Optional stable dedupe key.')
    ap.add_argument('--chat', action='store_true',
                    help='Director only: deliver as a plain threaded chat reply (needs --reply-to).')
    ap.add_argument('--html', action='store_true',
                    help='Send flat <b>, <i> and <code> tags as formatting, as tasks ask --html does.')
    ap.add_argument('--interim', action='store_true',
                    help='With --chat: one short holding line, posted only if the answer is still pending after '
                         '20 s; the answer then replaces it in the same bubble.')
    ap.add_argument('--follow-up-owed', action='store_true',
                    help='Director only. Mark this reply as owing a follow-up to the same --reply-to message.')
    ap.add_argument('--post-kind', choices=tuple(POST_KIND_ANCHORS), default=None,
                    help='Post kind: plan_so_far (with --chat and --post-*) or release_notice (needs an italic final line; '
                         'an OS release also needs "Finished but still there: N"; above 0, name each on that line).')
    ap.add_argument('--post-analyst', default=None,
                    help='With --post-kind plan_so_far: Analyst seat name (e.g. Release Analyst).')
    ap.add_argument('--post-tldr', default=None,
                    help='With --post-kind plan_so_far: single-line TL;DR summary for Needs-you.')
    ap.add_argument('--post-evidence', default=None,
                    help='With --post-kind plan_so_far: relative .md path under ~/evidence (opened at /files/evidence/<path>).')
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args(argv)
    if args.follow_up_owed and (args.interim or not args.reply_to or args.reply_to < 0):
        ap.error('--follow-up-owed needs --reply-to and cannot be used with --interim.')
    if args.check:
        draft_text = args.id if args.text is None else args.text
    else:
        if args.text is None:
            ap.error('the following arguments are required: text')
        draft_text = args.text
    post_meta_flags = (args.post_analyst, args.post_tldr, args.post_evidence)
    post_payload = None
    post_kind_payload = None
    if args.post_kind == 'release_notice':
        if any(flag is not None for flag in post_meta_flags):
            print('omctl tasks result: --post-analyst, --post-tldr and --post-evidence are only for --post-kind plan_so_far.',
                  file=sys.stderr)
            return 2
        if args.interim:
            print('omctl tasks result: --post-kind release_notice cannot be combined with --interim.',
                  file=sys.stderr)
            return 2
        post_kind_payload = 'release_notice'
    elif args.post_kind is not None or any(flag is not None for flag in post_meta_flags):
        if args.check and args.post_kind == 'plan_so_far' and all(flag is None for flag in post_meta_flags):
            if args.interim:
                print('omctl tasks result: Plan so far post metadata requires --chat and cannot be combined with --interim.',
                      file=sys.stderr)
                return 2
        else:
            if not all(flag is not None for flag in (args.post_kind, *post_meta_flags)):
                print('omctl tasks result: --post-kind, --post-analyst, --post-tldr and --post-evidence must be passed together.',
                      file=sys.stderr)
                return 2
            if (not args.check and not args.chat) or args.interim:
                print('omctl tasks result: Plan so far post metadata requires --chat and cannot be combined with --interim.',
                      file=sys.stderr)
                return 2
            try:
                post_payload = validate_plan_so_far_post({
                    'kind': args.post_kind,
                    'analyst': args.post_analyst,
                    'tldr': args.post_tldr,
                    'evidence_path': args.post_evidence,
                })
            except Refused as error:
                print(f'omctl tasks result refused: {error}', file=sys.stderr)
                return 2
    use_html = args.html
    if not use_html and not plain_owner_html_fix(draft_text):
        # Convert Markdown only when the draft contains no authored Telegram tags.
        converted = markdown_to_owner_html(draft_text, RESULT_TEXT_MAX, literal_escapes=True)
        if converted is not None:
            draft_text, use_html = converted, True
    if args.check:
        try:
            checked = check_result_draft(
                draft_text,
                use_html=use_html,
                interim=args.interim,
                post_kind=args.post_kind,
                chat=args.chat,
            )
        except Refused as error:
            checked = {'ok': False, 'checked': True, 'error': 'refused', 'message': str(error),
                       'fixes': [str(error)]}
        _print_result_style_warnings(checked, sys.stderr)
        if args.json:
            print(json.dumps(checked, ensure_ascii=False))
        elif checked['ok']:
            print('Telegram result format check passed.')
        else:
            for fix in checked['fixes']:
                print(f'omctl tasks result refused: {fix}', file=sys.stderr)
        return 0 if checked['ok'] else 1
    handle = os.environ.get('ORCA_TERMINAL_HANDLE', '')
    pane = os.environ.get('ORCA_PANE_KEY', '')
    if not handle or not pane:
        print('omctl tasks result requires ORCA_TERMINAL_HANDLE and ORCA_PANE_KEY.', file=sys.stderr)
        return 2
    payload = {
        'v': 1,
        'op': 'work.result',
        'sender': {'handle': handle, 'pane': pane},
        'id': args.id,
        'text': draft_text,
        **({'reply_to': args.reply_to} if args.reply_to is not None else {}),
        **({'ack_message': args.ack_message} if args.ack_message is not None else {}),
        **({'dedupe_key': args.dedupe_key} if args.dedupe_key is not None else {}),
        **({'chat': True} if args.chat else {}),
        **({'html': True} if use_html else {}),
        **({'interim': True} if args.interim else {}),
        **({'follow_up_owed': True} if args.follow_up_owed else {}),
        **({'post': post_payload} if post_payload is not None else {}),
        **({'post_kind': post_kind_payload} if post_kind_payload is not None else {}),
    }
    try:
        reply = exchange(SOCKET, payload)
    except (OSError, ValueError) as error:
        print(f'omctl tasks result failed: {error}', file=sys.stderr)
        return 2
    _print_result_style_warnings(reply, sys.stderr)
    if args.json:
        print(json.dumps(reply, ensure_ascii=False))
    elif not reply.get('ok'):
        print('omctl tasks result refused: ' + str(reply.get('message') or reply.get('error') or 'unknown error'),
              file=sys.stderr)
    elif reply.get('recorded') is False and reply.get('reason') in ('answered', 'one_line_only'):
        print(f"Holding line not recorded: {'the answer is already recorded' if reply['reason'] == 'answered' else 'one holding line per answer'}.")
    else:
        print(f"Recorded result {reply.get('id')} for 30s Telegram pickup.")
    return 0 if reply.get('ok') else 1


# ---------- Slim capability family tables (replaces om_admin_fam_work in om_admin_families) ----------

def _front_work(op, args, who, *, admin=None):
    from om_work import projection as om_proj
    from om_work import status as om_st
    if admin is None:
        import om_admin
        admin = om_admin.Admin()
    cap = op['capability']
    if op.get('state') == 'starting':
        admin.store.update(op['id'], lambda row: row.update(state='running'))
        op = admin.store.read(op['id'])
    import om_admin_capabilities as caps
    admin.effect_binding(op, caps.get(cap))     # before any effect: still live, same epoch, no stop since
    if cap == 'work.overview':
        if args.get('generated'):
            reply = {'generated_text': om_st.read_text(admin.store.root.parent / 'monitor', digest=True)}
        else:
            board = (om_proj.read_published() or {}).get('board') or {}
            report = om_proj.render_overview_html(board, details=bool(args.get('details', False)))
            reply = {'overview': {'projects': []}, 'reply_html': report, 'board': board}
    elif cap == 'work.decisions':
        reply = {'decisions': []}
    elif cap in ('work.handover', 'work.how_decided'):
        src = op.get('source') or {}
        if src.get('reoffered') and src.get('update_id') is not None:
            prior = [
                row for row in admin.store.list()
                if row.get('id') != op['id'] and row.get('capability') == cap
                and (row.get('source') or {}).get('update_id') == src['update_id']
                and row.get('state') in ('running', 'succeeded', 'starting')
            ]
            if prior:
                reply = {'ok': True, 'duplicate': True, 'operations': [r['id'] for r in prior]}
                admin.store.update(op['id'], lambda row: row.update(state='succeeded', result=reply))
                return reply
        from om_admin_fam_pod import REQUEST_ID_SCOPE_SENDER, request_id
        reply = _direct_handover(
            admin,
            summary=args.get('summary') or '',
            words=args.get('owner_words') or args.get('summary') or '',
            project=args.get('project'),
            update_id=src.get('update_id'),
            message_id=src.get('message_id'),
            retry_request=request_id(op['id'], 'run-mail', REQUEST_ID_SCOPE_SENDER),
        )
        reply.pop('uncertain', None)
        reply.pop('attempted', None)
    else:
        raise Refused('Unsupported work capability: ' + str(cap))
    final_state = 'failed' if reply.get('state') == 'failed' else 'succeeded'
    def settle_work(row):
        row.update(state=final_state, result=reply)
        if final_state in st.REASON_REQUIRED_STATES:
            code = str(reply.get('code') or reply.get('error') or reply.get('reason') or 'work_failed').strip() or 'work_failed'
            msg = (str(reply.get('message') or reply.get('detail') or reply.get('text') or '').strip()
                   or f'Work operation {cap} failed ({code}).')
            st.record_failure(row, code, msg)
    admin.store.update(op['id'], settle_work)
    return reply


STEPS = {}
PLANNERS = {}
NETWORK = {}
LAUNCH = {}
READBACK = {}
FRONT = {cap: _front_work for cap in ('work.overview', 'work.decisions', 'work.handover', 'work.how_decided')}
