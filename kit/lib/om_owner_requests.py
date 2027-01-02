"""Owner questions, exact decision bindings and communication receipts in existing admin state.

Orca owns delivery. The admin store lock covers one file transition only, never a network or human wait.
Open records are independent of operation/log/worktree retention. Protected input
handlers have no route into this store.
"""
from __future__ import annotations

import contextlib
import datetime
import hashlib
import html
import itertools
import json
import math
import os
import pathlib
import re
import secrets
import stat
import time
import unicodedata
import uuid

import om_admin_store as st
from om_phone_cards import FOLD_START_OPTIONS, FOLD_START_PROMPTS, FOLD_START_REFERENCE
from om_redact import credential_literals

SOCKET = pathlib.Path('/run/om-admin/owner-requests.sock')
SEAT_ADMISSION_REASONS = {
    'seat_unsettled': 'role lifecycle is unsettled',
    'seat_record_changed': 'role record changed during the check',
    'binding_unverified': 'standing-role binding could not be verified',
    'provider_pin_changed': 'live provider differs from the recorded process',
    'provider_conflict': 'another process holds the role or its session',
    'process_census_unverified': 'process inventory could not be verified',
    'process_census_timeout': 'process inventory check timed out',
    'process_argv_unreadable': 'process command line could not be read',
}


def valid_output_pipe(value):
    return (isinstance(value, list) and len(value) == 2
            and all(type(item) is int and 0 < item < 2**64 for item in value))


def output_pipe_identity(path, *, writable):
    """Read an anonymous pipe's identity and endpoint direction from proc."""
    target = os.readlink(path)
    info = path.stat()
    if not stat.S_ISFIFO(info.st_mode) or target != f'pipe:[{info.st_ino}]':
        return None
    with (path.parent.parent / 'fdinfo' / path.name).open('rb') as stream:
        metadata = stream.read(512)
    encoded = re.search(rb'^flags:[ \t]+([0-7]{1,16})$', metadata, re.MULTILINE)
    inode = re.search(rb'^ino:[ \t]+([0-9]{1,20})$', metadata, re.MULTILINE)
    if encoded is None or inode is None or int(inode[1]) != info.st_ino:
        return None
    flags = int(encoded[1], 8)
    direction = os.O_WRONLY if writable else os.O_RDONLY
    if (not (flags & os.O_PATH) and (flags & os.O_ACCMODE) in (direction, os.O_RDWR)
            and os.readlink(path) == target):
        return [info.st_dev, info.st_ino]
    return None


PREFIX = 'ceq:'
IDENT = re.compile(r'oq-[0-9a-f]{24}\Z')


def workboard_card_id(ident: str) -> str:
    """Stable opaque 64-hex Workboard card link id for a validated owner request id (#854)."""
    if not isinstance(ident, str) or not IDENT.fullmatch(ident):
        raise ValueError('Invalid owner request id')
    return hashlib.sha256(st.canonical(['workboard-card-link-v1', ident])).hexdigest()


def workboard_card_slug(ident: str) -> str:
    """Workboard /steps/<slug> segment for a validated owner request id (#854)."""
    return 'card-' + workboard_card_id(ident)
HANDLE = re.compile(r'term_[A-Za-z0-9-]{1,96}\Z')
RUN_ID = re.compile(r'run_[A-Za-z0-9_-]{1,64}\Z')
REPLY_KEY_PREFIX = 'owner-reply:'
REPLY_MISSING_ANCHOR = ('Bad Request: message to be replied not found', 'Bad Request: reply message not found')
REPLY_NOT_SENT = 'Telegram could not find the exact reply message. Nothing was sent.'
REVISION_CONFLICT = 'That request revision already names different content.'
APPEND_CARD_MISMATCH = 'That question or --html choice does not match the existing card.'
APPEND_CONFLICT = 'That Other options request already recorded different options.'
REPLY_CONFLICT = 'This follow-up already has a different or unproved reply claim.'
REPLY_UNKNOWN = 'Threaded reply delivery is unknown. Reuse the exact reference, text and --html choice for readback.'
REPLY_PICKUP_LIMIT = 4
REPLY_PICKUP_READ_LIMIT = 64
REPLY_PICKUP_SCAN_LIMIT = 4096
REPLY_PENDING_LIMIT = 4096
REPLY_PENDING_INDEX = 'reply-pending.json'
# Version 2 applies only to relay reads that can return an HTML card binding.
HTML_CARD_READS = ('owner.cards', 'owner.card.lookup', 'owner.needs_you')
OWNER_PROTOCOL_UNKNOWN = 'Unknown owner-request protocol.'
OWNER_HTML_TAG_NAME = re.compile(r'<(/?)(b|i|code)(?=[\s/>]|\Z)', re.ASCII | re.IGNORECASE)
OWNER_HTML_BLOCKQUOTE_NAME = re.compile(r'<(/?)(blockquote)(?=[\s/>]|\Z)', re.ASCII | re.IGNORECASE)
# Keep quoted attributes and comments opaque, including any tag-like text inside them.
OWNER_HTML_TOKEN = re.compile(r'''
    <!--[\s\S]*?(?:-->|\Z) | <!\[CDATA\[[\s\S]*?(?:\]\]>|\Z)
    | <(?:/?[A-Za-z]|[!?])(?:"[^"]*(?:"|\Z)|'[^']*(?:'|\Z)|[^<>"'])*(?:>|(?=<)|\Z)
''', re.VERBOSE)
STATES = ('open', 'answered', 'delivered', 'closed', 'superseded', 'expired', 'unknown')
OWNER_WAIT_ANSWER_STATES = ('unverified', 'verified', 'open', 'unavailable')
_UNSET = object()
SETTLED = ('delivered', 'closed', 'superseded', 'expired')
CARD_REDRAW_UNCERTAIN = ('unknown', 'correction_sending')
KINDS = ('question', 'result_owed', 'notice', 'decision')
CONSULT_SECONDS = 30 * 60
CARD_RECEIPT_WAIT = 90
CARD_SEND_FAILURES = ('transport', 'local', 'destination')
PHONE_START_SECONDS = 900
PHONE_START_CONTENTS = tuple(st.digest({'question': prompt, 'options': FOLD_START_OPTIONS})
                             for prompt in FOLD_START_PROMPTS)
#: Decision types OS relayed to Pod 0.21 (a merge or publish card, a yolo scope) and no longer does. A stored
#: row of one is a record: it loads and shows, and nothing validates, answers, delivers or creates one again.
RETIRED_DECISIONS = ('consent', 'standing')
# Match explicit requests in the question. Labels and general discussion of sign-ins are ordinary text.
SIGN_IN_REQUEST = re.compile(r'''
    (?: ^[ \t]*(?:(?:[-*+]|[0-9]+[.)])[ \t]+)? | [.!?][ \t]+ )
    (?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?
    (?:
        (?:log\s+in|sign\s+in|login)(?=$|[.!?]|\s+(?:to|again|with|using)\b)
      | (?:re[ -]?)?authenticate(?=$|[.!?]|\s+(?:to|again|with|the\s+CLI)\b)
      | enter\s+the\s+(?:(?:device|six-digit)\s+)?code(?=$|[.!?]|\s+here\b)
      | run\s+[`"']?[\w@./-]+(?:\s+[\w@./-]+){0,2}\s+login(?=$|[`"'?.!]|\s+--)
      | (?:restore|refresh)\s+the\s+(?:[\w.-]+\s+){0,5}login(?=$|[.!?]|\s+(?:for|so)\b)
    )
''', re.IGNORECASE | re.MULTILINE | re.VERBOSE)
LOGIN_GUIDANCE = ('Use browser_login in your own OM Browser tab with the saved password. Use only its Telegram '
                  'code prompt for codes. Approve a CLI device or browser login in OM Browser. '
                  'If browser_login fails, report the login ID and outcome to your lead and stop.')
ASK_OPTIONS_REQUIRED = 'Offer two to four quick-reply options.'
ASK_QUESTION_REQUIRED = 'Use a specific question of at least 10 characters, without a placeholder.'
DECISION_LABELS = ('Recommended', 'Risky', 'Slower', 'Overengineering risk', 'Safest')
DECISION_BUTTON_LIMIT = 30
# Telegram inline keyboards hold at most 100 buttons; reserve 1 for "🔄 Other options".
TELEGRAM_CARD_OPTIONS_LIMIT = 99
APPROVAL_OPTIONS = ['Approve', 'Request changes', 'Reply for corrections']
COORDINATOR_EXCEPTION_OPTIONS = ['Approve', 'Decline']
_CHOICE_PREFIX = re.compile(r'^(?:option\s+[1-4a-d]|[1-4a-d])\s*[.):·—–-]\s*', re.IGNORECASE)
_DUPLICATE_OPTION_PATTERNS = (
    # Built-in changes / revisions / feedback variants
    re.compile(
        r'^(?:(?:please )?(?:request|ask for|suggest|propose|need|needs|want|wants|give|send|leave) '
        r'(?:a |some |more )?(?:changes?|revisions?|edits?|modifications?|corrections?|feedback)'
        r'|ask to (?:change|revise|edit|modify)'
        r'|changes? (?:needed|requested|first|instead)'
        r'|needs? changes?)'
        r'(?: (?:first|instead|here|below|in reply|in chat|by reply|directly|please))*\Z'
    ),
    # Built-in question / clarify variants
    re.compile(
        r'^(?:(?:please )?(?:ask|i have|have) (?:a |another |some |more )?'
        r'(?:questions?|clarifications?|details?)'
        r'|ask (?:for )?(?:clarification|details|more|first|me first|something)'
        r'|(?:questions?|clarify|clarification) first)'
        r'(?: (?:first|instead|here|below|in reply|in chat|by reply|directly|please))*\Z'
    ),
    # Built-in reply / custom free-text variants
    re.compile(
        r'^(?:reply(?:\b.*)?'
        r'|(?:send|write|type|give|enter|provide) (?:a |my |your )?(?:own |custom |free ?text )?'
        r'(?:reply|answer|response|option|choice|corrections?|changes?|feedback)'
        r'|(?:write|type|enter|specify|use) (?:my |your )?own(?: (?:answer|option|choice|reply|words|text))?'
        r'|(?:custom|free ?text|freeform) (?:reply|answer|response|option|choice|input))\Z'
    ),
    # Built-in "Other options" / "Other" / "Something else" variants
    re.compile(
        r'^(?:other(?: (?:options?|choices?|answers?|ideas?|suggestions?|alternatives?))?'
        r'|other (?:please )?(?:specify|explain|describe|reply|write|type|tell|comment|details?|custom|in reply|in chat|below|here)(?:\b.*)?'
        r'|(?:show |give |need |try |suggest |propose |see )?(?:other|more|different|new|additional) '
        r'(?:options?|choices?|alternatives?|ideas?|suggestions?)'
        r'|another (?:option|choice|answer|alternative|idea|suggestion|one)'
        r'|something (?:else|different)'
        r'|anything else'
        r'|none of (?:these|the above))\Z'
    ),
)
_RECOMMENDED_STAR = re.compile(r'[★☆⭐🌟]')
_RECOMMENDED_MARKER = re.compile(
    r'[(\[（]\s*(?:[^()\[\]（）]*\b)?(?:recommended|rec\.?)\b[^()\[\]（）]*[)\]）]'
    r'|\*+\s*(?:recommended|rec\.?)\s*\*+'
    r'|^\s*(?:recommended|rec\.?)\s*(?:$|[,.:·—–/-])'
    r'|[,.:·—–/-]\s*(?:recommended|rec\.?)\s*$'
    r'|^\s*recommended\s+(?:option|choice)\b',
    re.IGNORECASE,
)


class Refused(ValueError):
    pass


class Unavailable(Refused):
    pass


class SenderChanged(Refused):
    pass


class SeatMismatch(Refused):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


RECIPIENT_UNREADABLE = 'Orca did not prove a readable recipient identity; nothing new sent.'


class RecipientUnreadable(Refused):
    def __init__(self, detail, *, retryable):
        super().__init__(RECIPIENT_UNREADABLE + ' ' + detail)
        self.retryable = retryable


class PhoneStartExists(Refused):
    pass


PRIOR_ANSWER_WINDOW_S = 14 * 86400
PRIOR_ANSWER_MAX_BYTES = 16 * 1024 * 1024
PRIOR_ANSWER_EXIT_CODE = 4
_PRIOR_ISSUE_RE = re.compile(
    r'(?<![A-Za-z0-9_&])(?:([A-Za-z0-9][A-Za-z0-9_.-]{0,63})#|#)([1-9]\d{0,4})(?![A-Za-z0-9_])'
)
_PRIOR_STORE_RE = re.compile(r'(?<![A-Za-z0-9])(S\d{3})(?![A-Za-z0-9])', re.IGNORECASE)
_GENERIC_OPTION_LABELS = frozenset({
    'a', 'b', 'c', 'd', '1', '2', '3', '4',
    'yes', 'no', 'ok', 'okay', 'approve', 'decline', 'reject', 'cancel', 'park',
    'skip', 'continue', 'stop', 'proceed', 'retry', 'recommended', 'other', 'other options',
    'ship it', 'one more round', 'split and retry', 'fix this one point and ship',
    'ship with a known limit', 'keep', 'drop', 'leave as is', 'do nothing', 'done', 'wait',
})


class EarlierAnswersFound(Refused):
    def __init__(self, answers: list[dict]):
        self.answers = answers
        super().__init__(
            f'Found {len(answers)} earlier answer(s) from j3w1 on this subject; no card was created. '
            'Review the earlier words, or re-run with --new-question to send the card anyway.'
        )


def _normalize_option_key(value) -> str | None:
    if not isinstance(value, str):
        return None
    norm = ' '.join(value.split()).lower()
    if len(norm) < 6 or (' ' not in norm and ':' not in norm) or norm in _GENERIC_OPTION_LABELS:
        return None
    return f'option:{norm}'


def extract_prior_answer_keys(*, reference='', text_values=(), options=(), option_labels=()) -> set[str]:
    """Extract deterministic match keys for prior-answer lookup (#958 R1): exact keys only, never fuzzy."""
    keys: set[str] = set()
    if isinstance(reference, str) and reference.strip():
        keys.add(f'reference:{reference.strip()}')
    for raw in (*text_values, *options, *option_labels):
        if not isinstance(raw, str) or not raw:
            continue
        for repo, num in _PRIOR_ISSUE_RE.findall(raw):
            keys.add(f'issue:{repo.lower()}#{num}' if repo else f'issue:#{num}')
        for store in _PRIOR_STORE_RE.findall(raw):
            keys.add(f'store:{store.upper()}')
    for raw in (*options, *option_labels):
        opt_key = _normalize_option_key(raw)
        if opt_key is not None:
            keys.add(opt_key)
    return keys


def read_relay_ingress_snapshot(state_dir: pathlib.Path | None = None, *, distinguish_failure=False) -> list[dict] | None:
    """Read j3w1's inbound Telegram snapshot, optionally distinguishing a failed read from an empty one."""
    import pwd
    from om_telegram_relay import STATE as RELAY_STATE

    verify_owner = state_dir is None
    root = RELAY_STATE if state_dir is None else pathlib.Path(state_dir)
    unavailable = None if distinguish_failure else []
    try:
        uid = pwd.getpwnam('om-telegram').pw_uid if verify_owner else None
        dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except (OSError, KeyError):
        return unavailable
    try:
        root_info = os.fstat(dir_fd)
        if verify_owner and (root_info.st_uid != uid or root_info.st_mode & 0o022):
            return unavailable
        fd = os.open('ingress.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
        with os.fdopen(fd, 'r', encoding='utf-8') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size <= 0 or info.st_size > PRIOR_ANSWER_MAX_BYTES:
                return unavailable
            if verify_owner and (info.st_uid != uid or info.st_nlink != 1 or info.st_mode & 0o077):
                return unavailable
            doc = json.load(stream)
            after = os.fstat(stream.fileno())
            if ((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                    != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)):
                return unavailable
    except (OSError, ValueError, TypeError, RecursionError):
        return unavailable
    finally:
        os.close(dir_fd)
    if not isinstance(doc, dict):
        return unavailable
    return [row for row in doc.values() if isinstance(row, dict)]


def director_card_sources(rows, ingress, *, state, now):
    """Read-only Director context from owner records. No entry conveys execution authority."""
    from om_decisions import confirm_refusal, ship_confirm_refusal
    from om_director_card import bounded_items
    from om_shared_fmt import short_time

    cards, asks, answers, authorizations = [], [], [], []
    window = 7 * 86400
    updates = set()
    recent_available = rows is not None and ingress is not None
    if rows is not None:
        afk_answered = afk_delivered(rows)
        for row in sorted(rows, key=lambda row: row['created_at']):
            current = row.get('epoch') in (None, state.get('epoch'))
            ident = row['id']
            if current and effective_state(row, now) == 'open':
                question = row.get('question') or row['reference']
                if row.get('html'):
                    _, question = render_owner_html(question, allow_blockquote=owner_html_allows_blockquote(row))
                elapsed = max(0, int(now - row['created_at']))
                age = f'{elapsed // 86400}d' if elapsed >= 86400 else (
                    f'{elapsed // 3600}h' if elapsed >= 3600 else f'{elapsed // 60}m')
                if _needs_you_candidate(row, afk_answered) and (row['kind'] != 'notice' or _actionable_notice(row)):
                    cards.append(f'{ident} · {age} · {question}')
                source = row['source']
                if (row['kind'] == 'question' and not is_ship_confirm(row)
                        and ((source.get('role_seat') or {}).get('role') == 'director'
                             or row['thread'].get('task') == 'Director')):
                    asks.append(f'{ident} · {question}')
            if not verified_answer_evidence(row):
                continue
            at, answer = row['answered_at'], row['answer']
            if not answer:
                continue
            if 0 <= now - at <= window:
                update = row['answer_source']['update_id']
                updates.add(update)
                answers.append((at, update, f'{ident} · {short_time(at, now)} · {answer}'))
            if row.get('kind') == 'decision' or is_ship_confirm(row):
                refusal = ship_confirm_refusal if is_ship_confirm(row) else confirm_refusal
                if refusal(row, state, now) is None:
                    authorizations.append((at, ident, f"{ident} · {row['reference']} · {answer}"))
    for entry in ingress or ():
        if (entry.get('kind') not in ('message', 'edited_message')
                or entry.get('explanation_only') or entry.get('forwarded') is not False
                or entry.get('via_bot') is not False):
            continue
        update, words = entry.get('update_id'), entry.get('owner_words')
        at = entry.get('date') or entry.get('recorded')
        if (type(update) is not int or update in updates or not isinstance(words, str) or not words.strip()
                or words.lstrip().startswith('/') or type(at) not in (int, float) or not 0 <= now - at <= window):
            continue
        answers.append((at, update, f'Telegram {update} · {short_time(at, now)} · {words}'))
    # A partial recent-words read retains the available items and signals the gap.
    return {
        'open_cards': None if rows is None else bounded_items(cards),
        'recent_words': {**bounded_items([item for _, _, item in sorted(answers, reverse=True)]),
                         'partial': not recent_available},
        'authorizations': None if rows is None else bounded_items(
            [item for _, _, item in sorted(authorizations, reverse=True)]),
        'open_asks': None if rows is None else bounded_items(asks),
    }


def find_prior_answers(rows, ingress_entries, *, reference, question, options=(), option_labels=(),
                       parts=(), now) -> list[dict]:
    """Return earlier j3w1 answers from the last 14 days sharing an exact match key, newest first."""
    from om_shared_fmt import short_time
    from om_work.parts import part_texts

    extra_parts = tuple(part_texts(parts)) if parts else ()
    query_keys = extract_prior_answer_keys(
        reference=reference,
        text_values=(reference, question, *extra_parts),
        options=options,
        option_labels=option_labels,
    )
    if not query_keys:
        return []
    cutoff = now - PRIOR_ANSWER_WINDOW_S
    matches: list[dict] = []
    seen_updates: set[int] = set()

    for row in rows or ():
        if not verified_answer_evidence(row):
            continue
        answered_at = row['answered_at']
        if answered_at < cutoff:
            continue
        answer_text = row.get('answer')
        if not isinstance(answer_text, str) or not answer_text.strip():
            continue
        cand_keys = extract_prior_answer_keys(
            reference=row.get('reference') or '',
            text_values=(row.get('reference') or '', row.get('question') or '', answer_text),
            options=row.get('options') or (),
            option_labels=row.get('option_labels') or (),
        )
        ans_opt_key = _normalize_option_key(answer_text)
        if ans_opt_key is not None:
            cand_keys.add(ans_opt_key)
        shared = sorted(query_keys & cand_keys)
        if not shared:
            continue
        uid = row['answer_source']['update_id']
        seen_updates.add(uid)
        has_ref = any(k.startswith('reference:') for k in shared)
        has_issue = any(k.startswith('issue:') for k in shared)
        has_option = any(k.startswith('option:') for k in shared)
        strength = 'strong' if (has_ref or (has_issue and has_option)) else 'advisory'
        matches.append({
            'answer': answer_text,
            'at': answered_at,
            'time': short_time(answered_at, now),
            'source': f"card {row['id']} (Telegram update {uid})",
            'source_kind': 'card',
            'request_id': row['id'],
            'update_id': uid,
            'reference': row.get('reference'),
            'matched_keys': shared,
            'match_strength': strength,
        })

    for entry in ingress_entries or ():
        if (not isinstance(entry, dict)
                or entry.get('kind') not in ('message', 'edited_message')
                or entry.get('explanation_only') is True
                or entry.get('forwarded') is not False
                or entry.get('via_bot') is not False):
            continue
        uid = entry.get('update_id')
        if type(uid) is int and uid in seen_updates:
            continue
        words = entry.get('owner_words')
        if not isinstance(words, str) or not words.strip() or words.lstrip().startswith('/'):
            continue
        at = entry.get('date') if type(entry.get('date')) in (int, float) and entry['date'] > 0 else entry.get('recorded')
        if type(at) not in (int, float) or not math.isfinite(at) or at < cutoff:
            continue
        cand_keys = extract_prior_answer_keys(text_values=(words,))
        shared = sorted(query_keys & cand_keys)
        if not shared:
            continue
        matches.append({
            'answer': words,
            'at': at,
            'time': short_time(at, now),
            'source': f'Telegram message (update {uid})' if type(uid) is int else 'Telegram message',
            'source_kind': 'telegram',
            'update_id': uid if type(uid) is int else None,
            'matched_keys': shared,
            'match_strength': 'advisory',
        })

    matches.sort(key=lambda item: (0 if item['match_strength'] == 'strong' else 1, -item['at'], -(item.get('update_id') or 0)))
    return matches


def coordinator_exception_prompt(project, task):
    """Bind the owner-visible question and its stable reference to a coordinator worktree."""
    return (f'coordinator-exception:{task}',
            f'Approve a non-Codex coordinator for {project}/{task}?')


def phone_start_shape(reference, revision, content, expires_in_s):
    return (reference == FOLD_START_REFERENCE and content in PHONE_START_CONTENTS
            and expires_in_s == PHONE_START_SECONDS and isinstance(revision, str)
            and re.fullmatch(r'[0-9a-f]{32}', revision) is not None)


def phone_start_row(row):
    return (phone_start_shape(row.get('reference'), row.get('revision'), row.get('content'), row.get('expires_in_s'))
            and row['kind'] == 'question' and row['thread']['route'] == 'standalone'
            and row['source'].get('kind') == 'orca' and row['source'].get('answer_run')
            and not row.get('answer_in_tab'))


def text(value, limit=2400):
    if (not isinstance(value, str) or not 0 < len(value.strip()) <= limit
            or any((ord(ch) < 32 and ch not in '\n\t') or 0xD800 <= ord(ch) <= 0xDFFF for ch in value)
            or credential_literals(value)):
        raise Refused('Expected bounded nonsecret text; use the existing protected input handler for secrets.')
    return value.strip()


ISSUE_NUMBER = re.compile(r'(?<![\w#&])#\d+\b')
ISSUE_SHORT_NAME = re.compile(r'[ \t]+\([^()\n]*[^()\s][^()\n]*\)')
OLD_LEAD_NAME = re.compile(r'\bCE\s+lead\b', re.IGNORECASE)
OWNER_EXECUTION_REQUEST = re.compile(
    r'(?:^|[\n.!?;:]\s*|\b(?:can|could|would|will)\s+you\s+|\bplease\s+|\byou\s+(?:must|need to|should)\s+)'
    r'[ \t]*(?:[-*•]\s+|\d+[.)]\s+)?(?:please\s+)?(?:then\s+)?'
    r'(?:merge\b|(?:run|execute|paste|type)\s+(?:'
    r'`(?!(?:DRAINED|REPLACE)`)[^`\n]+`|(?:a |the |this |following )*(?:shell |terminal )?commands?\b|'
    r'(?:sudo|omctl|pod|orca|git|gh|ssh|bash|sh|zsh|cd|ls|curl|python3?|systemctl|make|npm|pnpm)\b|'
    r'(?:\./|~/|/usr/|/bin/)))',
    re.IGNORECASE,
)
CARD_SHELL_BLOCK = re.compile(r'(?:^|\n)[ \t]*(?:`{3}(?:shell|console|bash|sh|zsh)\b|\$\s+\S)', re.IGNORECASE)
OWNER_EXECUTION_GUIDANCE = ('Use a Workboard owner step for a shell command. '
                            'Send merges through the repository delivery workflow.')


def check_owner_wording(visible, *, card=False, execution_text=None):
    """Reject wording that needs correction before it reaches j3w1."""
    if fix := next(owner_wording_fixes(visible, card=card, execution_text=execution_text), None):
        raise Refused(fix)


def owner_wording_fixes(visible, *, card=False, execution_text=None):
    if any(not ISSUE_SHORT_NAME.match(visible, issue.end()) for issue in ISSUE_NUMBER.finditer(visible)):
        yield 'Give every issue number a short name in parentheses.'
    if OLD_LEAD_NAME.search(visible):
        yield 'Use OS lead.'
    if card and (OWNER_EXECUTION_REQUEST.search(visible)
                 or execution_text and OWNER_EXECUTION_REQUEST.search(execution_text)
                 or CARD_SHELL_BLOCK.search(visible)):
        yield OWNER_EXECUTION_GUIDANCE


def _check_new_card_wording(visible, wire, options, parts):
    if item := next(card_wording_fixes(visible, wire, options, parts), None):
        raise Refused(item[1])


def card_wording_fixes(visible, wire, options, parts, *, append=False):
    execution = None
    if wire is not None:
        # Use the rendered tags, so a run request followed by a code span is visible to the check.
        execution = html.unescape(
            re.sub(r'</?[bi]>|<blockquote expandable>|</blockquote>', '', wire)
            .replace('<code>', '`').replace('</code>', '`')
        )
    if visible is not None and not append:
        for fix in owner_wording_fixes(visible, card=True, execution_text=execution):
            yield 'Question', fix
    for number, option in enumerate(options, 1):
        for fix in post_format_fixes(option, option):
            yield f'Option {number}', fix
        for fix in owner_wording_fixes(option, card=True):
            yield f'Option {number}', fix
    if parts is not None:
        from om_work.parts import part_texts

        for number, part in enumerate(parts, 1):
            if part and part['kind'] == 'command' and part['text'] not in ('DRAINED', 'REPLACE'):
                yield f'Part {number}', OWNER_EXECUTION_GUIDANCE
        for number, part in enumerate(parts, 1):
            if part and part['kind'] == 'instruction':
                for fix in post_format_fixes(part['text'], part['text']):
                    yield f'Part {number}', fix
        for number, part in enumerate(parts, 1):
            for piece in part_texts([part] if part else []):
                for fix in owner_wording_fixes(piece, card=True):
                    yield f'Part {number}', fix


OWNER_HTML_ENTITY = re.compile(r'&(?:[A-Za-z][A-Za-z0-9]{1,31}|#[0-9]{1,7}|#[xX][0-9A-Fa-f]{1,6});')
HEADING_WIDTH_LIMIT = 268
HEADING_STATUS_ICONS = (
    '🟡', '🔵', '👀', '⛔', '✅', '❌', 'ℹ️', '❓', '✏️', '⌛', '🚫', '📦', '📥', '⚠️',
)
_HEADING_LINE_BREAKS = frozenset('\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029')


def find_html_entity(value: str) -> str | None:
    """Return the first HTML character entity (e.g. &quot; or &#39;) in value, or None (#938)."""
    for match in OWNER_HTML_ENTITY.finditer(value):
        entity = match.group(0)
        if html.unescape(entity) != entity:
            return entity
    return None


def heading_width(heading: str) -> int:
    """Approximate bold 16sp heading width, including the leading icon and its space (#493, #938)."""
    return 22 + sum(5 if char == ' ' else 6 if char in "ilI!.,:;|'ftrj·"
                    else 16 if char in 'MW@%' else 11 if char.isascii() and char.isupper()
                    else 9 if char.isascii() else 20 for char in heading)


def heading_fits(heading: str) -> bool:
    """Whether heading fits inside a narrow Telegram card title without folding to 'OS · Notice'."""
    return (heading_width(heading) <= HEADING_WIDTH_LIMIT and not any(
        char in _HEADING_LINE_BREAKS or unicodedata.category(char).startswith('C') for char in heading))


def heading_width_warning(visible_text: str) -> str | None:
    """Return a style warning when line 1 of visible_text is too wide for a card heading, else None (#938)."""
    if not isinstance(visible_text, str):
        return None
    first = next((line.strip() for line in visible_text.splitlines() if line.strip()), '')
    if not first:
        return None
    candidate = first
    for icon in HEADING_STATUS_ICONS:
        if candidate.startswith(icon + ' '):
            candidate = candidate[len(icon) + 1:].strip()
            break
    width = heading_width(candidate)
    if width <= HEADING_WIDTH_LIMIT:
        return None
    return (
        f'line 1 is too wide for a card heading (width {width} > {HEADING_WIDTH_LIMIT}); '
        f'keep line 1 within width {HEADING_WIDTH_LIMIT} so it stays a bold heading instead of folding under "OS · Notice"'
    )


POST_BACKTICK_CODE = re.compile(
    r'(?m:^[ \t]*\x60{3}[^\n]*\n[\s\S]*?^[ \t]*\x60{3}[ \t]*$)'
    r'|(?<!\x60)\x60[^\x60\n]+\x60(?!\x60)')
POST_TAG_NAME = re.compile(r'</?([A-Za-z][A-Za-z0-9_.:-]*)(?=\s|/?>)')
POST_MARKDOWN_BOLD = re.compile(r'(?<![0-9A-Za-z_/])(\*\*|__)(?=\S)[^\r\n]+?(?<!\s)\1(?![0-9A-Za-z_/])')
UNBALANCED_MARKDOWN_BOLD = re.compile(r'(?<![0-9A-Za-z_/)])\*\*|\*\*(?![0-9A-Za-z_(/])')
POST_MARKDOWN_HEADING = re.compile(r'(?m)^[ \t]*#{1,6}[ \t]+\S')
POST_QUESTION_HEADING = re.compile(r'(?:[^\x00-\x7f\s<>]+\s+)?<b>[^<>]+</b>(?:\s+[·—–-]\s+\S.*)?')
POST_PLAN_SO_FAR_HEADING = re.compile(
    r'^(?:[^\x00-\x7f\s<>]+\s+)?Plan so far(?:\s*[·—–:-]\s*\S.*|\s+v\d+(?:\.\d+)*\b.*)?\Z',
    re.IGNORECASE,
)
POST_PLAN_SO_FAR_WIRE_HEADING = re.compile(
    r'^(?:[^\x00-\x7f\s<>]+\s+)?<b>(?:[^\x00-\x7f\s<>]+\s+)?Plan so far'
    r'(?:\s*[·—–:-]\s*[^<>]*\S|\s+v\d+(?:\.\d+)*\b[^<>]*)?\s*</b>'
    r'(?:\s*[·—–:-]\s*[^<>]*\S|\s+v\d+(?:\.\d+)*\b[^<>]*)?\Z',
    re.IGNORECASE,
)
POST_PLAN_TLDR = re.compile(
    r'^(?:[^\x00-\x7f\s<>]+\s+)?<b>(?:[^\x00-\x7f\s<>]+\s+)?TL;DR'
    r'(?:\s*[:—–·-]\s*[^<>]*|\s+\([^<>]+\))?\s*</b>'
    r'(?:(?:\s*[:—–·-]\s*|\s+)(?:[^<>]|<(?:b|i|code)>[^<>]*</(?:b|i|code)>)*)?\Z',
    re.IGNORECASE,
)
POST_OM_RELEASE_HEADING = re.compile(r'[^\w\n]*OS \d+\.\d+\.\d+\b')
#: The count of finished folders, branches and tabs still there; above 0 the same line names them (#1316).
POST_STILL_THERE = re.compile(r'(?m)^[^\w\n]*Finished but still there: (?:0(?![\w.,]*\w)|[1-9]\d*(?:[ \t]*[—–:(]|[ \t]+--?)[^\w\n]*\w)')
_POST_BLANK_LINE = re.compile(r'\r?\n[ \t]*\r?\n')
_CARD_SUBJECT = re.compile(r'(?:[^\x00-\x7f\s<>]+\s+)?<b>[^<>]+</b>')
_CARD_CHOICE_PROSE = re.compile(r'\b(?:options|choices)\s*:', re.IGNORECASE)
_POST_REF_DEF_LINE = re.compile(
    r'^[ \t]{0,3}\[(?!\s*\])((?:[^\[\]\r\n]|\r?\n(?![ \t]*\r?\n))+)\]:[ \t]*(?:\r?\n[ \t]*)?'
    r'(<[^<>\r\n]+>|\S+)(?:[ \t]+(?:"[^"\r\n]*"|\'[^\'\r\n]*\'|\([^)\r\n]*\)))?[ \t]*$',
    re.MULTILINE,
)
_POST_REF_DEF_URL = re.compile(r'^(?:<?(?:https?://|mailto:|tg://)|<[^<>\s]+>)', re.IGNORECASE)
_OWNER_HTML_LITERAL_ESCAPE = re.compile(r'\\([<>&\\])')
_OWNER_HTML_BACKSLASH_RUN = re.compile(r'\\+')


def _preceded_by_odd_backslashes(value: str, pos: int) -> bool:
    count = 0
    idx = pos - 1
    while idx >= 0 and value[idx] == '\\':
        count += 1
        idx -= 1
    return bool(count & 1)


def _iter_owner_html_tokens(value: str, *, literal_escapes: bool = False):
    if not literal_escapes:
        yield from OWNER_HTML_TOKEN.finditer(value)
        return
    pos = 0
    n = len(value)
    while pos < n:
        match = OWNER_HTML_TOKEN.search(value, pos)
        if match is None:
            break
        if _preceded_by_odd_backslashes(value, match.start()):
            pos = match.start() + 1
            continue
        yield match
        pos = match.end()


def plain_owner_html_fix(value: str) -> str | None:
    for token in _iter_owner_html_tokens(value):
        word = token[0]
        if word.endswith('>') and (OWNER_HTML_TAG_NAME.match(word) or OWNER_HTML_BLOCKQUOTE_NAME.match(word)):
            return 'Add --html to use Telegram HTML tags.'
    return None


def _parse_owner_html(value: str, *, literal_escapes: bool = False, allow_blockquote: bool = False):
    tokens = list(_iter_owner_html_tokens(value, literal_escapes=literal_escapes))
    stack, formatted, code_spans = [], set(), []
    blockquote_count = 0
    blockquote_children = []
    for index, token in enumerate(tokens):
        word = token[0]
        name = OWNER_HTML_TAG_NAME.match(word)
        if not name and allow_blockquote:
            name = OWNER_HTML_BLOCKQUOTE_NAME.match(word)
        if not name:
            continue
        closing, tag = name[1], name[2].lower()
        if tag == 'blockquote':
            # Inside an active <code> span, blockquote tags are literal code characters.
            if any(t == 'code' and s is not None for t, s in stack):
                continue
            if closing:
                if not word.endswith('>'):
                    continue
                for depth in range(len(stack) - 1, -1, -1):
                    if stack[depth][0] != 'blockquote':
                        continue
                    _, start = stack.pop(depth)
                    if start is not None and not stack and word == '</blockquote>':
                        formatted.update((start, index))
                        for c_start, c_end, is_code in blockquote_children:
                            formatted.update((c_start, c_end))
                            if is_code:
                                code_spans.append((tokens[c_start].start(), tokens[c_end].end()))
                        blockquote_count += 1
                    blockquote_children.clear()
                    break
            elif not word.endswith('/>'):
                start = index if (not stack and blockquote_count == 0 and word == '<blockquote expandable>') else None
                if start is not None:
                    blockquote_children.clear()
                stack.append(('blockquote', start))
            continue
        if closing:
            if not word.endswith('>'):
                continue
            for depth in range(len(stack) - 1, -1, -1):
                if stack[depth][0] != tag:
                    continue
                # Keep any crossed openers until their own close so their contents stay literal.
                _, start = stack.pop(depth)
                if start is not None and word == f'</{tag}>':
                    if not stack:
                        formatted.update((start, index))
                        if tag == 'code':
                            code_spans.append((tokens[start].start(), token.end()))
                    elif len(stack) == 1 and stack[0][0] == 'blockquote' and stack[0][1] is not None:
                        blockquote_children.append((start, index, tag == 'code'))
                break
        elif not word.endswith('/>'):
            # Even incomplete openers own a close. Only exact top-level (or direct blockquote-child) openers can render.
            in_valid_bq = len(stack) == 1 and stack[0][0] == 'blockquote' and stack[0][1] is not None
            start = index if ((not stack or in_valid_bq) and word == f'<{tag}>') else None
            stack.append((tag, start))
    return tokens, formatted, code_spans


def _strip_post_code(value: str, *, literal_escapes: bool = False, allow_blockquote: bool = False) -> str:
    _, _, code_spans = _parse_owner_html(value, literal_escapes=literal_escapes, allow_blockquote=allow_blockquote)
    parts = []
    pos = 0
    for start, end in code_spans:
        parts.append(POST_BACKTICK_CODE.sub(' ', value[pos:start]))
        parts.append(' ')
        pos = end
    parts.append(POST_BACKTICK_CODE.sub(' ', value[pos:]))
    return ''.join(parts)


def _norm_md_ref(label: str) -> str:
    return ' '.join(label.split()).casefold()


def _has_markdown_link(prose: str) -> bool:
    defined_refs = set()
    def_spans = []
    for match in _POST_REF_DEF_LINE.finditer(prose):
        if _POST_REF_DEF_URL.match(match.group(2)):
            return True
        defined_refs.add(_norm_md_ref(match.group(1)))
        def_spans.append((match.start(), match.end()))

    stack = []
    n = len(prose)
    for i, ch in enumerate(prose):
        if ch == '[':
            stack.append(i)
        elif ch == ']' and stack:
            start = stack.pop()
            label = prose[start + 1:i]
            if _POST_BLANK_LINE.search(label):
                continue
            nxt = prose[i + 1] if i + 1 < n else ''
            if nxt == '(':
                depth = 1
                j = i + 2
                while j < n and depth > 0:
                    if prose[j] == '(':
                        depth += 1
                    elif prose[j] == ')':
                        depth -= 1
                    elif prose[j] == '\n' and (
                        (j + 1 < n and prose[j + 1] == '\n')
                        or (j + 2 < n and prose[j + 1] == '\r' and prose[j + 2] == '\n')
                    ):
                        break
                    j += 1
                if depth == 0 and not _POST_BLANK_LINE.search(prose[i + 2:j - 1]):
                    return True
            elif defined_refs and label.strip() and not any(s <= start and i < e for s, e in def_spans):
                if nxt == '[':
                    end_ref = prose.find(']', i + 2)
                    if end_ref != -1:
                        ref = prose[i + 2:end_ref]
                        if '[' not in ref and not _POST_BLANK_LINE.search(ref):
                            key = _norm_md_ref(label) if ref == '' else (_norm_md_ref(ref) if ref.strip() else '')
                            if key and key in defined_refs:
                                return True
                if _norm_md_ref(label) in defined_refs:
                    return True
    return False


def owner_html_markdown_bold(value, *, include_incomplete=False, literal_escapes=False, allow_blockquote=False):
    prose = _strip_post_code(value, literal_escapes=literal_escapes, allow_blockquote=allow_blockquote)
    return bool(POST_MARKDOWN_BOLD.search(prose) or (
        include_incomplete and UNBALANCED_MARKDOWN_BOLD.search(prose)))


def _check_expandable_blockquote(value: str, prose: str, *, literal_escapes: bool = False) -> None:
    """Validate an optional single top-level <blockquote expandable>...</blockquote> block (#1018)."""
    bq_tokens = [
        token for token in _iter_owner_html_tokens(prose, literal_escapes=literal_escapes)
        if OWNER_HTML_BLOCKQUOTE_NAME.match(token[0])
    ]
    if not bq_tokens:
        return

    open_count = 0
    close_count = 0
    for token in bq_tokens:
        word = token[0]
        if word == '<blockquote expandable>':
            open_count += 1
        elif word == '</blockquote>':
            close_count += 1
        else:
            raise Refused('Use exact <blockquote expandable>...</blockquote> for folded details.')
    if open_count > 1 or close_count > 1:
        raise Refused('Use at most one <blockquote expandable>...</blockquote> block per message.')
    if open_count != 1 or close_count != 1:
        raise Refused(
            'Close <blockquote expandable> with </blockquote>.'
            if open_count else 'Use one balanced <blockquote expandable>...</blockquote> block.'
        )

    stack = []
    for token in _iter_owner_html_tokens(prose, literal_escapes=literal_escapes):
        word = token[0]
        if word == '<blockquote expandable>':
            if stack:
                raise Refused('<blockquote expandable> cannot be nested inside another tag.')
            stack.append('blockquote')
            continue
        if word == '</blockquote>':
            if not stack:
                raise Refused('Use one balanced <blockquote expandable>...</blockquote> block.')
            if stack[-1] != 'blockquote':
                raise Refused('Tags inside <blockquote expandable> must close before </blockquote>.')
            stack.pop()
            continue
        name = OWNER_HTML_TAG_NAME.match(word)
        if not name:
            continue
        closing, tag = name[1], name[2].lower()
        if closing:
            if not word.endswith('>'):
                continue
            for depth in range(len(stack) - 1, -1, -1):
                if stack[depth] == tag:
                    if 'blockquote' in stack:
                        if depth < stack.index('blockquote'):
                            raise Refused('Tags inside <blockquote expandable> must close before </blockquote>.')
                        if word != f'</{tag}>':
                            raise Refused('<blockquote expandable> may contain only flat <b>, <i> and <code> tags.')
                    stack.pop(depth)
                    break
        elif not word.endswith('/>'):
            if 'blockquote' in stack and (len(stack) >= 2 or word != f'<{tag}>'):
                raise Refused('<blockquote expandable> may contain only flat <b>, <i> and <code> tags.')
            stack.append(tag)

    tokens, formatted, _ = _parse_owner_html(value, literal_escapes=literal_escapes, allow_blockquote=True)
    bq_open = next((tokens[i] for i in sorted(formatted) if tokens[i][0] == '<blockquote expandable>'), None)
    bq_close = next((tokens[i] for i in sorted(formatted) if tokens[i][0] == '</blockquote>'), None)
    if bq_open is None or bq_close is None:
        raise Refused('Use one balanced <blockquote expandable>...</blockquote> block.')
    before_raw = value[:bq_open.start()].lstrip('\r\n')
    if '\n' not in before_raw:
        raise Refused('<blockquote expandable> cannot appear on line 1; put a heading or summary line first.')
    first_line_raw = before_raw.split('\n', 1)[0]
    if not re.sub(r'</?(?:b|i|code)>', '', first_line_raw).strip():
        raise Refused('<blockquote expandable> cannot appear on line 1; put a heading or summary line first.')
    inner_raw = value[bq_open.end():bq_close.start()]
    if not re.sub(r'</?(?:b|i|code)>', '', inner_raw).strip():
        raise Refused('<blockquote expandable> must contain text.')


def check_post_format(value, visible, *, wire=None, kind=None, literal_escapes=False, allow_blockquote=False):
    """Apply the fixed refusal rules only when admitting a new authored post."""
    fixes = post_format_fixes(value, visible, wire=wire, kind=kind, literal_escapes=literal_escapes,
                              allow_blockquote=allow_blockquote)
    if fix := next(fixes, None):
        raise Refused(fix)


def post_format_fixes(value, visible, *, wire=None, kind=None, literal_escapes=False, allow_blockquote=False):
    prose = _strip_post_code(value, literal_escapes=literal_escapes, allow_blockquote=allow_blockquote)
    allowed = ('b', 'i', 'code')
    guidance = 'Use only <b>, <i> and <code>.'
    if allow_blockquote:
        allowed += ('blockquote',)
        guidance = 'Use only <b>, <i>, <code> and one <blockquote expandable>.'
        try:
            _check_expandable_blockquote(value, prose, literal_escapes=literal_escapes)
        except Refused as error:
            yield str(error)
    unsupported = set()
    for token in _iter_owner_html_tokens(prose, literal_escapes=literal_escapes):
        tag = POST_TAG_NAME.match(token[0])
        if tag and token[0].endswith('>') and tag[1].lower() not in allowed:
            if tag[1].lower() not in unsupported:
                unsupported.add(tag[1].lower())
                yield f'Unsupported HTML tag <{tag[1]}>. {guidance}'
    if _has_markdown_link(prose):
        yield 'Markdown links such as [text](url) do not render. Use plain text and the URL.'
    if wire is not None and POST_MARKDOWN_BOLD.search(prose):
        yield 'Use <b>...</b> instead of Markdown ** or __ in --html.'
    if wire is not None and POST_MARKDOWN_HEADING.search(prose):
        yield 'Use <b>...</b> instead of Markdown headings in --html.'

    lines = visible.splitlines()
    first_visible = next((line.strip() for line in lines if line.strip()), '')
    first_wire = next((line.strip() for line in wire.splitlines() if line.strip()), '') if wire else ''
    if kind in ('notice', 'release_notice') or (
            kind == 'question' and (len(lines) > 1 or POST_QUESTION_HEADING.fullmatch(first_wire))):
        if warning := heading_width_warning(visible):
            yield warning + ' (docs/agents/HERMES.md#telegram-text-standard).'
    if kind == 'release_notice':
        last = value.strip().splitlines()[-1]
        if wire is None or not (last.startswith('<i>') and last.endswith('</i>')):
            yield 'End the release notice with a line that starts with <i> and ends with </i>.'
        if POST_OM_RELEASE_HEADING.match(first_visible) and not POST_STILL_THERE.search(visible):
            yield ('Add the line "Finished but still there: N" to an OS release notice, and when N is '
                   'above 0 name each one on that line after a dash, colon or bracket (docs/agents/HERMES.md#release-notice).')
    if kind == 'plan_so_far' or (kind in (None, 'notice') and POST_PLAN_SO_FAR_HEADING.match(first_visible)):
        wire_lines = [line.strip() for line in wire.splitlines() if line.strip()] if wire else []
        if not wire_lines or not POST_PLAN_SO_FAR_WIRE_HEADING.fullmatch(wire_lines[0]):
            yield (
                'Start Plan so far with a bold Plan so far heading on line 1 '
                '(docs/agents/HERMES.md#plan-so-far).'
            )
        if len(wire_lines) < 2 or not POST_PLAN_TLDR.fullmatch(wire_lines[1]):
            yield (
                'Start Plan so far with a bold TL;DR directly below the heading '
                '(docs/agents/HERMES.md#plan-so-far).'
            )


def card_shape_fixes(visible, wire):
    """The authored What section uses a subject, a TL;DR, then short paragraphs."""
    wire_parts = _POST_BLANK_LINE.split(wire.strip()) if wire else []
    if not wire_parts or not _CARD_SUBJECT.fullmatch(wire_parts[0].strip()):
        yield 'Start the card with a short bold subject on line 1 and a blank line. Use --html with <b>Subject</b>.'
    if len(wire_parts) < 2 or not POST_PLAN_TLDR.fullmatch(wire_parts[1].strip().split('\n')[0]):
        yield 'Put a bold <b>TL;DR</b> on its own summary line after the subject and blank line.'
    yield from card_paragraph_fixes(visible)
    if _CARD_CHOICE_PROSE.search(visible):
        yield 'Put choices in separate --option or --decision-option flags and keep the question for context.'


def card_paragraph_fixes(visible):
    paragraphs = [part.strip() for part in _POST_BLANK_LINE.split(visible.strip())]
    for number, paragraph in enumerate(paragraphs, 1):
        if len(paragraph) > 300 or len(paragraph.splitlines()) > 4:
            yield f'What paragraph {number} exceeds 300 characters or 4 lines. Split it with blank lines.'


def card_choice_line_fix(option, number):
    if len(option.splitlines()) > 1:
        return f'Option {number} must be a single short line. Use a separate option flag for each choice.'


def card_format_fixes(question, visible, wire, options, parts, *, append=False, phone_start=False,
                      allow_blockquote=False):
    """Collect the refusals shared by local preflight and fresh CLI card admission."""
    if visible is not None and not (append or phone_start):
        yield from post_format_fixes(question, visible, wire=wire, kind='question', allow_blockquote=allow_blockquote)
    if not append:
        for number, option in enumerate(options, 1):
            if fix := card_choice_line_fix(option.strip(), number):
                yield fix
    for field, fix in card_wording_fixes(visible, wire, options, parts, append=append):
        yield fix if field == 'Question' else f'{field}: {fix}'
    if visible is not None and not (append or phone_start):
        yield from card_shape_fixes(visible, wire)
    for number, part in enumerate(parts or (), 1):
        if part and part['kind'] == 'instruction':
            for fix in card_paragraph_fixes(part['text']):
                yield f'Part {number}: {fix}'



_OWNER_URL = re.compile(r'https?://\S+')
_OWNER_FILE_PATH = re.compile(r'(?<![\w:/.-])(?:kit|tests|docs|tools|machines)/[A-Za-z0-9_./-]+')
_OWNER_LINE_RANGE = re.compile(
    r'(?<![\w/.-])(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.'
    r'(?:py|sh|js|mjs|ts|tsx|json|yaml|yml|md|html|css|sql|toml|cfg|ini|service|timer|conf)'
    r':\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*\b'
)
_OWNER_MID_WORD_CUT = re.compile(r'(?:[A-Za-z0-9_=(/\\-])(?:…|\.\.\.)(?=\s|$)')


def owner_text_style_warnings(visible_text: str) -> list[str]:
    """Return non-blocking send-time style warnings for file paths, line ranges, or mid-word cuts (#953)."""
    if not isinstance(visible_text, str) or not visible_text.strip():
        return []
    plain = _OWNER_URL.sub('', visible_text)
    warnings = []
    if _OWNER_FILE_PATH.search(plain) or _OWNER_LINE_RANGE.search(plain):
        warnings.append(
            'text contains a file path or line range; use plain words and leave file paths on the Workboard'
        )
    if _OWNER_MID_WORD_CUT.search(plain):
        warnings.append(
            'text appears cut mid-word with an ellipsis; write complete plain sentences'
        )
    return warnings


def _decode_owner_html_literal(words: str) -> str:
    return _OWNER_HTML_LITERAL_ESCAPE.sub(r'\1', words)


def _escape_owner_html_literal(words: str, *, before_tag: bool = False) -> str:
    """Escape backslashes in plain text so render_owner_html(..., literal_escapes=True) keeps it literal."""
    if '\\' not in words:
        return words
    end = len(words)

    def repl(match: re.Match[str]) -> str:
        run = match.group(0)
        next_ch = words[match.end()] if match.end() < end else ('<' if before_tag else '')
        if len(run) == 1 and next_ch not in ('<', '>', '&'):
            return run
        return run * 2

    return _OWNER_HTML_BACKSLASH_RUN.sub(repl, words)


def owner_html_allows_blockquote(row) -> bool:
    """Return True only for a stored ordinary HTML question admitted with an expandable blockquote."""
    return (
        isinstance(row, dict)
        and row.get('html') is True
        and row.get('html_blockquote') is True
        and row.get('kind') == 'question'
        and not row.get('decision')
        and not row.get('answer_in_tab')
        and not row.get('followup_of')
        and not phone_start_row(row)
    )


def render_owner_html(value, limit=2400, *, literal_escapes=False, allow_blockquote=False):
    """Return Telegram HTML and its exact visible text for an opted-in message of at most `limit` characters."""
    tokens, formatted, _ = _parse_owner_html(
        value, literal_escapes=literal_escapes, allow_blockquote=allow_blockquote,
    )
    wire, visible = [], []

    def append_literal(words):
        plain = _decode_owner_html_literal(words) if literal_escapes else words
        wire.append(html.escape(plain, quote=False))
        visible.append(plain)

    pos = 0
    for index, token in enumerate(tokens):
        append_literal(value[pos:token.start()])
        pos = token.end()
        word = token[0]
        if index in formatted:
            wire.append(word)
        else:
            append_literal(word)
    append_literal(value[pos:])
    shown = ''.join(visible)
    text(shown, limit)  # Reject empty formatting and recheck credentials split across tags.
    return ''.join(wire), shown


# Single-backtick code spans (never part of a ``` fence) and tight **bold** pairs. A bold pair converts only
# when its opening ** follows no ASCII word character, '/', ')' or '*' and its closing ** precedes no ASCII
# word character or '/', so 2**8, f(**opts), (1+r)**(-n) and a/**/b/** keep their asterisks. Chinese and accented
# letters are not word characters here, so 请确认**这个**吗 converts as it always did.
MARKDOWN_PAIR = re.compile(
    r'(?<!`)`([^`\n]+)`(?!`)|(?<![0-9A-Za-z_/)*])\*\*([^*`\s](?:[^*`\n]*[^*`\s])?)\*\*(?![0-9A-Za-z_/])')


def markdown_to_owner_html(value, limit=2400, *, literal_escapes=False):
    """Turn balanced **bold** and `code` pairs into the --html tags; None means send the text literally.

    It never refuses: unbalanced markers stay literal, and when the tags would not show exactly the same
    words (a raw <b>, <i> or <code> tag, an opaque tag or comment, an oversize result) nothing converts.
    """
    parts, visible, pos = [], [], 0
    for pair in MARKDOWN_PAIR.finditer(value):
        before = value[pos:pair.start()]
        inner = pair[1] if pair[1] is not None else pair[2]
        tag = 'code' if pair[1] is not None else 'b'
        if literal_escapes:
            parts.append(_escape_owner_html_literal(before, before_tag=True))
            parts.append(f'<{tag}>{_escape_owner_html_literal(inner, before_tag=True)}</{tag}>')
        else:
            parts.append(before)
            parts.append(f'<{tag}>{inner}</{tag}>')
        visible.append(before)
        visible.append(inner)
        pos = pair.end()
    if not pos or find_html_entity(value) is not None:
        return None
    tail = value[pos:]
    parts.append(_escape_owner_html_literal(tail) if literal_escapes else tail)
    visible.append(tail)
    converted = ''.join(parts)
    try:
        text(converted, limit)
        expected = ''.join(visible)
        if (render_owner_html(converted, limit, literal_escapes=literal_escapes, allow_blockquote=False)[1] != expected
                or render_owner_html(converted, limit, literal_escapes=literal_escapes, allow_blockquote=True)[1] != expected):
            return None
    except Refused:
        return None
    return converted


def placeholder_question(question):
    words = question.strip()
    return len(words) < 10 or words.strip(' .?!<>[]').casefold() in ('question', 'reference', 'todo', 'tbd')


def _legacy_card_stub():
    # 5.0.74 skips this status, cannot look up the real card, and cannot prove it for reply pickup.
    return {'nonce': '', 'status': 'not_required'}


def decision_button(option, label, recommended):
    return ('★ ' if recommended else '') + ('⚠ ' if label == 'Risky' else '') + option


def validate_decision_options(options, labels, recommend, exact_first):
    if fix := next(decision_option_fixes(options, labels, recommend, exact_first), None):
        raise Refused(fix)


def decision_option_fixes(options, labels, recommend, exact_first):
    if not isinstance(labels, (list, tuple)):
        yield 'Give every decision choice one label from ' + ', '.join(DECISION_LABELS) + '.'
        return
    if not 2 <= len(options) <= 4 or len(labels) != len(options) or any(label not in DECISION_LABELS for label in labels):
        yield 'Give every decision choice one label from ' + ', '.join(DECISION_LABELS) + '.'
    if type(recommend) is not int or not 0 <= recommend < len(options):
        yield 'A decision requires --recommend for one of its choices.'
    elif any(label == 'Recommended' and index != recommend for index, label in enumerate(labels)):
        yield 'A Recommended label must match --recommend.'
    if type(exact_first) is not bool:
        yield 'The exact first button marker must be a boolean.'
    for index, (option, label) in enumerate(zip(options, labels)):
        try:
            checked = text(option, 100)
        except Refused as error:
            yield str(error)
            continue
        if checked != option:
            yield f'Decision button {index + 1} must have no surrounding whitespace.'
        if (not (exact_first and index == 0)
                and len(decision_button(checked, label, recommend == index)) > DECISION_BUTTON_LIMIT):
            yield f'Decision button {index + 1} exceeds {DECISION_BUTTON_LIMIT} characters.'


def key_of(value):
    return hashlib.sha256(st.canonical(value)).hexdigest()[:24]


def normalize_option(option: str) -> str:
    stripped = _CHOICE_PREFIX.sub('', unicodedata.normalize('NFKC', option).strip(), count=1)
    folded = stripped.replace('\u2019', "'").replace('\u2018', "'").casefold()
    return ' '.join(re.findall(r"[0-9a-z]+(?:'[0-9a-z]+)*|[^\W\d_]+", folded, re.UNICODE))


def option_identity(option: str) -> str:
    return ' '.join(unicodedata.normalize('NFKC', option).split()).casefold()


def duplicates_builtin_option(option: str) -> bool:
    normalized = normalize_option(option)
    return bool(normalized) and any(pattern.fullmatch(normalized) for pattern in _DUPLICATE_OPTION_PATTERNS)


def has_recommended_mark(option: str) -> bool:
    option = unicodedata.normalize('NFKC', option)
    return _RECOMMENDED_STAR.search(option) is not None or _RECOMMENDED_MARKER.search(option) is not None


def authored_option_fixes(checked, number):
    if len(checked) > 100:
        yield f'Option {number} is too long. The limit is 100 characters.'
    if has_recommended_mark(checked):
        yield (f'Option {number} must not include ★ or a Recommended mark. '
               'Use --recommend N to mark the recommended option once.')
    if duplicates_builtin_option(checked):
        yield (f'Option {number} duplicates a built-in card action or reply intent. '
               'Offer only real choices; j3w1 can reply directly or use Other options.')


def validate_authored_options(options, recommend, *, require_recommend=True, single_option_message=None):
    """Validate 2-4 authored nonsecret options and optional/required 0-based recommendation index."""
    if not isinstance(options, (list, tuple)):
        raise Refused(ASK_OPTIONS_REQUIRED)
    checked_options = []
    # Check protected input first on every supplied option before length, count or wording checks.
    for number, option in enumerate(options, 1):
        checked = text(option, len(option) if isinstance(option, str) else 100)
        checked_options.append(checked)
    if len(checked_options) == 1 and single_option_message:
        raise Refused(single_option_message)
    if not 2 <= len(checked_options) <= 4:
        raise Refused(ASK_OPTIONS_REQUIRED)
    seen = set()
    for number, checked in enumerate(checked_options, 1):
        if fix := next(authored_option_fixes(checked, number), None):
            raise Refused(fix)
        identity = option_identity(checked)
        if identity in seen:
            raise Refused('Options must be distinct.')
        seen.add(identity)
    if recommend is None:
        if require_recommend:
            raise Refused('Name a recommended option with --recommend N (one-based: 1 is the first).')
    elif type(recommend) is not int or not 0 <= recommend < len(checked_options):
        raise Refused('Recommendation must name one offered option (zero-based).')
    return checked_options


def other_options_tap_id(request_id: str, update_id: int) -> str:
    """Deterministic oq- identity for a verified Other options tap and its future courier delivery."""
    if (not isinstance(request_id, str) or not IDENT.fullmatch(request_id)
            or type(update_id) is not int or update_id <= 0):
        raise Refused('An Other options tap requires an exact owner request ID and positive Telegram update ID.')
    return 'oq-' + key_of([request_id, 'other_options', update_id])


def reply_text(value):
    from om_telegram_relay import _utf16_len

    text(value)
    try:
        if _utf16_len(value) <= 4096:
            return value
    except UnicodeError:
        raise Refused('The reply must be valid Unicode.') from None
    raise Refused('The reply must fit in one Telegram message.')


def reply_digest(value):
    return st.digest(value)


def reply_content(content):
    """Validate stored or picked up text and compute the legacy ledger's visible digest."""
    if isinstance(content, dict):
        if set(content) != {'html', 'text', 'input_sha256'} or content['html'] is not True:
            raise Refused('Invalid formatted reply binding.')
        value = reply_text(content['text'])
        if content['input_sha256'] != reply_digest(value):
            raise Refused('Invalid formatted reply binding.')
        wire, visible = render_owner_html(value, allow_blockquote=False)
        return {'text': wire, 'parse_mode': 'HTML'}, reply_digest(visible)
    value = reply_text(content)
    return {'text': value}, reply_digest(value)


def reply_source_valid(source):
    return (isinstance(source, dict) and set(source) == {'kind', 'update_id', 'message_id', 'date'}
            and source['kind'] == 'telegram'
            and all(type(source[k]) is int and source[k] > 0 for k in ('update_id', 'message_id', 'date')))


def reply_identity_bot(state_dir):
    """Read the existing Telegram bot pin for the strict reply path."""
    try:
        identity = st.read_json(state_dir / 'identity.json', strict=True)
    except st.StoreError as error:
        raise ValueError('The Telegram bot pin is unproved.') from error
    bot_id = identity.get('id') if isinstance(identity, dict) else None
    if type(bot_id) is not int or bot_id <= 0:
        raise ValueError('The Telegram bot pin is unproved.')
    return hashlib.sha256(str(bot_id).encode()).hexdigest()


def reply_bot_valid(bot):
    return isinstance(bot, str) and re.fullmatch(r'[0-9a-f]{64}', bot) is not None


def reply_binding_valid(binding):
    digests = {'parent_sha256', 'sender_sha256', 'question_sha256'}
    return (isinstance(binding, dict)
            and set(binding) == digests | {'request_id', 'parent_id', 'card_message_id', 'owner', 'source',
                                           'bot_sha256', 'epoch'}
            and all(isinstance(binding[k], str) and IDENT.fullmatch(binding[k]) for k in ('request_id', 'parent_id'))
            and all(type(binding[k]) is int and binding[k] > 0 for k in ('card_message_id', 'owner', 'epoch'))
            and reply_source_valid(binding['source']) and binding['source']['message_id'] > binding['card_message_id']
            and binding['request_id'] == 'oq-' + key_of([binding['parent_id'], 'followup', binding['source']['update_id']])
            and all(isinstance(binding[k], str) and re.fullmatch(r'sha256:[0-9a-f]{64}', binding[k]) for k in digests)
            and reply_bot_valid(binding['bot_sha256']))


def reply_origin_binding(origin):
    # Only the root origin and pickup/START distinguish changes. The shared
    # ledger keeps its original claim keys, with the action bound in the digest.
    return {k: v for k, v in origin.items() if k != 'action'}


def reply_origin_valid(origin):
    return (isinstance(origin, dict) and ('action' not in origin or origin['action'] == 'c')
            and reply_binding_valid(reply_origin_binding(origin)))


def reply_claim_valid(claim):
    if not isinstance(claim, dict):
        return False
    binding = {k: v for k, v in claim.items() if k not in ('text_sha256', 'attempt')}
    return (reply_binding_valid(binding) and isinstance(claim.get('text_sha256'), str)
            and re.fullmatch(r'sha256:[0-9a-f]{64}', claim['text_sha256']) is not None
            and isinstance(claim.get('attempt'), str) and re.fullmatch(r'[0-9a-f]{32}', claim['attempt']) is not None)


def reply_record_state(record, claim):
    """Return a state only for a typed record carrying this exact claim and its Telegram proof."""
    if (not isinstance(record, dict) or record.get('kind') != 'owner-reply'
            or record.get('claim') != claim or not reply_claim_valid(claim)
            or not reply_claim_valid(record.get('claim'))):
        return None
    state = record.get('state')
    keys = {'kind', 'claim', 'state'}
    if state in ('queued', 'fenced', 'started', 'unknown') and set(record) == keys:
        return state
    proof = record.get('telegram')
    if set(record) != keys | {'telegram'} or not isinstance(proof, dict):
        return None
    if (state == 'rejected' and set(proof) == {'error_code', 'description'}
            and type(proof['error_code']) is int and proof['error_code'] == 400
            and proof['description'] in REPLY_MISSING_ANCHOR):
        return state
    if state == 'sent':
        expected = {'owner': claim['owner'], 'bot_sha256': claim['bot_sha256'],
                    'text_sha256': claim['text_sha256'],
                    'anchor_owner': claim['owner'], 'anchor_message_id': claim['source']['message_id'],
                    'anchor_date': claim['source']['date'], 'anchor_sha256': claim['question_sha256']}
        mid = proof.get('message_id')
        if (type(mid) is int and mid > expected['anchor_message_id']
                and all(type(proof.get(k)) is type(v) for k, v in expected.items())
                and proof == dict(expected, message_id=mid)):
            return state
    return None


def thread_key(thread):
    # Pod owns the question across coordinator/Run succession. Those facts are
    # the current delivery binding, never part of its logical identity.
    return ({k: thread.get(k) for k in ('project', 'objective', 'route')}
            if thread.get('route') == 'pod' else thread)


def request_identity(thread, reference, kind, revision):
    """Pure deterministic (logical, id) pair for an owner request."""
    logical = key_of({'thread': thread_key(thread), 'reference': reference, 'kind': kind})
    ident = 'oq-' + key_of({'logical': logical, 'revision': revision})
    return logical, ident


def is_time_expired(row, now):
    """True when an open row has reached or passed its recorded expiry timestamp."""
    expires_at = row.get('expires_at')
    return (row.get('state') == 'open' and expires_at is not None
            and type(expires_at) in (int, float) and now >= expires_at)


def effective_state(row, now):
    """Read-only effective row state at `now`, reflecting time-based expiry without mutating disk."""
    return 'expired' if is_time_expired(row, now) else row.get('state')


def existing_request_conflict(old, *, content, epoch, expires_in_s, expires_at=None, use_html=False,
                              reserve_document=False):
    """Return `(code, message)` when an existing row cannot be reused for this request, or None."""
    if old.get('epoch') is not None and old['epoch'] != epoch:
        return ('card_epoch', 'That request belongs to an earlier administration epoch; ask with a new revision.')
    if reserve_document and old['state'] == 'open' and old['card']['status'] == 'preparing':
        return ('diff_delivery', 'diff_delivery: an exact REPLACE proposal is already being prepared.')
    if (old['content'] != content or old.get('html', False) is not use_html
            or old.get('expires_in_s') != expires_in_s
            or expires_in_s is None and old.get('expires_at') != expires_at):
        return ('card_conflict', REVISION_CONFLICT)
    return None


def waiting_confirm_cards(rows, *, now, reference, thread):
    """Open, unexpired confirmation cards counting against CONFIRM_LIMIT for this proposal."""
    target_thread = thread_key(thread)
    return [r for r in rows
            if ((r['kind'] == 'decision' and (r.get('decision') or {}).get('type') == 'confirm')
                or is_ship_confirm(r))
            and effective_state(r, now) == 'open'
            and not (r['reference'] == reference and thread_key(r['thread']) == target_thread)]


def verified_answer_evidence(row, *, allow_invalidated=False):
    """Return True only when an owner-request record carries verified Telegram answer evidence."""
    if not isinstance(row, dict) or row.get('schema') != 1:
        return False
    delivery = row.get('delivery')
    if not allow_invalidated and isinstance(delivery, dict) and delivery.get('invalidated'):
        return False
    source = row.get('answer_source')
    if not reply_source_valid(source):
        return False
    answered_at = row.get('answered_at')
    if type(answered_at) not in (int, float) or not math.isfinite(answered_at) or answered_at <= 0:
        return False
    answer = row.get('answer')
    if not isinstance(answer, str):
        return False
    if answer.strip() == '':
        media = row.get('answer_media_paths')
        if not (answer == '' and isinstance(media, list) and media
                and all(isinstance(p, str) and p for p in media)):
            return False
    card = row.get('card')
    if not isinstance(card, dict):
        return False
    if not row.get('followup_of'):
        owner, message_id = card.get('owner'), card.get('message_id')
        if (card.get('status') != 'sent'
                or type(owner) is not int or owner <= 0
                or type(message_id) is not int or message_id <= 0
                or source['message_id'] < message_id):
            return False
        if source['message_id'] == message_id:
            options = row.get('options')
            if not isinstance(options, list) or answer not in options:
                return False
        if row.get('kind') == 'decision' or is_ship_confirm(row):
            receipt = row.get('decision_receipt')
            opt = row.get('answer_option')
            options = row.get('options')
            if (not isinstance(receipt, dict)
                    or receipt.get('owner') != owner or receipt.get('chat') != owner
                    or receipt.get('message_id') != message_id
                    or receipt.get('update_id') != source['update_id']
                    or source['message_id'] != message_id
                    or type(opt) is not int or not isinstance(options, list)
                    or not 0 <= opt < len(options) or options[opt] != answer):
                return False
    return True


def owner_requests_by_id(rows):
    """Index owner-request rows by ID for wait verification; None means store unavailable."""
    if rows is None or not isinstance(rows, (list, dict)):
        return None
    if isinstance(rows, dict):
        out = {}
        for ident, row in rows.items():
            if not isinstance(ident, str) or not IDENT.fullmatch(ident):
                continue
            out[ident] = row if isinstance(row, dict) and row.get('id') == ident else None
        return out
    out = {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        ident = row.get('id')
        if not isinstance(ident, str) or not IDENT.fullmatch(ident):
            return None
        out[ident] = None if ident in out else row
    return out


def owner_wait_answer_state(ident, rows):
    """Classify one owner:<oq> wait as unverified, verified, open, or unavailable."""
    if not isinstance(ident, str) or not IDENT.fullmatch(ident):
        return 'unavailable'
    by_id = owner_requests_by_id(rows)
    if by_id is None:
        return 'unavailable'
    row = by_id.get(ident)
    if not isinstance(row, dict) or row.get('id') != ident or row.get('schema') != 1:
        return 'unavailable'
    state = row.get('state')
    if state == 'open':
        return 'open'
    if state in ('answered', 'delivered'):
        return 'verified' if verified_answer_evidence(row) else 'unverified'
    return 'unavailable'


def _invalidated_unknown_settle(row):
    """True for an already-attempted unknown row invalidated by retirement that still needs final settlement."""
    delivery = row.get('delivery')
    return (isinstance(row, dict) and row.get('state') == 'unknown'
            and isinstance(delivery, dict)
            and bool(delivery.get('attempted_at'))
            and bool(delivery.get('invalidated'))
            and verified_answer_evidence(row, allow_invalidated=True))


def _coordinator_orphan(row):
    if (not is_orphaned_answer(row) or type(row.get('epoch')) is not int or not ordinary_asked_card(row)
            or not _eligible_orphan_ordinary(row, row.get('epoch')) or row['delivery'].get('attempted_at')
            or row['delivery'].get('mail') or row['source'].get('role_seat')):
        return False
    from om_core import HOME
    old, thread = row['source'].get('observed') or {}, row['thread']
    return (not _role_seat_for_path(old, thread['project']) and thread.get('host') == 'local'
            and old.get('worktreePath') == str(HOME / 'worktrees' / thread['project'] / thread['task'])
            and thread.get('terminal') == old.get('handle') and thread.get('incarnation') == old.get('incarnationId')
            and bool(RUN_ID.fullmatch(row['source'].get('answer_run') or '')))


def delivery_due(row, now):
    if _coordinator_orphan(row) and now >= row['delivery'].get('next_check_at', 0):
        return True
    if card_notice_run(row, now):
        return True
    followup = row['card'].get('followup') or {}
    if not row.get('followup_of') and followup.get('answer_source') and not followup.get('final'):
        if now >= followup.get('next_check_at', 0):
            return True
    if (row['state'] == 'unknown' and row.get('answer') is not None
            and verified_answer_evidence(row)
            and row['delivery'].get('final') is True
            and row['delivery'].get('send_refused') == 'run_not_found'
            and row['delivery'].get('receipt') is None
            and not row['delivery'].get('invalidated')
            and not is_orphaned_answer(row)
            and now >= row['delivery'].get('next_check_at', 0)):
        return True
    return (row['state'] in ('answered', 'unknown') and row.get('answer') is not None
            and (verified_answer_evidence(row) or _invalidated_unknown_settle(row) or delegated_answer(row))
            and not row['delivery'].get('final') and now >= row['delivery'].get('next_check_at', 0))


def consulting(row):
    return row.get('consult', {}).get('state') == 'pending'


def ship_card_disposition(row, *, now=None):
    """Exact rendered disposition and spent operation identity for a non-open ship confirm card, or None."""
    if not is_ship_confirm(row) or row.get('state') == 'open':
        return None
    if row.get('confirm_operation'):
        return ['admitted', row['confirm_operation']]
    if row.get('confirm_refused'):
        return ['refused', row['confirm_refused']]
    if row.get('answer') == 'Decline':
        return ['declined', None]
    delivery = row.get('delivery') or {}
    if (row.get('answer') == 'Ship it' and row.get('state') in ('answered', 'unknown', 'delivered')
            and not delivery.get('invalidated')):
        if now is not None:
            import om_decisions as decisions
            if not decisions.ship_tap_fresh(row, now):
                return ['expired', None]
        return ['approved', None]
    status = delivery.get('invalidated') or row.get('state')
    if status in ('expired', 'closed'):
        return [status, None]
    return ['superseded', None]


def card_view(row, *, now=None, store=None):
    card = row['card']
    mode = card.get('followup')
    view = ([mode['tap']['update_id'], mode.get('state')] if mode
            else ship_card_disposition(row, now=now))
    if row['state'] == 'open' and row.get('afk_answer'):
        view = ['afk', st.digest([row['afk_answer']['delivery'], view])]
    elif row['state'] == 'open' and row.get('afk_claim'):
        view = ['afk', st.digest([row['afk_claim']['window'], view])]
    if row['state'] == 'open' and (other := card.get('other_options')):
        return ['options', st.digest([row['options'], row.get('recommend'), other.get('pending'), view])]
    return view


def ordinary_reply_card(row):
    return (row.get('kind') == 'question' and row.get('decision') is None and not row.get('answer_in_tab')
            and not row.get('followup_of') and not phone_start_row(row))


def ordinary_asked_card(row):
    thread, source, reference = row.get('thread'), row.get('source'), row.get('reference')
    return (isinstance(thread, dict) and thread.get('route') == 'standalone'
            and isinstance(source, dict) and source.get('kind') == 'orca'
            and isinstance(reference, str) and not reference.startswith('coordinator-exception:')
            and not row.get('silent') and ordinary_reply_card(row))


def _card_receipt_wait(created_at, expires_at):
    return CARD_RECEIPT_WAIT if expires_at is None else min(CARD_RECEIPT_WAIT, max(0, (expires_at - created_at) / 2))


def missing_card_receipt(row, now):
    card = row['card']
    created_at, expires_at = row.get('created_at'), row.get('expires_at')
    if (row['state'] != 'open' or not ordinary_asked_card(row) or consulting(row)
            or type(created_at) not in (int, float) or created_at > now
            or expires_at is not None and (type(expires_at) not in (int, float) or now >= expires_at)):
        return False
    if card['status'] == 'sent':
        return (type(card.get('message_id')) is int and card['message_id'] > 0
                and (card.get('destination_verified') is not True
                     or (card.get('parts') or {}).get('state') in ('unknown', 'refused')))
    wait = _card_receipt_wait(created_at, expires_at)
    since = created_at
    retry = card.get('watch_retry')
    if isinstance(retry, dict) and type(retry.get('at')) in (int, float) and card['status'] in ('unsent', 'sending'):
        since = max(created_at, retry['at'])
    return (not card.get('message_id') and card['status'] in ('unsent', 'sending', 'unknown', 'refused')
            and (card.get('send_failure') == 'destination' or now >= since + wait))


def card_delivery_state(row, now):
    """Classify an ordinary asked owner card using the #810 delivery evidence."""
    if not isinstance(row, dict) or row.get('state') != 'open':
        return 'closed'
    created_at, expires_at = row.get('created_at'), row.get('expires_at')
    if not ordinary_asked_card(row) or consulting(row) or type(created_at) not in (int, float) or created_at > now:
        return 'not_applicable'
    if expires_at is not None and (type(expires_at) not in (int, float) or now >= expires_at):
        return 'closed'
    card = row.get('card')
    if not isinstance(card, dict):
        return 'not_applicable'
    status = card.get('status')
    if status in ('not_required', 'preparing'):
        return 'not_applicable'
    if status == 'sent':
        parts = card.get('parts')
        if (type(card.get('message_id')) is int and card['message_id'] > 0
                and card.get('destination_verified') is True
                and (parts is None or (isinstance(parts, dict) and parts.get('state') == 'sent'))):
            return 'delivered'
        return 'undelivered'
    if not card.get('message_id') and status in ('refused', 'unknown'):
        return 'undelivered'
    if not card.get('message_id') and status in ('unsent', 'sending'):
        wait = _card_receipt_wait(created_at, expires_at)
        since = created_at
        retry = card.get('watch_retry')
        if isinstance(retry, dict) and type(retry.get('at')) in (int, float):
            since = max(created_at, retry['at'])
        if card.get('send_failure') == 'destination' or now >= since + wait:
            return 'undelivered'
        return 'pending'
    return 'not_applicable'


def card_retry_failed(row, now, *, epoch=None):
    """True when Watch already retried an undelivered card once and it is still not delivered."""
    if not isinstance(row, dict) or (epoch is not None and row.get('epoch') != epoch):
        return False
    card = row.get('card')
    return (isinstance(card, dict) and isinstance(card.get('watch_retry'), dict)
            and card_delivery_state(row, now) == 'undelivered')


def card_sent_state(card):
    """`sent`, `not_sent` or `unknown`, counting the attempt before a Watch resend reset the card."""
    tries = {card.get('status'), (card.get('watch_retry') or {}).get('from_status', 'unsent')}
    if 'sent' in tries:
        return 'sent'
    return 'not_sent' if tries <= {'unsent', 'preparing', 'refused'} else 'unknown'


def card_failure_detail(card):
    if card['status'] == 'sent':
        if card.get('destination_verified') is not True:
            return 'Not delivered. The older Telegram receipt did not verify the destination.'
        return 'Not delivered in full. Telegram delivery of one or more card parts was not confirmed.'
    failure = card.get('send_failure')
    if failure == 'destination':
        return 'Not delivered. Telegram did not confirm the expected private chat, thread and reply target.'
    if type(failure) is int and 400 <= failure <= 599:
        if card['status'] == 'refused':
            return f'Not delivered. Telegram refused the card (HTTP {failure}).'
        reason = f'Telegram send error {failure}'
    else:
        reason = ('transport unavailable' if failure == 'transport' else
                  'relay error' if failure == 'local' else 'reason unknown')
    return f'Not delivered. No Telegram message ID was confirmed ({reason}). The card may still have appeared.'


def card_notice_run(row, now):
    if type(row.get('epoch')) is not int or not missing_card_receipt(row, now) or row['card'].get('failure_notice'):
        return None
    run = row['source'].get('answer_run')
    if isinstance(run, str) and re.fullmatch(r'run_[A-Za-z0-9_-]{1,64}', run):
        return run
    return None


def pending_other_options(row):
    card = row['card']
    other = card.get('other_options')
    pending = other.get('pending') if isinstance(other, dict) else None
    if (row['state'] == 'open' and isinstance(pending, dict) and reply_source_valid(pending.get('source'))
            and not other_options_tap_stale(card, pending['source']['update_id'])):
        return pending


def other_options_tap_stale(card, tap_update_id):
    mode = card.get('followup') or {}
    return ((mode.get('action') and not mode.get('answer_source'))
            or any(reply_source_valid(event) and event['update_id'] >= tap_update_id
                   for event in (mode.get('tap'), mode.get('answer_source'))))


def owner_photo_paths(admin, source, paths):
    """Check the existing staged-photo name and read-only inode through the trusted inbox."""
    from om_telegram_results import HANDOVER_MEDIA_INBOX, PHOTO_MEDIA_MAX_BYTES, _open_media_inbox

    # Single photos bind directly to the Telegram update. Album provenance needs constituent intake.
    if not isinstance(paths, list) or len(paths) != 1 or not isinstance(paths[0], str):
        raise Refused('A photo answer needs its verified Telegram inbox path.')
    inbox = pathlib.Path(getattr(admin, 'media_inbox', None) or HANDOVER_MEDIA_INBOX)
    path = pathlib.Path(paths[0])
    if (str(path) != paths[0] or path.parent != inbox
            or not re.fullmatch(rf'tg-{source["update_id"]}-[0-9a-f]{{12}}\.(?:jpe?g|png|webp|gif)', path.name)):
        raise Refused('The photo path does not belong to this Telegram update.')
    top = pathlib.Path('/') if inbox == HANDOVER_MEDIA_INBOX else inbox.parent
    dfd, gid = _open_media_inbox(inbox, top=top)
    try:
        info = os.stat(path.name, dir_fd=dfd, follow_symlinks=False)
    except OSError:
        raise Refused('The stored Telegram photo cannot be verified.') from None
    finally:
        os.close(dfd)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
            or not 0 < info.st_size <= PHOTO_MEDIA_MAX_BYTES or stat.S_IMODE(info.st_mode) != 0o640
            or gid is not None and info.st_gid != gid):
        raise Refused('The stored Telegram photo is untrusted.')
    return paths


def recommendation(row):
    """Display only; the asking agent's own recommendation hint."""
    if row.get('kind') != 'question':
        return None, ''
    index = row.get('recommend')
    options = row.get('options') or []
    if type(index) is not int or not 0 <= index < len(options):
        return None, ''
    label = 'Asking agent recommends: ' + options[index]
    # One line: option text may hold a line break, and a second line could imitate another card line.
    return index, ' '.join(label.split())


#: Asia/Shanghai, which has no daylight saving time: the zone j3w1 reads times in.
CHINA = datetime.timezone(datetime.timedelta(hours=8))


# Display words for a confirm card (om_decisions): here beside `recommendation`, because the relay renders
# cards and imports only this module. They read root's row and decide nothing.
def expiry_words(row):
    """`Expires 19:02` in China time; the weekday is added when that is another day than the card's own."""
    made = datetime.datetime.fromtimestamp(row['created_at'], CHINA)
    ends = datetime.datetime.fromtimestamp(row['expires_at'], CHINA)
    day = '' if ends.date() == made.date() else ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')[ends.weekday()] + ' '
    return 'Expires ' + day + '%02d:%02d.' % (ends.hour, ends.minute)


def is_ship_confirm(row) -> bool:
    """True only for a root-sealed dev.release.install confirm card (kind=question for --ship)."""
    if not isinstance(row, dict) or row.get('kind') != 'question' or row.get('decision_origin') != 'owner-card':
        return False
    value = row.get('decision')
    return (isinstance(value, dict) and value.get('type') == 'confirm'
            and value.get('capability') == 'dev.release.install')


def confirm_label(row, *, now=None):
    """The card's status words. The recorded outcome wins over the row's delivery state: once an operation was
    admitted, a later supersession or an undelivered agent notice never hides it."""
    if row.get('confirm_operation'):
        value = row.get('decision') or {}
        if value.get('capability') == 'admin.resolve':      # a settlement admits no operation: it settles one
            return 'Approved; settled ' + row['confirm_operation'] + ' as ' + str((value.get('args') or {}).get('outcome'))
        return 'Approved; admitted as ' + row['confirm_operation']
    if row.get('confirm_refused'):
        return 'Approved, but nothing ran: ' + row['confirm_refused']
    if row.get('answer') == 'Decline':
        return 'Declined; nothing ran'
    delivery = row.get('delivery') or {}
    if (is_ship_confirm(row) and row.get('answer') == 'Ship it'
            and row['state'] in ('answered', 'unknown', 'delivered') and not delivery.get('invalidated')):
        import om_decisions as decisions
        if not decisions.ship_tap_fresh(row, time.time() if now is None else now):
            return 'Expired; nothing ran'
        return 'Approved; ready for release gate and merge'
    if row.get('answer') == 'Approve' and row['state'] in ('answered', 'unknown') and not delivery.get('invalidated'):
        return 'Approved; starting'
    status = delivery.get('invalidated') or row['state']
    return {'open': 'Needs you', 'expired': 'Expired; nothing ran', 'closed': 'Withdrawn by the asking agent; '
            'nothing ran'}.get(status, 'Superseded; nothing ran')


POD_AFK_EXCLUSIONS = frozenset({'money', 'secrets', 'replace', 'drained', 'default-password', 'waiver',
                                'data-integrity'})
_POD_CAP_OPTIONS = {'One more round': 'one-more-round', 'Split and retry': 'split'}
# ADMIN.md: this choice authorizes a review round focused on the one remaining point, then the usual gates.
_POD_FOCUSED_ROUND = 'Fix this one point and ship'
_AFK_STOP_TYPES = frozenset({'park', 'drop', 'hold', 'stop'})
# `owner` marks a choice only j3w1 can make, such as shipping with a waived finding.
AFK_OPTION_TYPES = ('progress', *sorted(_AFK_STOP_TYPES), 'owner')
AFK_TERMS_REQUIRED = ('AFK mode is on, so an untyped card would wait until j3w1 ends AFK. No question was recorded. '
                      'fix: add --option-types with one type per option in order (' + ', '.join(AFK_OPTION_TYPES)
                      + ') and --afk-exclusions none (or its flags), then ask again. '
                      'A review-cap card needs only --afk-exclusions.')


def afk_terms(value, options):
    """Validate the asker's typed options and protected flags. Nothing is read from the option text."""
    if (not isinstance(value, dict) or value.keys() != {'types', 'excluded'}
            or not isinstance(value['types'], list) or len(value['types']) != len(options)
            or any(kind not in AFK_OPTION_TYPES for kind in value['types'])
            or not isinstance(value['excluded'], list) or len(value['excluded']) > len(POD_AFK_EXCLUSIONS)
            or any(not isinstance(flag, str) or flag not in POD_AFK_EXCLUSIONS for flag in value['excluded'])):
        raise Refused('Give each option one AFK type (' + ', '.join(AFK_OPTION_TYPES) + ') and use known exclusions.')
    return {'types': list(value['types']), 'excluded': sorted(set(value['excluded']))}


def afk_choice(types, recommend):
    """The recommended progress option, or the first one offered when the recommendation would stop the work."""
    if not isinstance(types, list) or type(recommend) is not int or not 0 <= recommend < len(types):
        return None
    if types[recommend] in _AFK_STOP_TYPES:
        return types.index('progress') if 'progress' in types else None
    return recommend if types[recommend] == 'progress' else None


def _valid_failed_reviews(failures):
    if (not isinstance(failures, list) or not 1 <= len(failures) <= 64
            or not all(isinstance(ref, str) and 1 <= len(ref) <= 200 and ref.strip() and ref.isprintable()
                       for ref in failures)):
        return None
    normalized = sorted(set(failures))
    return normalized if len(normalized) == len(failures) else None


def _pod_card_binding(proposal, options, recommend, types=None):
    from om_pod_reads import NAME

    if types is not None:
        recommend = afk_choice(types, recommend)
    scope = isinstance(proposal, dict) and proposal.get('kind') == 'scope' and types is not None
    keys = {'objective', 'kind', 'excluded'} | (set() if scope else {'failed_reviews'})
    if (not isinstance(proposal, dict) or proposal.keys() != keys
            or not scope and proposal['kind'] != 'review-cap'
            or not isinstance(proposal['objective'], str) or not NAME.fullmatch(proposal['objective'])
            or not isinstance(options, (list, tuple)) or type(recommend) is not int
            or not 0 <= recommend < len(options)):
        return None
    excluded = proposal['excluded']
    if (not isinstance(excluded, list) or len(excluded) > len(POD_AFK_EXCLUSIONS)
            or not all(isinstance(flag, str) and flag in POD_AFK_EXCLUSIONS for flag in excluded)):
        return None
    option = options[recommend]
    if not isinstance(option, str) or not option.strip():
        return None
    if scope:
        return {'objective': proposal['objective'], 'kind': 'scope', 'excluded': sorted(set(excluded)),
                'index': recommend, 'option': option, 'action': 'scope'}
    failures = _valid_failed_reviews(proposal.get('failed_reviews'))
    action = _POD_CAP_OPTIONS.get(option)
    if types is not None and option == _POD_FOCUSED_ROUND:
        action = 'one-more-round'
    if failures is None or action is None:
        return None
    return {'objective': proposal['objective'], 'kind': 'review-cap',
            'excluded': sorted(set(excluded)), 'index': recommend, 'option': option,
            'action': action, 'failed_reviews': failures}


def _legacy_pod_card_binding(proposal, options, recommend):
    """Pre-applier (5.0.547) pod_card binding shape, used only for exact replay of existing rows."""
    from om_pod_reads import NAME

    if (not isinstance(proposal, dict) or proposal.keys() != {'objective', 'kind', 'excluded'}
            or not isinstance(proposal['objective'], str) or not NAME.fullmatch(proposal['objective'])
            or not isinstance(options, (list, tuple)) or type(recommend) is not int
            or not 0 <= recommend < len(options)):
        return None
    excluded = proposal['excluded']
    if (not isinstance(excluded, list) or len(excluded) > len(POD_AFK_EXCLUSIONS)
            or not all(isinstance(flag, str) and flag in POD_AFK_EXCLUSIONS for flag in excluded)):
        return None
    option = options[recommend]
    if not isinstance(option, str) or not option.strip():
        return None
    if proposal['kind'] == 'review-cap':
        action = _POD_CAP_OPTIONS.get(option)
    elif proposal['kind'] == 'scope' and not re.match(
            r'^(?:please\s+)?(?:park|drop|hold|stop|pause|suspend|abandon|defer)\b', option.strip(), re.I):
        action = 'scope'
    else:
        return None
    if action is None:
        return None
    return {'objective': proposal['objective'], 'kind': proposal['kind'],
            'excluded': sorted(set(excluded)), 'index': recommend, 'option': option, 'action': action}


POD_AFK_DELAY = 2 * 60
AFK_QUESTION_DELAY = 30 * 60               # the asker's time to answer j3w1's question before AFK chooses


def _afk_touched(card, now):
    """j3w1 tapped or replied on this card less than one delay ago, or waits for a delivery or other options."""
    mode = card.get('followup') or {}
    if mode.get('answer_source') and not mode.get('final'):
        return True                          # the asker does not have this reply yet
    seen = [event.get('date') for event in (mode.get('tap'), mode.get('answer_source')) if event is not None]
    return bool((card.get('other_options') or {}).get('pending')
                or any(type(at) not in (int, float) or not 0 < at <= now - POD_AFK_DELAY for at in seen))


def _afk_waiting(row, *, epoch, now):
    """An open question with no answer or reply in progress that has waited out the AFK delay."""
    card = row.get('card') or {}
    if (row.get('state') != 'open' or row.get('kind') != 'question'
            or row.get('decision') is not None or row.get('epoch') != epoch
            or row.get('answer') is not None
            or row.get('answer_source') is not None or _afk_touched(card, now)):
        return False
    expiry, started = row.get('expires_at'), row.get('created_at')
    if ((expiry is not None and (type(expiry) not in (int, float) or not now < expiry))
            or type(started) not in (int, float) or not 0 < started <= now - POD_AFK_DELAY):
        return False
    source, thread = row.get('source') or {}, row.get('thread') or {}
    run = source.get('answer_run')
    asker = (source.get('observed') or {}).get('handle')
    return (isinstance(run, str) and RUN_ID.fullmatch(run) is not None
            and isinstance(asker, str) and HANDLE.fullmatch(asker) is not None
            and all(isinstance(value, str) and value for value in
                    (row.get('id'), row.get('revision'), row.get('content'), thread.get('project'))))


def afk_question_holds(row, rows, *, now):
    """j3w1's question on a card stops AFK until the asker has had it for the question delay."""
    return _afk_touched(row['card'], now) or any(
               child.get('followup_of') == row['id'] and child.get('followup_action') != 'afk'
               and (child.get('state') != 'delivered'
                    or not (child['delivery'].get('attempted_at') or child['created_at']) <= now - AFK_QUESTION_DELAY)
               for child in rows)


def _afk_asked(row, rows):
    """j3w1 tapped, asked or wanted other options on this card at any time."""
    return bool(row['card'].get('followup') or row['card'].get('other_options')
                or any(item.get('followup_of') == row['id'] and item.get('followup_action') != 'afk' for item in rows))


def _unbound_review_choice(row):
    """True when AFK would pick a review-limit answer from a card without Pod's failed reviews. Pod refuses to record it."""
    types, options = (row.get('afk') or {}).get('types') or (), row.get('options') or []
    choice = afk_choice(types, row.get('recommend')) if len(types) == len(options) and options else None
    return ('pod_card' not in row and choice is not None
            and options[choice] in (*_POD_CAP_OPTIONS, _POD_FOCUSED_ROUND))


def ordinary_afk_choice(row, *, epoch, now):
    """Return the option index AFK may answer on an ordinary card, or None when the card waits for j3w1."""
    terms = row.get('afk')
    if (not isinstance(terms, dict) or terms.get('excluded') != [] or 'pod' in terms or 'pod_card' in row
            or row.get('afk_answer') is not None or not ordinary_asked_card(row) or _unbound_review_choice(row)
            or not _afk_waiting(row, epoch=epoch, now=now)):
        return None
    return afk_choice(terms.get('types'), row.get('recommend'))


def afk_needs_reask(row, *, epoch, now):
    """A waiting card AFK could answer if its asker asked again: options without types, or an unbound review decision."""
    terms, options = row.get('afk') or {}, row.get('options') or []
    return (len(options) > 1 and 'pod_card' not in row and ordinary_asked_card(row) and not phone_start_row(row)
            and _afk_waiting(row, epoch=epoch, now=now) and set(terms.get('excluded') or ()) <= {'data-integrity'}
            and (len(terms.get('types') or ()) != len(options) or _unbound_review_choice(row)))


def delegated_answer(row):
    """True for the courier record of an AFK answer. It is never owner evidence."""
    return (row.get('followup_action') == 'afk' and isinstance(row.get('followup_of'), str)
            and isinstance(row.get('answer'), str) and bool(row['answer']) and row.get('answer_source') is None)


def pod_afk_card(row, *, epoch, now, allow_claimed=False):
    """Return the exact eligible recommendation from a validated owner-request row."""
    binding = row.get('pod_card')
    if (not isinstance(binding, dict) or not _afk_waiting(row, epoch=epoch, now=now)
            or (not allow_claimed and row.get('afk_delegated_window') is not None)):
        return None
    proposal = {key: binding[key] for key in ('objective', 'kind', 'excluded', 'failed_reviews') if key in binding}
    stored = _pod_card_binding(proposal, row.get('options'), row.get('recommend'), (row.get('afk') or {}).get('types'))
    # The data-integrity mark lets through only another round or a split (#1292 R5).
    if binding != stored or binding['excluded'] and (
            binding['excluded'] != ['data-integrity'] or binding['option'] not in _POD_CAP_OPTIONS):
        return None
    run = row['source']['answer_run']
    result = {'id': row['id'], 'revision': row['revision'], 'content': row['content'],
              'project': row['thread']['project'], 'run': run, 'objective': binding['objective'],
              'kind': binding['action'], 'option': binding['option']}
    if 'failed_reviews' in binding:
        result['failed_reviews'] = list(binding['failed_reviews'])
    return result


def pod_afk_selection(row, card, window):
    selection = row.get('afk_selection')
    if not isinstance(selection, dict) or selection.get('card') != card or selection.get('window') != window['id']:
        return None
    actor = selection.get('selector')
    asker = (row['source'].get('observed') or {}).get('handle')
    if not isinstance(actor, str) or not HANDLE.fullmatch(actor) or actor == asker:
        return None
    return selection


def pod_afk_recorded(observer, claim, timeout):
    """Match an actual Pod write, never a previous cap while the new one is pending."""
    from om_peer import Refusal

    card = claim['card']
    try:
        shown = observer.pod_objective(card['objective'], timeout=timeout, local=True)
    except (Refusal, OSError, ValueError, TimeoutError):
        return None
    if (not isinstance(shown, dict) or shown.get('objective') != card['objective']
            or shown.get('run') != card['run']):
        return None
    if card['kind'] != 'scope' and shown.get('pending_decisions'):
        return False
    latest = next((item for item in reversed(shown.get('decisions', []))
                   if item['by'] == 'delegated' and (item['kind'] == 'scope') == (card['kind'] == 'scope')), None)
    return bool(latest and latest['superseded'] is False and latest['kind'] == card['kind']
                and latest['window']['id'] == claim['window'])


def recorded_afk_review(row, *, epoch, now, rows):
    """An open review question with an intact, recorded delegation and no newer owner input."""
    claim = row.get('afk_claim')
    recorded = row.get('afk_recorded_at')
    window = row.get('afk_delegated_window')
    if (not isinstance(claim, dict) or not isinstance(window, str) or not window
            or claim.get('window') != window or type(recorded) not in (int, float) or not 0 < recorded <= now
            or (row.get('pod_card') or {}).get('kind') != 'review-cap' or not ordinary_asked_card(row)
            or row['delivery'].get('invalidated') or row['delivery'].get('attempted_at')):
        return False
    # Old Watch stamped the sweep start, which can predate a claim. Both callers
    # require a fresh Pod confirmation. Reject future claims and newer owner input.
    claimed = row.get('afk_claimed_at')
    if claimed is not None:
        if (type(claimed) not in (int, float) or not 0 < claimed <= now
                or afk_question_holds(row, rows(), now=claimed)):
            return False
    elif _afk_asked(row, rows()):
        return False
    card = pod_afk_card(row, epoch=epoch, now=now, allow_claimed=True)
    return (card is not None and claim.get('card') == card
            and pod_afk_selection(row, card, {'id': window}) is not None)


def _afk_wait_reason(row, rows, window, *, epoch):
    """Why AFK left this card for j3w1, from its recorded reason or its own fields."""
    note, terms, pod = row.get('afk_wait') or {}, row.get('afk') or {}, row.get('pod_card') or {}
    if not ordinary_asked_card(row) or phone_start_row(row):
        return 'Only you can answer this kind of card.'
    excluded = {*terms.get('excluded', ()), *pod.get('excluded', ())}
    if pod.get('option') in _POD_CAP_OPTIONS:
        excluded.discard('data-integrity')
    if excluded:
        return 'It is protected (' + ', '.join(sorted(excluded)) + ').'
    if afk_question_holds(row, rows, now=window['ended_at']):
        return 'You asked or tapped something on it.'
    asked = _afk_asked(row, rows)
    if row.get('afk_claim') and not asked:
        return 'AFK chose an answer, but OS could not confirm that Pod recorded it.'
    if row.get('afk_answer') and not asked:
        return 'AFK chose an answer, but the asking agent has not confirmed it.'
    if note.get('at', 0) >= window['started_at']:
        return note['reason']
    types = terms.get('types') or ()
    if 'pod_card' not in row and len(types) != len(row.get('options') or ()):
        return 'Its options had no AFK types.'
    if 'pod_card' not in row and afk_choice(types, row.get('recommend')) is None:
        return 'No option on it may be applied without you.'
    if asked:
        return 'You asked or tapped something on it.'
    if row.get('expires_at') is not None and row['expires_at'] <= window['ended_at']:
        return 'It expired before AFK could answer it.'
    if row['created_at'] > window['ended_at'] - POD_AFK_DELAY:
        return 'It was asked just before AFK mode ended.'
    if (ordinary_afk_choice(row, epoch=epoch, now=window['ended_at']) is None
            and pod_afk_card(row, epoch=epoch, now=window['ended_at']) is None):
        return 'AFK could not act on it: the card is not linked to a current Run.'
    return 'AFK mode ended before it could be applied.'


def afk_summary(rows, window, *, epoch, now):
    """Telegram HTML for one finished AFK window: what was applied, how to undo it, and what waited (#1292 R8)."""
    from om_shared_fmt import short_time

    def short(words):
        words = ' '.join(words.split())
        return html.escape(words if len(words) <= 90 else words[:89].rstrip() + '…')

    def title(row):
        words = render_owner_html(row['question'], allow_blockquote=True)[1] if row.get('html') is True else row['question']
        words = short(next(line for line in words.splitlines() if line.strip()))
        return '• <b>' + words + '</b> (' + short_time(row['created_at'], now) + ')'

    def undo(row, option):
        if verified_answer_evidence(row, allow_invalidated=True):
            return ('You chose the same yourself.' if row['answer'] == option else
                    'Undone: you answered ' + short(row['answer']) + '.')
        if (effective_state(row, now) == 'open' and row['card'].get('status') == 'sent' and row.get('epoch') == epoch):
            return 'Undo: tap another option on the card.'
        return 'The card is closed, so a tap no longer changes it. To undo it, tell the OS Director what you want instead.'

    by_id = {row['id']: row for row in rows}
    applied, waited, done = [], [], afk_delivered(rows)
    for row in sorted(rows, key=lambda item: item['created_at']):
        answer, claim = row.get('afk_answer') or {}, row.get('afk_claim') or {}
        courier = by_id.get(answer.get('delivery')) or {}
        # Applied means that the answer went out or was claimed. Otherwise the card waits, as in needs-you.
        own = verified_answer_evidence(row, allow_invalidated=True)
        unsent = bool(courier) and not own and (not courier['delivery'].get('attempted_at')
                                                or courier['state'] == 'unknown' and courier['delivery'].get('final') is True)
        # Any request may have saved the expiry before this summary is made.
        expired = is_time_expired(row, now) or row['state'] == 'expired' and row.get('answer') is None
        replaced = expired and any(item['logical'] == row['logical'] and item['created_at'] > row['created_at'] for item in rows)
        if not unsent and window['id'] in ((answer.get('window') or {}).get('id'), claim.get('window')):
            option = answer.get('option') or claim['card']['option']
            sent = own or (courier.get('state') == 'delivered' if answer else row.get('afk_recorded_at'))
            applied.append(title(row) + '\nDelegated: ' + html.escape(option) + '. ' + undo(row, option)
                           + ('' if sent else ' The asking agent has not confirmed it yet.'))
        elif (row['kind'] in ('question', 'decision') and row['created_at'] <= window['ended_at']
              and _needs_you_candidate(dict(row, state='open') if expired else row, done)
              and (row['state'] == 'open' and not expired
                   or expired and not replaced and (row.get('expires_at') or 0) > window['started_at'])):
            reason = _afk_wait_reason(row, rows, window, epoch=epoch)
            waited.append(title(row) + '\n' + html.escape(reason)
                          + (' It has expired.' if expired and 'expired' not in reason else ''))
    ended = ' by your words' if window['end_reason'] in ('switch', 'telegram') else ''
    parts = ['🌙 <b>AFK summary</b>\n' + short_time(window['started_at'], now) + ' to '
             + short_time(window['ended_at'], now) + ', ended' + ended + '.']
    parts.append('✅ <b>Applied for you (' + str(len(applied)) + ')</b>'
                 + ''.join('\n' + line for line in applied))
    if applied:
        parts.append('<i>An undo changes what happens next. Work already done stays.</i>')
    parts.append('⏳ <b>Waiting for you (' + str(len(waited)) + ')</b>' + ''.join('\n' + line for line in waited))
    # Cards hold j3w1's and agents' own words; the relay's wording check refuses a bare issue number or the old lead name.
    return OLD_LEAD_NAME.sub('OS lead', ISSUE_NUMBER.sub(lambda found: 'issue ' + found[0][1:], '\n\n'.join(parts)))


class Requests:
    def __init__(self, store=None, *, clock=time.time):
        self.store = store or st.Store()
        self.root = self.store.root / 'owner-requests'
        self.clock = clock

    def _directory(self, *, create=True):
        if create:
            self.root.mkdir(mode=0o700, exist_ok=True)
        try:
            info = self.root.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise Unavailable('The owner-request directory must belong to the service and be private.')
        return True

    def _path(self, ident):
        if not isinstance(ident, str) or not IDENT.fullmatch(ident):
            raise Refused('Unknown owner-request reference.')
        return self.root / (ident + '.json')

    def _read(self, ident, *, strict=False):
        path = self._path(ident)
        row = st.read_json(path, strict=strict)
        if strict and not isinstance(row, dict):
            raise Refused('Expected one owner-request record.')
        if strict or row.get('kind') == 'decision' or row.get('decision') is not None:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise Unavailable('Exact owner-request records must be private service-owned files.')
        if row.get('html') is True and 'html_card' in row:
            row['card'] = row.pop('html_card')
        return row

    def _reply_pending_ids(self, epoch):
        path = self.root / REPLY_PENDING_INDEX
        try:
            index = st.read_json(path, strict=True)
        except FileNotFoundError:
            return []
        if (not isinstance(index, dict) or index.keys() != {'epoch', 'pending'}
                or type(index['epoch']) is not int or not 0 < index['epoch'] <= epoch):
            raise Unavailable('The strict reply pickup index is unreadable.')
        # Stop/resume advances the epoch. Its superseded queue cannot consume the new epoch's capacity.
        if index['epoch'] < epoch:
            return []
        pending = index['pending']
        if (not isinstance(pending, list) or len(pending) > REPLY_PENDING_LIMIT
                or any(not isinstance(ident, str) or not IDENT.fullmatch(ident) for ident in pending)
                or len(set(pending)) != len(pending)):
            raise Unavailable('The strict reply pickup index is unreadable.')
        return pending

    def _save_reply_pending_ids(self, epoch, pending):
        index = {'epoch': epoch, 'pending': pending}
        st.write_atomic(self.root / REPLY_PENDING_INDEX, st.canonical(index))

    def _queue_reply_id(self, ident, epoch):
        pending = self._reply_pending_ids(epoch)
        if ident in pending:
            return
        if len(pending) >= REPLY_PENDING_LIMIT:
            raise Unavailable('The strict reply pickup index is full.')
        # Reserve pickup before committing the child. A left-over hint cannot authorize a send.
        self._save_reply_pending_ids(epoch, [*pending, ident])

    def _rows(self):
        return [self._read(p.stem) for p in sorted(self.root.glob('oq-*.json'))]

    def _save(self, row):
        # Ordinary projections can read historic rows as before. Never normalize a duplicate
        # key away on a later ordinary write and make an ambiguous row look authoritative.
        path = self._path(row['id'])
        try:
            st.read_json(path, strict=True)
        except FileNotFoundError:
            pass
        row['updated_at'] = self.clock()
        disk_row = (dict(row, html_card=row['card'], card=_legacy_card_stub()) if row.get('html') is True else row)
        st.write_atomic(path, st.canonical(disk_row))
        return row

    def rows(self):
        self._directory()
        with self.store.lock():
            return self._rows()

    def get(self, ident, *, strict=False):
        self._directory()
        with self.store.lock():
            return self._read(ident, strict=strict)

    def update(self, ident, change, *, strict=False):
        self._directory()
        with self.store.lock():
            row = self._read(ident, strict=strict)
            before = st.canonical(row)
            change(row)
            return self._save(row) if st.canonical(row) != before else row

    def select_pod_afk(self, ident, *, revision, window_id, selector, epoch, check, raise_refused=False):
        """Record a standing seat's selection without transferring the target Run."""
        from om_afk import delegated_window_locked

        def refuse(reason):
            if raise_refused:
                raise Refused(reason)
            return None

        self._directory(create=False)
        with self.store.lock():
            try:
                row = self._read(ident, strict=True)
            except FileNotFoundError:
                return refuse('The Pod card was not found.')
            if row.get('id') != ident:
                return refuse('The Pod card was not found.')
            if row.get('revision') != revision:
                return refuse('The Pod card revision does not match.')
            if (row['source'].get('observed') or {}).get('handle') == selector:
                return refuse('The selecting seat opened this Pod card.')
            if afk_question_holds(row, self._rows(), now=self.clock()):
                return refuse('The Pod card was recently touched or has an open question.')
            card = pod_afk_card(row, epoch=epoch, now=self.clock())
            if card is None:
                return refuse('The Pod card is not eligible for AFK selection.')
            check(row)
            window = delegated_window_locked(self.store, clock=self.clock)
            if window is None:
                return refuse('AFK mode is off.')
            if window['id'] != window_id:
                return refuse('The AFK window changed.')
            prior = pod_afk_selection(row, card, window)
            if prior is not None:
                if prior['selector'] == selector:
                    return card
                return refuse('Another seat already selected this Pod card.')
            row['afk_selection'] = {'card': card, 'window': window_id, 'selector': selector, 'at': self.clock()}
            self._save(row)
            return card

    def claim_pod_afk(self, ident, *, project, run, claimant, objective, action, scope, failed_reviews=None, epoch, check):
        """Consume a distinct seat's selection in the original objective Run."""
        from om_afk import delegated_window_locked

        self._directory(create=False)
        with self.store.lock():
            check()
            try:
                row = self._read(ident, strict=True)
            except FileNotFoundError:
                return None
            card = pod_afk_card(row, epoch=epoch, now=self.clock(), allow_claimed=True)
            if (card is None or card['id'] != ident
                    or (card['project'], card['run'], card['objective'], card['kind']) != (project, run, objective, action)
                    or scope != (card['option'] if action == 'scope' else None)
                    or failed_reviews != (card.get('failed_reviews') if action in ('one-more-round', 'split') else None)):
                return None
            window = delegated_window_locked(self.store, clock=self.clock)
            selection = pod_afk_selection(row, card, window) if window is not None else None
            if selection is None or selection['selector'] == claimant:
                return None
            claim_record = {'card': card, 'window': window['id']}
            if row.get('afk_delegated_window') is not None:
                if row['afk_delegated_window'] == window['id'] and row.get('afk_claim') == claim_record:
                    return window
                return None
            if afk_question_holds(row, self._rows(), now=self.clock()):
                return None
            row['afk_delegated_window'] = window['id']
            row['afk_claim'], row['afk_claimed_at'] = claim_record, self.clock()    # a retry compares only the claim
            self._save(row)
            if delegated_window_locked(self.store, clock=self.clock) != window:
                row.pop('afk_delegated_window', None)
                row.pop('afk_claim', None)
                row.pop('afk_claimed_at', None)
                self._save(row)
                return None
            return window

    def apply_afk(self, ident, *, epoch):
        """Record the Delegated (AFK) answer of one ordinary card and return its courier record.

        The card stays open, so j3w1's later tap is an ordinary answer and replaces this one.
        """
        from om_afk import delegated_window_locked

        with self.store.lock():
            try:
                row = self._read(ident, strict=True)
            except FileNotFoundError:
                return None
            index = ordinary_afk_choice(row, epoch=epoch, now=self.clock())
            window = delegated_window_locked(self.store, clock=self.clock) if index is not None else None
            if window is None or afk_question_holds(row, self._rows(), now=self.clock()):
                return None
            child_id = 'oq-' + key_of([ident, 'afk', window['id']])
            # A crash may have left an unsent answer from an earlier window; one card never gets two.
            child = next((item for item in self._rows() if item.get('followup_of') == ident
                          and item.get('followup_action') == 'afk'
                          and (item['id'] == child_id or item['state'] not in SETTLED)), None)
            if child is None:
                # Save the courier record first: a crash here is finished by the next pass.
                child = self._save_followup_delivery(
                    row, child_id, {'action': 'afk', 'answer': row['options'][index], 'answer_source': None},
                    afk_window=window)
            self._mark_afk_answer_locked(child)
            return child

    def note_afk_wait(self, ident, reason):
        """Record once per AFK window why AFK left this open card waiting for j3w1."""
        from om_afk import delegated_window_locked

        def change(row):
            window = (delegated_window_locked(self.store, clock=self.clock) or {}).get('id')
            note = row.get('afk_wait') or {}
            if row['state'] == 'open' and (note.get('reason'), note.get('window')) != (reason, window):
                row['afk_wait'] = {'reason': text(reason, 200), 'at': self.clock(), 'window': window}
        self.update(ident, change, strict=True)

    def afk_answer_due(self, child):
        """What to do with an unsent Delegated answer: send it, hold it after a question, or drop it."""
        from om_afk import delegated_window_locked

        with self.store.lock():
            row, rows = self._read(child['followup_of'], strict=True), self._rows()
            window = delegated_window_locked(self.store, clock=self.clock)
            if _afk_asked(row, rows) and ((window or {}).get('id') != child['afk_window']['id']
                                           or len((row.get('afk') or {}).get('types') or ()) != len(row['options'])):
                return 'drop'                # j3w1 came back to this card, or its choices changed
            return 'hold' if afk_question_holds(row, rows, now=self.clock()) else 'send'

    def mark_afk_answer(self, child):
        """Show a courier's Delegated answer on its open card; repairs a crash between the two writes."""
        with self.store.lock():
            self._mark_afk_answer_locked(child)

    def _mark_afk_answer_locked(self, child):
        row = self._read(child['followup_of'], strict=True)
        if row['state'] != 'open' or row.get('afk_answer') or child['state'] == 'superseded':
            return
        row['afk_answer'] = {'option': child['answer'], 'window': child['afk_window'], 'at': child['answered_at'],
                             'delivery': child['id']}
        row['card'].pop('edited_state', None)
        row['card'].pop('edited_view', None)
        self._save(row)

    def create(self, *, thread, source, reference, question, options=(), revision='1', kind='question', expires_at=None,
               expires_in_s=None, epoch=None, answer_in_tab=False, decision=None, silent=False, recommend=None,
               option_labels=None, exact_first=False, use_html=False, parts=_UNSET, new_question=False,
               _before_write=None, _answer_run=None, _reserve_document=False, _role_seat_stamp=None,
               _prior_ingress=None, _prior_out=None, _on_create=None, _retry_only=False, _pod_card=None, _afk=None):
        """Stable source reference + revision deduplicates admission; changed content needs a new revision."""
        if kind not in KINDS or not isinstance(thread, dict) or not isinstance(source, dict):
            raise Refused('An owner request needs a known kind, verified source and exact thread.')
        if type(silent) is not bool or silent and kind != 'notice':
            raise Refused('Only a notice may be silent.')
        if recommend is not None and (kind != 'question' or type(recommend) is not int):
            raise Refused('Recommendations require an integer option index on an ordinary question.')
        reference, revision = text(reference, 512 if thread.get('route') == 'pod' else 300), text(str(revision), 100)
        ship_confirm = (kind == 'question' and isinstance(decision, dict) and decision.get('type') == 'confirm'
                        and decision.get('capability') == 'dev.release.install')
        if kind == 'decision':
            import om_decisions as decisions
            decisions.validate(decision)
            if decision.get('capability') == decisions.SHIP_CAPABILITY:
                raise Refused('Release ship confirmation cards must use the Ship it / Decline question form.')
            if list(options) != ['Approve', 'Decline'] or answer_in_tab:
                raise Refused('Decisions accept exactly Approve and Decline owner taps.')
            question = decisions.render(decision, task=thread.get('task'), issue=thread.get('issue'))
        elif ship_confirm:
            import om_decisions as decisions
            if _answer_run is not None or recommend is not None or answer_in_tab or list(options) != decisions.SHIP_OPTIONS:
                raise Refused('Release ship confirmation cards accept only Ship it and Decline from root.')
            decisions.validate(decision)
            question = decisions.render(decision, task=thread.get('task'), issue=thread.get('issue'))
        elif decision is not None:
            raise Refused('An ordinary question cannot contain a decision.')
        if _reserve_document and (kind != 'decision' or decision.get('capability') != 'dev.config.replace'):
            raise Refused('Only a REPLACE card reserves a document.')
        question_limit = (decisions.DRAIN_CONFIRM_MAX_TEXT
                          if kind == 'decision' and decisions.is_drain_confirm_value(decision)
                          else 2400)
        question = text(question, question_limit)
        if type(use_html) is not bool or (use_html and (kind != 'question' or decision is not None or answer_in_tab
                                                       or reference == FOLD_START_REFERENCE)):
            raise Refused('HTML requires an ordinary owner question.')
        if not isinstance(options, (list, tuple)) or len(options) > 4:
            raise Refused('Offer at most four nonsecret options.')
        checked_options = []
        for number, option in enumerate(options, 1):
            # Check for protected input before reporting the trimmed option's length.
            checked = text(option, len(option) if isinstance(option, str) else 100)
            if len(checked) > 100:
                raise Refused(f'Option {number} is too long. The limit is 100 characters.')
            checked_options.append(checked)
        if option_labels is not None or exact_first:
            if kind != 'question' or decision is not None or answer_in_tab:
                raise Refused('Decision option labels require an ordinary owner choice card.')
            validate_decision_options(options, option_labels, recommend, exact_first)
        options = checked_options
        if recommend is not None and not 0 <= recommend < len(options):
            raise Refused('Recommendation must name one offered option (zero-based).')
        if len(set(options)) != len(options):
            raise Refused('Options must be distinct.')
        for key in ('project', 'task', 'route'):
            text(thread.get(key), 300)
        if thread['route'] not in ('pod', 'standalone', 'admin') or (kind == 'question' and thread['route'] == 'admin'):
            raise Refused('Unknown question route.')
        if expires_at is not None and (type(expires_at) not in (int, float) or expires_at <= self.clock()):
            raise Refused('The question already expired.')
        if expires_in_s is not None and (expires_at is not None or type(expires_in_s) is not int
                                        or not 60 <= expires_in_s <= 7 * 86400):
            raise Refused('Question expiry must be 60 seconds to seven days.')
        checked_parts = None
        if parts is not _UNSET:
            if kind != 'question' or decision is not None or answer_in_tab or reference == FOLD_START_REFERENCE:
                raise Refused('Typed parts require an ordinary owner question.')
            from om_work.parts import part_credential_literals, part_texts, validate_card_size, validate_parts

            checked_parts = validate_parts(
                parts,
                count_message='Card parts must be 1 to 10 typed parts (instruction, command or prompt). '
                              'Nothing was recorded.',
                check_secret=False,
            )
            pieces = part_texts(checked_parts)
            if part_credential_literals(pieces):
                raise Refused('Expected bounded nonsecret text; use the existing protected input handler for secrets.')
            if any(SIGN_IN_REQUEST.search(piece) for piece in pieces):
                raise Refused(LOGIN_GUIDANCE)
        logical, ident = request_identity(thread, reference, kind, revision)
        hint = {'recommend': recommend} if recommend is not None else {}
        known_contents, identity = [], dict(hint)
        ordinary = kind == 'question' and decision is None and not answer_in_tab and thread['route'] == 'standalone'
        terms = afk_terms(_afk, options) if _afk is not None else None
        if terms is not None and (not ordinary or recommend is None or isinstance(_pod_card, dict)
                                  and sorted(set(_pod_card.get('excluded') or ())) != terms['excluded']):
            raise Refused('AFK types require an ordinary question with one recommendation and matching exclusions.')

        def stored_hint(values):
            if use_html:
                values['html'] = True
            if checked_parts is not None:
                values['parts'] = checked_parts
            if option_labels is not None:
                values['option_labels'] = list(option_labels)
                if exact_first:
                    values['exact_first'] = True
            return values

        def content_of(values):
            return st.digest({'question': question, 'options': options, **values,
                              **({'decision': decision} if decision else {})})

        if ordinary:
            binding = _pod_card_binding(_pod_card, options, recommend)
            legacy_binding = None if binding else _legacy_pod_card_binding(_pod_card, options, recommend)
            # The shapes this same card may be stored in: with an earlier binding, or asked before it was typed.
            known_contents = [
                content_of(stored_hint({**hint, **({'pod_card': stored} if stored else {})}))
                for stored in ((None, legacy_binding) if terms is not None else (legacy_binding,))
                if stored or terms is not None]
            # AFK types stay out of the digest, so the same question finds its card with or without them.
            if binding:
                identity['pod_card'] = binding
            if terms is not None:
                binding = _pod_card_binding(_pod_card, options, recommend, terms['types'])
                hint['afk'] = {**terms, **({'pod': {key: _pod_card.get(key) for key in ('objective', 'kind')}}
                                           if isinstance(_pod_card, dict) else {})}
            if binding:
                hint['pod_card'] = binding
        stored_hint(hint)
        content = content_of(stored_hint(identity))
        phone_start = (_answer_run is not None and kind == 'question' and thread['route'] == 'standalone'
                       and source.get('kind') == 'orca' and not answer_in_tab
                       and phone_start_shape(reference, revision, content, expires_in_s))
        self._directory(create=not _retry_only)

        def existing():
            if _before_write is not None:
                _before_write()  # installed-code records-only guard; no public parameter mapping
            if phone_start:
                # The phone card keeps its original sender and Run across new revisions and senders. The
                # answer gets the same retry window as the card, even when it arrived just before expiry.
                now = self.clock()
                for old in self._rows():
                    if not phone_start_row(old) or old.get('epoch') != epoch:
                        continue
                    answered_at = old.get('answered_at')
                    if (old['id'] == ident or old['state'] == 'open' and now < old['expires_at']
                            or answered_at is not None and now < answered_at + PHONE_START_SECONDS):
                        raise PhoneStartExists('A phone start card is already on record.')
            try:
                old = self._read(ident)
            except FileNotFoundError:
                return None
            matched_content = old['content'] if old.get('content') in known_contents else content
            conflict = existing_request_conflict(
                old, content=matched_content, epoch=epoch, expires_in_s=expires_in_s,
                expires_at=expires_at, use_html=use_html, reserve_document=_reserve_document)
            if conflict is not None:
                raise Refused(conflict[1])
            if _answer_run is not None and not same_sender(old['source'].get('observed', {}), source['observed']):
                raise Refused('That question belongs to a different native sender.')
            if terms is not None and 'afk' in old and old['afk'] != hint['afk']:
                raise Refused(REVISION_CONFLICT)
            return old

        if type(new_question) is not bool:
            raise Refused('Invalid --new-question flag.')

        allow_blockquote = (
            use_html and kind == 'question' and decision is None
            and _answer_run is not None and not phone_start and not answer_in_tab
        )

        def render_new_question():
            wire, visible = (
                render_owner_html(question, allow_blockquote=allow_blockquote)
                if use_html else (None, question)
            )
            if kind == 'question' and (SIGN_IN_REQUEST.search(question) or SIGN_IN_REQUEST.search(visible)):
                raise Refused(LOGIN_GUIDANCE)
            if checked_parts is not None:
                validate_card_size(visible, checked_parts, thread=thread)
            return wire, visible

        prior_matches = []
        if _answer_run is not None:
            # Read-back needs the exact sender but does not consult Orca about a mailbox.
            with self.store.lock():
                old = existing()
                if old is not None:
                    return old
            if _retry_only:
                raise Refused('No exact historical question is on record.')
            wire, visible = render_new_question()
            if placeholder_question(visible):
                raise Refused(ASK_QUESTION_REQUIRED)
            if len(options) < 2:
                raise Refused(ASK_OPTIONS_REQUIRED)
            if _prior_ingress is not None and kind == 'question' and decision is None and not answer_in_tab and not phone_start:
                ingress_entries = _prior_ingress()
                with self.store.lock():
                    prior_matches = find_prior_answers(
                        self._rows(),
                        ingress_entries,
                        reference=reference,
                        question=visible,
                        options=options,
                        option_labels=option_labels or (),
                        parts=checked_parts or (),
                        now=self.clock(),
                    )
                if any(item['match_strength'] == 'strong' for item in prior_matches) and not new_question:
                    raise EarlierAnswersFound(prior_matches)
                if _prior_out is not None and prior_matches:
                    _prior_out.extend(prior_matches)
            source = {**source, 'answer_run': _answer_run()}  # Native reads stay outside the store lock.

        with self.store.lock():
            old = existing()  # Another ask may have recorded it during the native reads.
            if old is not None:
                return old
            if _answer_run is None:
                wire, visible = render_new_question()
            if kind == 'question' and decision is None:
                if _answer_run is not None and not phone_start and not answer_in_tab:
                    check_post_format(question, visible, wire=wire, kind='question', allow_blockquote=allow_blockquote)
                _check_new_card_wording(visible, wire, options, checked_parts)
            elif decision is not None and decision.get('reason'):
                check_owner_wording(decision['reason'])
            if _answer_run is not None and source['answer_run'] is None:
                raise Unavailable('No Orca Run bound to this asking terminal could be verified. '
                              'Run `orca orchestration run-use --id RUN` first if you have a Run, or use '
                              '`orca orchestration run-create --objective "TASK"` to create one. No question was recorded.')
            if (kind == 'decision' and decision['type'] == 'confirm') or ship_confirm:
                # The flood cap, counted under this lock. A card this proposal replaces (the same operation asked
                # again) does not count against it.
                waiting = waiting_confirm_cards(self._rows(), now=self.clock(), reference=reference, thread=thread)
                if len(waiting) >= decisions.CONFIRM_LIMIT:
                    raise Refused('card_limit: three confirmation cards already wait for j3w1; nothing was asked.')
                if any(r['logical'] == logical and r['state'] == 'open' and r['card']['status'] == 'preparing'
                       and r['expires_at'] > self.clock() for r in self._rows()):
                    raise Refused('diff_delivery: an exact REPLACE proposal is already being prepared.')
            if _answer_run is not None and ordinary and not phone_start and terms is None:
                from om_afk import delegated_window_locked

                if delegated_window_locked(self.store, clock=self.clock) is not None:
                    raise Refused(AFK_TERMS_REQUIRED)
            if _prior_ingress is not None and not new_question and any(
                    old['reference'] == reference and thread_key(old['thread']) == thread_key(thread)
                    and old['state'] in ('answered', 'unknown') and verified_answer_evidence(old) for old in self._rows()):
                # His tap landed after the earlier-answer check above. Replacing the card would drop it.
                raise Refused('j3w1 already answered this card, so it was not replaced. Follow that answer, or ask '
                              'a new question with --new-question.')
            replaced_cards = []
            for old in (() if phone_start else self._rows()):
                if (old['kind'] == kind and old['reference'] == reference
                        and (reference != FOLD_START_REFERENCE or not phone_start_row(old))
                        and thread_key(old['thread']) == thread_key(thread)
                        and (old['state'] in ('open', 'answered', 'unknown') or kind == 'decision' or ship_confirm)):
                    if kind == 'decision' or ship_confirm:
                        old['state'] = 'superseded'
                        old['delivery'].update(invalidated='superseded', final=True)
                        old['card'].pop('edited_state', None)
                        old['card'].pop('edited_view', None)
                    else:
                        if effective_state(old, self.clock()) == 'open' and old['card'].get('status') != 'not_required':
                            # The asker is told: this open card ends without an answer (#1293).
                            replaced_cards.append({'id': old['id'], 'revision': old['revision'],
                                                   'card': card_sent_state(old['card'])})
                        self._retire(old, 'superseded')
                    self._save(old)
            if (_role_seat_stamp and kind == 'question' and decision is None and not answer_in_tab and not silent
                    and (seat := _role_seat_stamp(source)) is not None):
                source = {**source, 'role_seat': seat}
            row = {'schema': 1, 'id': ident, 'logical': logical, 'kind': kind, 'thread': thread,
                               'source': source, 'reference': reference, 'revision': revision, 'question': question,
                               'answer_in_tab': answer_in_tab,
                               'options': options, 'content': content, 'state': 'open', 'created_at': self.clock(),
                               'epoch': epoch,
                               'expires_at': self.clock() + expires_in_s if expires_in_s else expires_at,
                               'expires_in_s': expires_in_s, 'answer': None, 'answer_source': None,
                               'card': {'nonce': secrets.token_urlsafe(16),
                                        'status': 'preparing' if _reserve_document else 'unsent'},
                               'delivery': {'retry_id': str(uuid.uuid4()), 'receipt': None}}
            if decision is not None:
                row.update(decision=decision, decision_seal=st.digest(decision), decision_origin='owner-card')
            row.update(hint)
            if allow_blockquote and wire is not None and '<blockquote expandable>' in wire:
                row['html_blockquote'] = True
            if silent:
                row['silent'] = True
            if replaced_cards:
                row['replaced_cards'] = replaced_cards
            if new_question or prior_matches:
                row['prior_answers_shown'] = {
                    'override': bool(new_question),
                    'count': len(prior_matches),
                    'sources': [
                        {
                            'source': item['source'],
                            'time': item['time'],
                            'matched_keys': item['matched_keys'],
                            'match_strength': item['match_strength'],
                            **({'request_id': item['request_id']} if item.get('request_id') else {}),
                            **({'update_id': item['update_id']} if item.get('update_id') is not None else {}),
                        }
                        for item in prior_matches
                    ],
                }
            row = self._save(row)
            if _on_create is not None:
                _on_create()
            return row

    @staticmethod
    def _other_options_state(card):
        other = card.get('other_options')
        if other is None:
            return None, []
        if not isinstance(other, dict) or not set(other).issubset({'pending', 'applied'}):
            raise Refused('The recorded Other options state is unreadable.')
        pending = other.get('pending')
        applied = other.get('applied', [])
        if pending is not None and not isinstance(pending, dict):
            raise Refused('The recorded Other options state is unreadable.')
        if not isinstance(applied, list) or any(not isinstance(item, dict) for item in applied):
            raise Refused('The recorded Other options state is unreadable.')
        return pending, applied

    @staticmethod
    def _ordinary_appendable_card(row):
        return (ordinary_reply_card(row)
                and row.get('source', {}).get('kind') == 'orca' and row.get('thread', {}).get('route') == 'standalone'
                and not row['reference'].startswith('coordinator-exception:')
                and isinstance(row.get('options'), list) and len(row['options']) >= 2)

    def record_other_options_tap(self, *, nonce, message_id, owner, source, epoch=None):
        """Persist a verified tap. Omit date for callbacks and reuse the stored date on exact replay."""
        observed_at = self.clock()
        dated_source = source
        if isinstance(source, dict) and 'date' not in source:
            dated_source = {**source, 'date': int(observed_at)}
        if (not reply_source_valid(dated_source) or type(message_id) is not int or message_id <= 0
                or type(owner) is not int or owner <= 0 or source['message_id'] != message_id):
            raise Refused('An Other options tap requires a verified Telegram callback from the original owner card.')
        if epoch is not None and (type(epoch) is not int or epoch < 1):
            raise Refused('Invalid administration epoch.')
        row = self.by_card(nonce=nonce)

        def record(current):
            card = current['card']
            if (not secrets.compare_digest(card['nonce'], str(nonce)) or card.get('status') != 'sent'
                    or card.get('message_id') != message_id or card.get('owner') != owner
                    or not self._ordinary_appendable_card(current)):
                raise Refused('This tap does not match an eligible ordinary owner question card.')
            tap_epoch = current.get('epoch')
            if tap_epoch is None:
                tap_epoch = self.store.state().get('epoch')
            if epoch is not None and tap_epoch != epoch:
                raise Refused('Administration changed since this card was asked; Other options cannot be recorded.')
            pending, applied = self._other_options_state(card)
            update_id = source['update_id']
            tap_id = other_options_tap_id(current['id'], update_id)
            taps = applied if pending is None else [pending, *applied]
            for tap in taps:
                previous = tap.get('source')
                if not isinstance(previous, dict) or previous.get('update_id') != update_id:
                    continue
                if (tap.get('id') == tap_id and reply_source_valid(previous)
                        and all(previous[key] == value for key, value in source.items())):
                    return
                raise Refused('That Other options tap update ID already recorded a different source.')
            if current['state'] != 'open' or (current.get('expires_at') is not None and self.clock() >= current['expires_at']):
                raise Refused('This card is no longer open.')
            followup = card.get('followup') or {}
            if followup.get('action') and not followup.get('answer_source'):
                raise Refused('Use Back to restore the choices before requesting Other options.')
            seen_updates = [tap['source']['update_id'] for tap in taps if reply_source_valid(tap.get('source'))]
            if seen_updates and update_id < max(seen_updates):
                raise Refused('This card button is stale.')
            if pending is not None:
                raise Refused('More options were already requested on this card; waiting for the asking agent.')
            if len(current['options']) + 2 > TELEGRAM_CARD_OPTIONS_LIMIT:
                raise Refused(f'This card has reached the {TELEGRAM_CARD_OPTIONS_LIMIT}-option Telegram card limit.')
            card['other_options'] = {
                'pending': {'id': tap_id, 'source': dict(dated_source), 'recorded_at': observed_at, 'epoch': tap_epoch},
                'applied': list(applied),
            }
            card.pop('edited_state', None)
            card.pop('edited_view', None)

        return self.update(row['id'], record, strict=True)

    def other_options_delivery(self, request_id, *, nonce, message_id, owner, tap_update_id):
        """Return the courier job for this exact tap, creating it only while the tap is outstanding.

        Use the original card binding and Telegram update ID. The stored tap supplies the source date.
        A retry returns the same persisted job and delivery receipt even after the parent settles.
        """
        ident = other_options_tap_id(request_id, tap_update_id)
        if (not isinstance(nonce, str) or type(message_id) is not int or message_id <= 0
                or type(owner) is not int or owner <= 0):
            raise Refused('An Other options delivery requires the original owner card binding.')
        binding = st.digest([request_id, nonce, message_id, owner])
        self._directory()
        with self.store.lock():
            try:
                row = self._read(request_id, strict=True)
            except FileNotFoundError:
                raise Refused('This card is not a recorded OS question.') from None
            card = row['card']
            if (row['id'] != request_id or card.get('status') != 'sent'
                    or card.get('nonce') != nonce or card.get('message_id') != message_id or card.get('owner') != owner):
                raise Refused('This tap does not match the original owner card.')
            try:
                job = self._read(ident, strict=True)
            except FileNotFoundError:
                pass
            else:
                source = job.get('answer_source')
                if (job.get('id') != ident or job.get('kind') != 'question' or job.get('followup_of') != request_id
                        or job.get('other_options_card') != binding or not reply_source_valid(source)
                        or source['update_id'] != tap_update_id or source['message_id'] != message_id):
                    raise Refused('The recorded Other options delivery does not match this tap.')
                return job

            now = self.clock()
            if (row['state'] != 'open' or row.get('answer') is not None or row.get('answer_source') is not None
                    or (row.get('expires_at') is not None and now >= row['expires_at'])
                    or not self._ordinary_appendable_card(row)):
                raise Refused('This card is no longer open for Other options delivery.')
            pending, _ = self._other_options_state(card)
            source = pending.get('source') if pending is not None else None
            if (not reply_source_valid(source) or pending.get('id') != ident
                    or source['update_id'] != tap_update_id or source['message_id'] != message_id):
                raise Refused('This tap is not the outstanding Other options request on this card.')
            if other_options_tap_stale(card, tap_update_id):
                raise Refused('This Other options tap is stale.')
            control = self.store.state()
            epoch = control.get('epoch')
            if (control.get('mode') != 'normal' or type(epoch) is not int or epoch < 1
                    or pending.get('epoch', row.get('epoch')) != epoch or row.get('epoch') not in (None, epoch)):
                raise Refused('Administration changed before Other options delivery.')

            # The courier job has its own ID and no reply origin.
            if row.get('afk_selection'):
                answer = ('j3w1 tapped Other options on a selected Pod card. Run omctl tasks ask with '
                          f'reference {row["reference"]!r} and a new --revision to offer different choices.')
            else:
                answer = (f'j3w1 tapped Other options. Reuse the original question, reference {row["reference"]!r}, '
                          f'revision {row["revision"]!r}, and --html setting. Run omctl tasks ask with '
                          f'--append-options {tap_update_id}, two to four new choices, and --recommend.')
            return self._save({
                'schema': 1, 'id': ident, 'logical': ident, 'kind': 'question', 'thread': row['thread'],
                'source': row['source'], 'reference': ident, 'revision': row['revision'],
                'question': row['question'], 'options': [], 'state': 'answered', 'created_at': now,
                'epoch': epoch, 'expires_at': None, 'answer_source': source, 'answered_at': now,
                'answer': answer,
                'card': {'nonce': secrets.token_urlsafe(16), 'status': 'not_required'},
                'delivery': {'retry_id': str(uuid.uuid4()), 'receipt': None},
                'followup_of': request_id, 'followup_action': 'other_options', 'other_options_card': binding,
            })

    def append_options(self, *, thread, source, reference, question, options, recommend, tap_update_id,
                       revision='1', use_html=False, epoch=None, _before_write=None, _on_create=None):
        """Append 2-4 genuine new options to one open card for its exact recorded Other options tap."""
        if not isinstance(thread, dict) or not isinstance(source, dict):
            raise Refused('Appending options requires a verified source and exact thread.')
        if type(use_html) is not bool:
            raise Refused('Invalid HTML opt-in.')
        if type(tap_update_id) is not int or tap_update_id <= 0:
            raise Refused('Append options requires a positive Telegram tap update ID.')
        if not isinstance(revision, (str, int)) or isinstance(revision, bool):
            raise Refused('Expected bounded nonsecret text; use the existing protected input handler for secrets.')
        reference = text(reference, 512 if thread.get('route') == 'pod' else 300)
        revision = text(str(revision), 100)
        question = text(question)
        if SIGN_IN_REQUEST.search(question):
            raise Refused(LOGIN_GUIDANCE)
        for key in ('project', 'task', 'route'):
            text(thread.get(key), 300)
        if thread['route'] != 'standalone' or source.get('kind') != 'orca':
            raise Refused('Appending options requires a verified standalone Orca question.')
        checked_options = validate_authored_options(options, recommend, require_recommend=True)
        logical = key_of({'thread': thread_key(thread), 'reference': reference, 'kind': 'question'})
        ident = 'oq-' + key_of({'logical': logical, 'revision': revision})
        submission_digest = st.digest({'options': checked_options, 'recommend': recommend})
        self._directory()
        with self.store.lock():
            if _before_write is not None:
                _before_write()
            try:
                row = self._read(ident, strict=True)
            except FileNotFoundError:
                raise Refused('No existing open question matches that reference and revision.') from None
            if not self._ordinary_appendable_card(row):
                raise Refused('Options can only be appended to an ordinary standalone Orca question card.')
            if not same_sender(row['source'].get('observed') or {}, source.get('observed') or {}):
                raise Refused('Only the original Orca asker can append options to this card.')
            if row.get('epoch') is not None and row['epoch'] != epoch:
                raise Refused('That request belongs to an earlier administration epoch; no options were appended.')
            if row.get('question') != question or row.get('html', False) is not use_html:
                raise Refused(APPEND_CARD_MISMATCH)
            card = row['card']
            pending, applied = self._other_options_state(card)
            expected_tap_id = other_options_tap_id(row['id'], tap_update_id)
            for item in applied:
                if (item.get('source') or {}).get('update_id') == tap_update_id:
                    if item.get('id') == expected_tap_id and item.get('submission_sha256') == submission_digest:
                        return row
                    raise Refused(APPEND_CONFLICT)
            if row.get('afk_selection'):
                raise Refused('This Pod card already has a selection. Ask with a new revision to change its options.')
            visible = (
                render_owner_html(question, allow_blockquote=owner_html_allows_blockquote(row))[1]
                if use_html else question
            )
            if SIGN_IN_REQUEST.search(visible):
                raise Refused(LOGIN_GUIDANCE)
            for option in checked_options:
                check_post_format(option, option)
                check_owner_wording(option, card=True)
            if row['state'] == 'open' and row.get('expires_at') is not None and self.clock() >= row['expires_at']:
                row['state'] = 'expired'
                self._save(row)
                raise Refused('This question expired before new options were appended.')
            if row['state'] != 'open':
                raise Refused('The question is already ' + row['state'] + '; no options were appended.')
            if row.get('answer') is not None or row.get('answer_source') is not None:
                raise Refused('This question already has an answer; no options were appended.')
            if card.get('status') != 'sent' or type(card.get('message_id')) is not int or card['message_id'] <= 0:
                raise Refused('This card has not been sent yet; no options were appended.')
            if not isinstance(pending, dict) or not reply_source_valid(pending.get('source')):
                raise Refused('No outstanding Other options request is waiting on this card.')
            if pending['source']['update_id'] != tap_update_id:
                raise Refused('That Other options update ID does not match the outstanding tap on this card.')
            if pending.get('id') != expected_tap_id or pending['source']['message_id'] != card['message_id']:
                raise Refused('The recorded Other options tap does not match this card.')
            if other_options_tap_stale(card, tap_update_id):
                raise Refused('This Other options tap is stale.')
            existing_options = list(row['options'])
            existing_keys = {option_identity(opt) for opt in existing_options}
            if any(option_identity(opt) in existing_keys for opt in checked_options):
                raise Refused('New options must not duplicate choices already on this card.')
            if len(existing_options) + len(checked_options) > TELEGRAM_CARD_OPTIONS_LIMIT:
                raise Refused(
                    f'Appending these options would exceed the {TELEGRAM_CARD_OPTIONS_LIMIT}-option Telegram card limit.'
                )
            start_index = len(existing_options)
            new_recommend = start_index + recommend
            row['options'] = [*existing_options, *checked_options]
            if isinstance(row.get('option_labels'), list):
                row['option_labels'] = [*row['option_labels'], *([''] * len(checked_options))]
            row['recommend'] = new_recommend
            entry = {
                'id': expected_tap_id,
                'source': pending['source'],
                'submission_sha256': submission_digest,
                'start_index': start_index,
                'count': len(checked_options),
                'recommend': new_recommend,
                'applied_at': self.clock(),
            }
            card['other_options'] = {'pending': None, 'applied': [*applied, entry]}
            card.pop('edited_state', None)
            card.pop('edited_view', None)
            row = self._save(row)
            if _on_create is not None:
                _on_create()
            return row

    @staticmethod
    def _document_reserved(current, reserved):
        return (current['state'] == 'open' and current['card']['status'] == 'preparing'
                and current['card']['nonce'] == reserved['card']['nonce']
                and current['content'] == reserved['content'])

    def retire_document(self, reserved):
        """Release this unopened card slot after proposal failure, keeping the attempt on record."""
        def retire(current):
            if self._document_reserved(current, reserved):
                current['state'] = 'closed'
                current['delivery'].update(final=True, detail='The REPLACE card preparation failed.')

        return self.update(reserved['id'], retire, strict=True)

    def finalize_document(self, reserved, decision, *, check):
        """Complete the already allocated card slot with its exact verified attachment receipt."""
        import om_decisions as decisions

        def finalize(current):
            check()
            if not self._document_reserved(current, reserved) or self.clock() >= current['expires_at']:
                raise Refused('The reserved REPLACE proposal changed or expired before the diff was attached.')
            preview = current['decision']
            document = preview['binding']['document']
            final = decision['binding']['document']
            normalized = {**decision, 'binding': {**decision['binding'], 'document': {
                **final, 'message_id': document['message_id'], 'file_unique_id': document['file_unique_id']}}}
            if normalized != preview:
                raise Refused('The attachment receipt differs from the reserved REPLACE proposal.')
            question = text(decisions.render(decision, task=current['thread']['task'],
                                             issue=current['thread'].get('issue')))
            current.update(question=question, decision=decision, decision_seal=st.digest(decision),
                           content=st.digest({'question': question, 'options': current['options'], 'decision': decision}))
            current['card']['status'] = 'unsent'

        decisions.validate(decision)
        return self.update(reserved['id'], finalize)

    def expire(self):
        from om_roles_thin import RoleRecords
        self._directory()
        with self.store.lock():
            rows = self._rows()
            for row in rows:
                if (row['kind'] == 'decision' and (row.get('decision') or {}).get('type') in RETIRED_DECISIONS
                        and row['state'] in ('open', 'answered', 'unknown') and not row['delivery'].get('final')):
                    # No tap or delivery can settle a retired card any more: close it, and the relay edits it.
                    row['state'] = 'superseded'
                    row['delivery'].update(final=True, detail='OS no longer relays this decision')
                    row['card'].pop('edited_state', None)
                    self._save(row)
                if is_time_expired(row, self.clock()):
                    row['state'] = 'expired'
                    self._save(row)
                if (is_ship_confirm(row) and row.get('answer') == 'Ship it'
                        and row['state'] in ('answered', 'unknown', 'delivered')
                        and not row['delivery'].get('invalidated')
                        and 'confirm_operation' not in row and 'confirm_refused' not in row):
                    import om_decisions as decisions
                    if not decisions.ship_tap_fresh(row, self.clock()):
                        row['state'] = 'expired'
                        row['delivery']['final'] = True
                        row['card'].pop('edited_state', None)
                        row['card'].pop('edited_view', None)
                        self._save(row)
                if row['state'] == 'open' and consulting(row):
                    role = RoleRecords(self.store).get_locked('lead', row['thread']['project'])
                    if (row.get('answer_in_tab') or not role or role.get('state') != 'running' or role.get('pending')
                            or self.clock() - row['consult']['since'] >= CONSULT_SECONDS):
                        row['consult'].update(state='timeout', ended_at=self.clock())
                        self._save(row)

    def retire_epoch(self, epoch):
        if type(epoch) is not int:
            return

        def eligible(row, target):
            row_epoch = row.get('epoch')
            if type(row_epoch) is not int or row_epoch >= target:
                return False
            if (is_ship_confirm(row) and row.get('answer') == 'Ship it'
                    and row['state'] in ('answered', 'unknown', 'delivered')
                    and not row['delivery'].get('invalidated')
                    and 'confirm_operation' not in row and 'confirm_refused' not in row):
                return True
            if (row['state'] == 'unknown' and row['delivery'].get('final') is True
                    and row['delivery'].get('send_refused') == 'run_not_found'
                    and row['delivery'].get('receipt') is None and not row['delivery'].get('invalidated')):
                return True
            return (row['state'] in ('open', 'answered', 'unknown') and not row['delivery'].get('final')) or is_orphaned_answer(row)

        for row in self.rows():
            if eligible(row, epoch):
                def retire(current):
                    live = self.store.state().get('epoch')
                    if type(live) is int and epoch < live:
                        return
                    if not eligible(current, epoch):
                        return
                    if is_orphaned_answer(current):
                        current['state'] = 'superseded'
                        current['card'].pop('edited_state', None)
                        current['card'].pop('edited_view', None)
                    elif (current['state'] == 'unknown' and current['delivery'].get('final') is True
                            and current['delivery'].get('send_refused') == 'run_not_found'
                            and current['delivery'].get('receipt') is None and not current['delivery'].get('invalidated')):
                        current['state'] = 'superseded'
                        current['delivery']['invalidated'] = 'superseded'
                        current['card'].pop('edited_state', None)
                        current['card'].pop('edited_view', None)
                    else:
                        self._retire(current, 'superseded')
                    current['delivery'].update(final=True, detail='administration changed; no new delivery')
                self.update(row['id'], retire)

    def settle_notices(self, *, apply=True, role=None, project=None):
        """Records-only monitor cleanup, also previewable without writes. Keep delivery evidence.

        Historical operation sends lacked attempted_at: the operation's own notice/announcement records
        still count as attempt evidence. The store lock joins the condition and the no-attempt check.
        """
        counts = {'operation': 0, 'route': 0, 'role': 0, 'settled': 0}
        if not self._directory(create=apply):
            return counts
        with self.store.lock():
            for row in self._rows():
                source, thread, delivery = row.get('source') or {}, row['thread'], row['delivery']
                if (row['kind'] != 'notice' or source.get('kind') != 'ce' or thread.get('route') != 'admin'
                        or row['state'] != 'open' or row.get('answer') is not None
                        or row.get('answer_source') is not None
                        or row['card']['status'] != 'unsent'):
                    continue
                sent_route = (source.get('role') and row['reference'].startswith('role-route_mismatch:')
                              and delivered_notice(delivery))
                untouched = delivery.get('receipt') is None and all(
                    v is None or v is False for k, v in delivery.items() if k not in ('retry_id', 'receipt'))
                if not (untouched or sent_route):
                    continue
                reason, rule = None, None
                if role is not None and (source.get('role') != role or thread.get('project') != project):
                    continue
                try:
                    if (source.get('op') and thread.get('op') == source['op']
                            and row['reference'] in {'notice:' + state for state in st.STATES}):
                        op = self.store.read(source['op'])
                        if (op['state'] in st.TERMINAL and not any(k in op for k in
                                ('notice', 'announced', 'announce_pending', 'announce_since'))):
                            rule, reason = 'operation', source['op'] + ' is settled (' + op['state'] + '); no send evidence was recorded.'
                    elif source.get('role'):
                        from om_roles_thin import stale_notice_condition
                        rule, reason = stale_notice_condition(self.store, row, self.clock(), sent=bool(sent_route))
                except (OSError, ValueError, KeyError, TypeError, st.StoreError):
                    continue  # Missing or unreadable evidence proves nothing.
                if reason:
                    counts[rule] += 1
                    counts['settled'] += 1
                    if apply:
                        row['state'] = 'superseded'
                        row['delivery'].update(final=True, detail=reason)
                        row['card'].pop('edited_state', None)
                        self._save(row)
        return counts

    def retry_undelivered_card(self, ident, *, epoch, now=None):
        """Retry an undelivered open owner card at most once at the same revision.

        Holds the shared store lock for the single state transition so repeated Watch checks
        cannot retry a second time and closed, superseded, expired or already delivered cards
        are never touched.
        """
        if not isinstance(ident, str) or not IDENT.fullmatch(ident) or not self._directory(create=False):
            return {'status': 'missing', 'row': None}
        now = self.clock() if now is None else now
        outcome = {'status': 'skip', 'row': None}

        def attempt(row):
            control = self.store.state()
            if (self.store.foreign() or control.get('mode') != 'normal'
                    or control.get('epoch') != epoch or row.get('epoch') != epoch):
                outcome['status'] = 'skip'
                return
            state = card_delivery_state(row, now)
            if state != 'undelivered':
                outcome['status'] = state
                return
            card = row['card']
            if isinstance(card.get('watch_retry'), dict):
                outcome['status'] = 'retry_failed'
                return
            if card.get('followup') or card.get('other_options'):
                outcome['status'] = 'skip'
                return
            prev_status = card['status']
            retry = {'at': now, 'from_status': prev_status}
            if 'send_failure' in card:
                retry['from_failure'] = card['send_failure']
            if card.get('message_id') is not None:
                retry['from_message_id'] = card['message_id']
            card['watch_retry'] = retry
            if prev_status != 'unsent':
                card['nonce'] = secrets.token_urlsafe(16)
            card['status'] = 'unsent'
            for field in ('message_id', 'owner', 'parts', 'message_date', 'sent_at',
                          'destination_verified', 'send_failure', 'edited_state',
                          'edit_status', 'edited_view'):
                card.pop(field, None)
            outcome['status'] = 'retried'

        try:
            row = self.update(ident, attempt, strict=True)
        except FileNotFoundError:
            return {'status': 'missing', 'row': None}
        outcome['row'] = row
        return outcome

    def claim_card(self, ident, *, use_html=False, _before_write=None):
        def claim(row):
            if (row['state'] != 'open' or row['card']['status'] != 'unsent'
                    or (row.get('html') is True) != use_html or consulting(row)):
                raise Refused('The card was already attempted or the question ended; it is not sent again.')
            if _before_write is not None:
                _before_write(row)
            row['card']['status'] = 'sending'
        return self.update(ident, claim)

    def bind_card(self, ident, *, nonce, message_id=None, owner=None, status='sent', parts=None, message_date=None,
                  send_failure=None, destination_verified=None):
        if status not in ('sent', 'unknown', 'refused') or (status == 'sent' and
                (type(message_id) is not int or message_id <= 0 or type(owner) is not int or owner <= 0)):
            raise Refused('Malformed card receipt.')
        if message_date is not None and (type(message_date) is not int or message_date <= 0):
            raise Refused('Malformed card message date.')
        if destination_verified is not None and (destination_verified is not True or status != 'sent'):
            raise Refused('Malformed card destination receipt.')
        if send_failure is not None and (status == 'sent' or not (
                send_failure in CARD_SEND_FAILURES or type(send_failure) is int and 400 <= send_failure <= 599)):
            raise Refused('Malformed card send failure.')
        if parts is not None and (status != 'sent' or not isinstance(parts, dict)
                or set(parts) != {'state', 'message_ids'} or parts['state'] not in ('sent', 'unknown', 'refused')
                or not isinstance(parts['message_ids'], list) or not parts['message_ids']
                or parts['message_ids'][0] != message_id or any(type(mid) is not int or mid <= 0
                                                               for mid in parts['message_ids'])):
            raise Refused('Malformed continuation receipt.')
        def bind(row):
            card = row['card']
            if not secrets.compare_digest(card['nonce'], str(nonce)):
                raise Refused('Wrong card revision.')
            if card['status'] == 'sent':
                if card.get('message_id') != message_id or card.get('owner') != owner:
                    raise Refused('The card already has another receipt.')
                if parts is not None:
                    previous = card.get('parts')
                    if previous is None or (previous['state'] == 'unknown'
                            and previous['message_ids'] == parts['message_ids'][:len(previous['message_ids'])]):
                        card['parts'] = parts  # a callback may have recovered the original while follow-ons sent
                        if parts['state'] == 'refused':
                            from om_decisions import is_word_confirm
                            if is_word_confirm(row):
                                self._retire(row, 'closed')
                if destination_verified is True:
                    card['destination_verified'] = True
                if message_date is not None and 'message_date' not in card:
                    card['message_date'] = message_date
                return
            if card['status'] not in ('sending', 'unknown'):
                raise Refused('No card send was admitted.')
            card.update(status=status, message_id=message_id, owner=owner)
            if send_failure is not None and ordinary_asked_card(row):
                card['send_failure'] = send_failure
            if status == 'refused' or (parts is not None and parts['state'] == 'refused'):
                from om_decisions import is_word_confirm
                if is_word_confirm(row):
                    self._retire(row, 'closed')
            if status == 'sent':
                card.setdefault('sent_at', self.clock())
                if destination_verified is True:
                    card['destination_verified'] = True
                if message_date is not None:
                    card['message_date'] = message_date
            if parts is not None:
                card['parts'] = parts
        return self.update(ident, bind)

    def by_card(self, *, nonce=None, message_id=None, include_html=True):
        match = None
        for row in self.rows():
            if not include_html and row.get('html') is True:
                continue
            card = row['card']
            if nonce is not None and secrets.compare_digest(card['nonce'], str(nonce)):
                return row
            if (message_id is not None and card.get('message_id') == message_id
                    and card.get('destination_verified') is True):
                if match is not None:
                    raise Refused('This Telegram message has more than one verified card binding.')
                match = row
        if match is not None:
            return match
        raise Refused('This card is not a recorded OS question.')

    def answer(self, *, nonce, message_id, owner, chat, source, option=None, answer=None, media_paths=(), card_date=None):
        self.expire()
        if card_date is not None and (type(card_date) is not int or card_date <= 0):
            raise Refused('Malformed card message date.')
        row = self.by_card(nonce=nonce)
        def decide(row):
            card = row['card']
            if row['state'] == 'open' and row.get('expires_at') is not None and self.clock() >= row['expires_at']:
                row['state'] = 'expired'
                self._save(row)
                raise Refused('This question expired before the answer was recorded.')
            if (card.get('status') != 'sent' or card.get('message_id') != message_id
                    or card.get('owner') != owner or chat != owner):
                raise Refused('The owner, chat or question message does not match this card.')
            if media_paths:
                if (not ordinary_reply_card(row) or option is not None or not reply_source_valid(source)
                        or source['message_id'] <= message_id):
                    raise Refused('This card cannot accept a photo answer.')
                if (row.get('answer_source') == source and row.get('answer') == answer
                        and row.get('answer_media_paths') == list(media_paths)):
                    return
            if row['state'] != 'open':
                raise Refused('The question is already ' + row['state'] + '; its answer was not changed.')
            if row.get('answer_in_tab'):
                raise Refused('Read and answer this question in the coordinator tab; no ordinary answer was recorded.')
            followup = card.get('followup') or {}
            if followup.get('action') and not followup.get('answer_source'):
                raise Refused('Use Back to restore the choices before answering.')
            ship_confirm = is_ship_confirm(row)
            if ship_confirm:
                control = self.store.state()
                if control.get('mode') != 'normal':
                    raise Refused('Administration is stopped; answer after resume.')
                if (type(row.get('epoch')) is not int or type(control.get('epoch')) is not int
                        or row['epoch'] != control['epoch']):
                    raise Refused('Administration changed since this ship card was asked; its answer was not recorded.')
            if row['kind'] == 'decision' or ship_confirm:
                expected_options = ['Ship it', 'Decline'] if ship_confirm else ['Approve', 'Decline']
                if (type(option) is not int or option not in (0, 1) or answer is not None
                        or row['options'] != expected_options or source.get('kind') != 'telegram'
                        or set(source) != {'kind', 'update_id', 'message_id', 'date'}
                        or source.get('message_id') != message_id
                        or any(type(source.get(k)) is not int for k in ('update_id', 'message_id', 'date'))
                        or (ship_confirm and source['update_id'] <= 0)):
                    raise Refused('A decision accepts only an option tap from its verified owner card.')
                from om_decisions import is_drain_confirm
                if is_drain_confirm(row) and option == 0:
                    parts = card.get('parts')
                    if parts is not None and (not isinstance(parts, dict) or parts.get('state') != 'sent'):
                        raise Refused('This DRAINED card was not delivered in full; nothing was approved.')
                row.update(answer_option=option, decision_receipt={'owner': owner, 'chat': chat,
                           'message_id': message_id, 'update_id': source['update_id']})
                if card_date is not None:
                    prev_date = card.get('message_date')
                    card['message_date'] = min(prev_date, card_date) if type(prev_date) is int else card_date
            if media_paths:
                if answer != '':
                    text(answer, 2400)  # Preserve the exact caption.
                row['answer_media_paths'] = list(media_paths)
                value = answer
            elif option is not None:
                if type(option) is not int or not 0 <= option < len(row['options']):
                    raise Refused('That option was not offered on this question.')
                value = row['options'][option]
            else:
                value = text(answer, 2400)
            now_ts = self.clock()
            answered_ts = now_ts
            if (row['kind'] == 'decision' or ship_confirm) and type(source.get('date')) is int:
                # Preserve the earlier first-observed tap timestamp across delayed commits/retries.
                answered_ts = min(now_ts, float(source['date']))
            row.update(state='answered', answer=value, answer_source=source, answered_at=answered_ts)
            applied = row.get('afk_answer') or (row.get('afk_claim') or {}).get('card') or {}
            if (option is not None and value == applied.get('option') and not _afk_touched(card, now_ts)
                    and row['id'] in afk_delivered(self._rows())):
                # The asking agent already has this answer: j3w1 confirms it himself and nothing is sent (#1334).
                row['state'] = 'delivered'
                row['delivery'].update(final=True, afk_confirmed=True,
                                       detail='j3w1 confirmed the Delegated (AFK) answer; nothing more to send.')
        return self.update(row['id'], decide)

    def card_followup(self, *, nonce, message_id, owner, source, action=None, answer=None, bot_sha256=None):
        """Record one reply mode or its direct reply on the original card before Telegram can acknowledge it."""
        row = self.by_card(nonce=nonce)

        def change(row):
            card = row['card']
            mode = card.get('followup') or {}
            if (card['nonce'] != nonce or card.get('status') != 'sent'
                    or card.get('message_id') != message_id or card.get('owner') != owner
                    or row.get('answer_in_tab') or row['kind'] != 'question' or row.get('decision') is not None):
                raise Refused('This reply does not match an eligible owner card.')
            if action is None and source == mode.get('answer_source'):
                return              # replay after the write, even if a change request closed the card
            if (action is not None and source['message_id'] == message_id
                    and source['update_id'] == (mode.get('tap') or {}).get('update_id')):
                return              # Telegram identifies the recorded tap even after the relay clock changes.
            if row['state'] != 'open' or row.get('expires_at') is not None and self.clock() >= row['expires_at']:
                raise Refused('This card is no longer open.')
            if action is not None:
                if source['message_id'] != message_id:
                    raise Refused('This action needs the original owner-card button.')
                if mode and source['update_id'] < mode['tap']['update_id']:
                    raise Refused('This card button is stale.')
                if action == 'b':
                    if not mode.get('action') or mode.get('answer_source'):
                        raise Refused('This card is no longer waiting for a reply.')
                    card['followup'] = {'tap': source}
                elif mode.get('action') and not mode.get('final'):
                    raise Refused('Finish this reply or use Back before choosing again.')
                else:
                    card['followup'] = {'action': action, 'tap': source}
                    if action in ('q', 'c') and reply_bot_valid(bot_sha256):
                        card['followup']['tap_bot_sha256'] = bot_sha256
            else:
                if (not mode.get('action') or mode.get('answer_source') or source['message_id'] <= message_id
                        or source['update_id'] <= mode['tap']['update_id'] or source['date'] < mode['tap']['date']):
                    raise Refused('This reply is outside the active card prompt.')
                text(answer, 4096)    # validate without discarding any of j3w1's original whitespace
                if len(answer.encode('utf-16-le')) > 8192:
                    raise Refused('This reply is longer than one Telegram message.')
                mode.update(answer=answer, answer_source=source, state='answered')
                if mode['action'] == 'c':
                    row['state'] = 'closed'
                if (mode['action'] in ('q', 'c') and reply_bot_valid(bot_sha256)
                        and mode.get('tap_bot_sha256') == bot_sha256 and row['source'].get('kind') == 'orca'):
                    binding = self.reply_origin(row, mode, bot_sha256)
                    if reply_origin_valid(binding):
                        mode['reply_origin'] = binding
            card.pop('edited_state', None)
            card.pop('edited_view', None)
        return self.update(row['id'], change, strict=True)

    def change_edited(self, *, nonce, message_id, owner, source):
        """An owner edit of the exact recorded change message retires reply authority bound to its first text."""
        row = self.by_card(nonce=nonce)

        def change(row):
            card = row['card']
            mode = card.get('followup') or {}
            answer = mode.get('answer_source')
            if (card['nonce'] != nonce or card.get('message_id') != message_id or card.get('owner') != owner
                    or row['kind'] != 'question' or mode.get('action') != 'c' or not reply_source_valid(answer)
                    or answer['message_id'] != source['message_id'] or source['update_id'] <= answer['update_id']):
                raise Refused('This edit does not match a recorded change request on its owner card.')
            mode.setdefault('answer_edited', {'source': source, 'at': self.clock()})
        return self.update(row['id'], change, strict=True)

    @classmethod
    def reply_origin(cls, row, mode, bot):
        card, source = row['card'], mode['answer_source']
        parent = [cls.retirement_binding(row), card['nonce']]
        answer_digest = reply_digest(mode['answer'])
        change = mode['action'] == 'c'
        if change:
            # This origin is written in the same transaction that closes the
            # original card for this exact tap and owner message in its DM.
            parent.extend(('c', row['state'], card['owner'], card['message_id'], mode['tap'], source, answer_digest))
        if mode.get('thread_id') is not None:
            parent.extend(('topic', mode['thread_id']))
        return {'request_id': 'oq-' + key_of([row['id'], 'followup', source['update_id']]), 'parent_id': row['id'],
                'card_message_id': card['message_id'], 'owner': card['owner'], 'epoch': row.get('epoch'), 'source': source,
                'parent_sha256': st.digest(parent), 'bot_sha256': bot, **({'action': 'c'} if change else {}),
                'sender_sha256': st.digest(row['source'].get('observed')), 'question_sha256': answer_digest}

    def followup_delivery(self, row):
        """A normal courier record with a stable identity derived from the recorded reply."""
        mode = row['card']['followup']
        ident = 'oq-' + key_of([row['id'], 'followup', mode['answer_source']['update_id']])
        with self.store.lock():
            try:
                return self._read(ident)
            except FileNotFoundError:
                pass
            current = self._read(row['id'], strict=True)
            current_mode = current['card'].get('followup')
            if (not current_mode or current_mode.get('answer_source') != mode['answer_source']
                    or current_mode.get('answer') != mode['answer'] or current_mode.get('action') != mode['action']):
                raise Refused('The exact owner follow-up changed before delivery.')
            return self._save_followup_delivery(current, ident, current_mode)

    def _save_followup_delivery(self, row, ident, mode, **metadata):
        origin = mode.get('reply_origin')
        now = self.clock()
        return self._save({
            'schema': 1, 'id': ident, 'logical': ident, 'kind': 'question', 'thread': row['thread'],
            'source': row['source'], 'reference': ident, 'revision': row['revision'],
            'question': row['question'], 'options': [], 'state': 'answered', 'created_at': now,
            'epoch': row.get('epoch'), 'expires_at': None, 'answer': mode['answer'],
            'answer_source': mode['answer_source'], 'answered_at': now,
            'card': {'nonce': secrets.token_urlsafe(16), 'status': 'not_required'},
            'delivery': {'retry_id': str(uuid.uuid4()), 'receipt': None},
            'followup_of': row['id'], 'followup_action': mode['action'],
            **({'reply_origin': origin} if reply_origin_valid(origin) else {}), **metadata,
        })

    @staticmethod
    def _discussion_parent(row):
        if (row['source'].get('kind') != 'orca' or row['thread']['route'] != 'standalone'
                or row['delivery'].get('invalidated')):
            return False
        if ordinary_reply_card(row):
            return (row['state'] == 'open' or row['state'] in ('answered', 'unknown', 'delivered')
                    and row.get('answer_source') is not None)
        return (row.get('kind') == 'decision' and (row.get('decision') or {}).get('type') == 'answer'
                and row['state'] == 'open')

    def record_discussion(self, *, nonce, message_id, owner, source, answer, bot_sha256=None, thread_id=None):
        """Record one direct question and its courier job together, without changing the parent answer."""
        text(answer, 4096)
        if (not reply_source_valid(source) or source['message_id'] <= message_id
                or thread_id is not None and (type(thread_id) is not int or thread_id <= 0)):
            raise Refused('This question requires a fresh direct Telegram reply.')
        row = self.by_card(nonce=nonce)
        ident = 'oq-' + key_of([row['id'], 'followup', source['update_id']])
        with self.store.lock():
            row = self._read(row['id'], strict=True)
            card = row['card']
            if (card['nonce'] != nonce or card.get('status') != 'sent'
                    or card.get('message_id') != message_id or card.get('owner') != owner):
                raise Refused('This question does not match the original owner card.')
            try:
                child = self._read(ident, strict=True)
            except FileNotFoundError:
                pass
            else:
                if (child.get('direct_discussion') is True and child.get('followup_of') == row['id']
                        and child.get('answer_source') == source and child.get('answer') == answer
                        and child.get('thread_id') == thread_id):
                    return child
                raise Refused('This Telegram update already recorded a different reply.')
            mode = card.get('followup') or {}
            now = self.clock()
            control = self.store.state()
            if (not self._discussion_parent(row) or mode.get('action') and not mode.get('answer_source')
                    or row['state'] == 'open' and row.get('expires_at') is not None and now >= row['expires_at']
                    or control.get('mode') != 'normal' or row.get('epoch') not in (None, control.get('epoch'))):
                raise Refused('This card cannot take a question.')
            mode = {'action': 'q', 'answer_source': source, 'answer': answer, 'thread_id': thread_id}
            mode['reply_origin'] = self.reply_origin(row, mode, bot_sha256)
            return self._save_followup_delivery(row, ident, mode, direct_discussion=True,
                                                **({'thread_id': thread_id} if thread_id is not None else {}))

    def mark_orphaned(self, ident, proof, *, allow_proved_unsent=False):
        if not _valid_orphan_proof(proof):
            raise Refused('Orphaned answer requires a verified Orca terminal census exit proof.')
        detail = 'Recorded sender terminal is gone (orphaned); delivery stopped.'

        def change(row):
            if row['state'] in SETTLED:
                return
            if row['delivery'].get('receipt') is not None or row['delivery'].get('invalidated'):
                return
            if row['state'] == 'answered' and not row['delivery'].get('attempted_at'):
                pass
            elif allow_proved_unsent and row['state'] == 'unknown' and row['delivery'].get('attempted_at'):
                row['state'] = 'answered'
            else:
                return
            row['delivery']['final'] = True
            row['delivery']['orphaned'] = dict(proof)
            if row['delivery'].get('detail') != detail:
                row['card'].pop('edited_state', None)
                row['card'].pop('edited_view', None)
            row['delivery']['detail'] = detail

        return self.update(ident, change)

    def settle(self, ident, state, *, receipt=None, detail=None, final=None, send_refused=None):
        if state not in STATES:
            raise Refused('Unknown owner-request state.')
        def change(row):
            if row['state'] in SETTLED and row['state'] != state:
                raise Refused('A settled question cannot resume different work.')
            if state == 'delivered' and ((row['kind'] == 'question' and row.get('answer') is None) or not receipt):
                raise Refused('Delivery requires an answer and a native receipt.')
            row['state'] = state
            if receipt:
                delivery = row['delivery']
                previous = delivery.get('receipt')
                acknowledged = (isinstance(previous, dict) and previous.get('stage') == 'asker_acknowledged'
                                and previous.get('request_id') == receipt.get('request_id') == delivery['retry_id'])
                if receipt.get('stage') != 'mailbox_delivered' or not acknowledged:
                    delivery['receipt'] = receipt
            if detail:
                detail_text = text(detail, 400)
                if row['delivery'].get('detail') != detail_text:
                    row['card'].pop('edited_state', None)
                row['delivery']['detail'] = detail_text
            if final is not None:
                row['delivery']['final'] = final
            if send_refused is not None:
                row['delivery']['send_refused'] = send_refused
        return self.update(ident, change)

    @staticmethod
    def retirement_binding(row):
        """The recorded identity and source, including the original native sender; never a successor."""
        return st.digest({k: row.get(k) for k in ('id', 'logical', 'kind', 'thread', 'source', 'reference',
            'revision', 'epoch', 'content', 'created_at')})

    @staticmethod
    def retirement_row_digest(row):
        # Ordinary card refresh bookkeeping may settle after retirement. It is
        # not source/answer/transport authority and must not renew a retirement.
        value = {k: v for k, v in row.items() if k not in ('updated_at', 'owner_retirement')}
        value['card'] = {k: v for k, v in row['card'].items() if k not in ('edited_state', 'edited_view', 'edit_status')}
        return st.digest(value)

    @classmethod
    def retirement_expectation(cls, row, control):
        return {'schema': 'ce-owner-request-retirement-expect/v1', 'id': row['id'],
            'revision': row['revision'], 'row_epoch': row.get('epoch'),
            'binding': cls.retirement_binding(row), 'row': cls.retirement_row_digest(row), 'control': control}

    def retire_notices(self, *, expected=None, owner_guard=None):
        """One locked set check before any writes; retained row receipts make exact retries idempotent.

        A file-write failure can leave a partial batch. Its receipts retain the same set digest,
        so an unchanged retry completes only that batch without another plan or a separate ledger.
        """
        applying = expected is not None
        if applying and (not isinstance(expected, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', expected)
                         or not callable(owner_guard)):
            raise Refused('Apply requires the notice plan digest and the actual owner SSH principal.')
        with self.store.lock():
            rows = self._rows() if self._directory(create=False) else []
            eligible = {r['id'] for r in rows if (_needs_you_candidate(r) or _retirable_delivered_recovery(r))
                        and r['kind'] == 'notice' and r.get('decision') is None
                        and r['state'] in ('open', 'unknown')}
            selected = [r for r in rows if r['id'] in eligible and r.get('source', {}).get('kind') == 'ce']
            retired = [r for r in rows if applying and (r.get('owner_retirement') or {}).get('schema')
                       == 'ce-owner-notices-retirement/v1' and r['owner_retirement'].get('expectation') == expected]
            batch = sorted({r['id']: r for r in selected + retired}.values(), key=lambda r: r['id'])
            digest = st.digest([[r['id'], r['revision']] for r in batch])
            if applying:
                if digest != expected:
                    raise Refused('The notice set or a revision changed; nothing retired. Run a new plan.')
                proof = owner_guard()  # Fresh local facts only; blocking SSH checks happened outside Store.lock.
                if (proof.get('purpose') != 'owner-request-retirement'
                        or proof.get('scope') != st.digest(['owner-notices-retirement', expected])):
                    raise Refused('The owner proof does not cover this exact notice set.')
                principal = proof['principal']
                receipt = st.digest(['owner-notices-retirement', expected, principal, proof['control']])
                for row in batch:
                    prior = row.get('owner_retirement')
                    if (row['kind'] != 'notice' or row.get('decision') is not None
                            or row.get('source', {}).get('kind') != 'ce'
                            or prior and (row['state'] != 'superseded' or prior.get('receipt') != receipt)):
                        raise Refused('A retired notice or its owner session changed; nothing retired.')
                for row in batch:
                    if row.get('owner_retirement'):
                        continue
                    row['state'] = 'superseded'
                    row['owner_retirement'] = {'schema': 'ce-owner-notices-retirement/v1', 'actor': 'root',
                        'principal': principal, 'source': {'kind': 'owner-cli', 'session': principal['session'],
                                                         'tty': principal['tty']},
                        'at': self.clock(), 'epoch': proof['control']['epoch'], 'scope': proof['scope'],
                        'reason': 'owner-requested bulk notice retirement', 'expectation': expected, 'receipt': receipt}
                    self._save(row)
            return batch, digest

    @staticmethod
    def _retire(row, state):
        before = (row['state'], row['delivery'].get('invalidated'))
        if (is_ship_confirm(row) and state in ('closed', 'superseded')
                and row['state'] in ('open', 'answered', 'unknown', 'delivered')
                and row.get('answer') != 'Decline'):
            if row['state'] in ('answered', 'unknown') and row['delivery'].get('attempted_at'):
                row['state'] = 'unknown'
            else:
                row['state'] = state
            row['delivery'].update(invalidated=state, final=True)
        elif (row['state'] in ('answered', 'unknown') and row['delivery'].get('final') is True
              and row['delivery'].get('send_refused') == 'run_not_found'
              and state in ('closed', 'superseded', 'expired')):
            # Proved no-send refusal (including already-orphaned): closing settles the row while preserving attempt/proof evidence.
            row['state'] = state
            row['delivery']['invalidated'] = state
        elif row['state'] in ('answered', 'unknown') and row['delivery'].get('attempted_at'):
            # Native resolution cannot prove what happened to an already-attempted answer.
            row['state'] = 'unknown'
            row['delivery']['invalidated'] = state
        elif row['state'] == 'closed':
            origin = (row['card'].get('followup') or {}).get('reply_origin')
            if reply_origin_valid(origin) and origin.get('action') == 'c':
                # Direct resolution retires reply authority on a card already closed by changes.
                row['delivery'].setdefault('invalidated', state)
        elif row['state'] not in SETTLED:
            row['state'] = state
        if row.get('followup_action') == 'c' and 'reply_origin' in row:
            # Resolving a change follow-up revokes any reply that has not started. Its mail receipt and a
            # recorded Telegram outcome stay as they are.
            row.setdefault('reply_revoked', {'reason': state})
        if before != (row['state'], row['delivery'].get('invalidated')):
            row['card'].pop('edited_state', None)
            row['card'].pop('edited_view', None)

    def retire(self, ident, state, *, expected=None, owner_guard=None, role_guard=None):
        def change(row):
            if role_guard is not None:
                row['role_retirement'] = role_guard(row)
                return self._retire(row, state)
            if expected is None and owner_guard is None:
                return self._retire(row, state)
            if (not isinstance(expected, dict) or not callable(owner_guard) or state != 'superseded'
                    or row.get('kind') != 'question' or row.get('decision') is not None):
                raise Refused('Owner retirement reduces one exact ordinary question only.')
            # The installed CLI performs blocking owner-principal checks before
            # this existing transaction. Its guard rechecks only local facts.
            proof = owner_guard()
            if (proof.get('purpose') != 'owner-request-retirement' or proof.get('scope') != st.digest(expected)
                    or st.canonical(proof.get('control')) != st.canonical(expected.get('control'))
                    or row['id'] != expected.get('id') or self.retirement_binding(row) != expected.get('binding')):
                raise Refused('The exact owner-retirement identity, source or control expectation changed.')
            principal = proof['principal']
            receipt = st.digest(['owner-request-retirement', expected, principal])
            prior = row.get('owner_retirement')
            if prior:
                if (prior.get('receipt') != receipt or st.canonical(prior.get('expectation')) != st.canonical(expected)
                        or row['state'] not in SETTLED and not
                        (row['state'] == 'unknown' and row['delivery'].get('invalidated') == state)):
                    raise Refused('The retired request or owner session changed; inspect its current readback.')
                return
            if st.canonical(self.retirement_expectation(row, proof['control'])) != st.canonical(expected):
                raise Refused('The request revision, row epoch, answer or receipt changed after the plan.')
            self._retire(row, state)
            row['owner_retirement'] = {'schema': 'ce-owner-request-retirement/v1', 'actor': 'root',
                'principal': principal, 'source': {'kind': 'owner-cli', 'session': principal['session'], 'tty': principal['tty']},
                'at': self.clock(), 'epoch': proof['control']['epoch'], 'scope': proof['scope'],
                'reason': 'owner-requested historical card retirement', 'expectation': expected,
                'receipt': receipt, 'after': self.retirement_row_digest(row)}
        row = self.update(ident, change)
        if state in ('superseded', 'expired') and row.get('lead_answer'):
            def invalidate(answer):
                answer.update(state='superseded')
                answer['delivery'].update(invalidated=state, final=True)
            self.update(row['lead_answer'], invalidate)
        return row

    def compact(self, before):
        """Keep settled identity/outcome/receipt forever; discard old ordinary prose explicitly."""
        count = 0
        for row in self.rows():
            if (row['kind'] != 'decision' and row.get('decision') is None and row['state'] in SETTLED
                    and row['updated_at'] < before and not row.get('compacted_at')
                    and (row['kind'] != 'question' or (row['card'].get('edited_state') == row['state']
                         and row['card'].get('edit_status') in ('edited', 'corrected', 'failed', 'not_sent')))):
                def compact(row):
                    row['answer_sha256'] = st.digest(row['answer']) if row.get('answer') else None
                    row.update(question=None, options=[], answer=None, compacted_at=self.clock())
                self.update(row['id'], compact)
                count += 1
        return count


def delivered_notice(delivery):
    receipt = delivery.get('receipt') or {}
    message = receipt.get('telegram_message') if isinstance(receipt, dict) else None
    return delivery.get('final') is True and type(message) is int and message > 0


def _delivered_recovery(row):
    """The owner received this informational notice. Actual recovery debt stays in the manifest."""
    if row['kind'] != 'notice' or row['state'] != 'open' or row.get('source') != {'kind': 'ce'}:
        return False
    delivery = row.get('delivery') or {}
    reference = row.get('reference') or ''
    return (row['thread'] == {'project': 'os', 'task': 'Orca recovery', 'route': 'admin'}
            and re.fullmatch(r'orca-resume:[a-f0-9]{64}', reference)
            and delivered_notice(delivery) and delivery.get('orca_recovery') == {
                'state': 'sent', 'native_returned': True, 'reference': reference})


def _retirable_delivered_recovery(row):
    """Exact CE Orca-resume reports stay hidden from Needs You, but bulk --notices can retire them."""
    return (_delivered_recovery(row) and row.get('decision') is None
            and row.get('options') == [] and isinstance(row.get('card'), dict)
            and row['card'].get('status') == 'unsent'
            and not consulting(row) and not row.get('silent') and not row.get('followup_of'))


def afk_delivered(rows):
    """Cards whose Delegated (AFK) answer reached the asking agent or, for a Pod card, stands in Pod.

    Until then a card still waits for j3w1.
    A question or an Other options tap after that answer reopens the choice, so the card counts as waiting again.
    """
    children = [r for r in rows if isinstance(r, dict) and isinstance(r.get('followup_of'), str)
                and type(r.get('created_at')) in (int, float)]
    answered = {r['followup_of']: r['delivery'].get('attempted_at') or r['created_at'] for r in children
                if r.get('followup_action') == 'afk' and r.get('state') == 'delivered'}
    # Pod's record is seen minutes after the claim, so a question in between counts from the claim on.
    answered.update((r['id'], r.get('afk_claimed_at') or r['afk_recorded_at']) for r in rows
                    if isinstance(r, dict) and r.get('afk_claim') and r.get('afk_recorded_at'))
    return frozenset(answered) - {r['followup_of'] for r in children if r.get('followup_action') != 'afk'
                                  and r['created_at'] > answered.get(r['followup_of'], r['created_at'])}


def _needs_you_candidate(r, afk_answered=frozenset()):
    """The original inbox eligibility, also used by historical notice retirement."""
    return (r['state'] in ('open', 'answered', 'unknown') and not consulting(r)
            and r['card']['status'] != 'preparing'
            and not (r['state'] == 'open' and r['id'] in afk_answered)    # it still takes a tap
            and not r.get('silent') and not r.get('followup_of') and not _delivered_recovery(r)
            # A lead's answer, or a stored yolo application of Pod 0.21 (`ce-derived`), never waited for j3w1.
            and not (r['kind'] == 'decision' and r.get('decision_origin') in ('ce-derived', 'ce-lead')
                     and r['delivery'].get('final'))
            # A confirm card needs j3w1 only while it is open; after the tap only the asking agent's notice is owed.
            and not (((r['kind'] == 'decision' and (r.get('decision') or {}).get('type') == 'confirm')
                      or is_ship_confirm(r))
                     and r['state'] != 'open'))


def _actionable_notice(row):
    """Recognize the persisted writers that report an unresolved condition to j3w1."""
    if row['state'] not in ('open', 'unknown'):
        return False
    source, thread, reference = row['source'], row['thread'], row['reference']
    if source.get('kind') != 'ce' or thread.get('route') != 'admin':
        return False
    if source == {'kind': 'ce'}:
        if thread == {'project': 'CE', 'task': 'Orca maintenance holds', 'route': 'admin'}:
            return reference in ('orca-hold-inventory-unknown', 'notice:orca-pod-hold:maint-pod-hold')
        if thread == {'project': 'CE', 'task': 'Orca session recovery', 'route': 'admin'}:
            from om_orca_resume import WINDOW
            prefix, _, window = reference.partition(':')
            return prefix == 'orca-recovery-unknown' and WINDOW.fullmatch(window) is not None
        return False
    op = thread.get('op')
    if (isinstance(op, str) and st.OP_ID.fullmatch(op)
            and source == {'kind': 'ce', 'op': op}
            and thread.keys() == {'project', 'task', 'route', 'op'}):
        return reference in ('notice:orca-automation-hold:' + op, 'notice:orca-pod-hold:' + op)
    if (source.keys() not in ({'kind', 'role'}, {'kind', 'role', 'requested_route'})
            or not re.fullmatch(r'role-(route_mismatch|usage_limit):[0-9a-f]{24}', reference)):
        return False
    if thread.keys() != {'project', 'task', 'route'}:
        return False
    # Match the recorded seat binding. Earlier owner_report writers used supervisor
    # for the Director and "Lead · PROJECT" for leads. The saved route is context.
    role, project, task = source['role'], thread['project'], thread['task']
    if role in ('director', 'supervisor'):
        return project == 'os' and task == 'Director'
    if role != 'lead' or not isinstance(project, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}', project):
        return False
    return task == f'Lead · {project}' or ('..' not in project and task == f'{project} lead')


def needs_you(rows, *, now=None):
    now = time.time() if now is None else now
    rows = list(rows)
    afk_answered = afk_delivered(rows)
    return [{'id': r['id'], 'project': r['thread']['project'], 'task': r['thread']['task'],
             'kind': r['kind'], 'state': r['state'], 'question': r.get('question'),
             'message_id': r['card'].get('message_id'), 'card_status': r['card']['status']}
            | ({'nonce': r['card']['nonce']} if r['kind'] == 'question' else {})
            | ({'recommendation': hint} if (hint := recommendation(r)[1]) else {})
            | ({'orphaned': True} if is_orphaned_answer(r) else {})
            | ({'detail': card_failure_detail(r['card'])} if missing_card_receipt(r, now) else
               {'detail': r['delivery'].get('detail')} if r['state'] in ('answered', 'unknown') else {})
            for r in rows if _needs_you_candidate(r, afk_answered) and (r['kind'] != 'notice' or _actionable_notice(r))]


def record_notice(admin, op, kind, body, *, reference_key=None, silent=False):
    """Completion/notice delivery obligations survive ordinary operation retention."""
    import html
    # The whole admin thread is hashed into the request id (thread_key), so its fallbacks keep their bytes (#183).
    thread = {'project': (op.get('args') or {}).get('project') or 'CE',
              'task': op.get('summary') or op.get('capability') or 'CE operation', 'route': 'admin', 'op': op['id']}
    # Notifications already passed the admin's redaction; store a compact summary,
    # not the operation output or a copy of a specialized handler's state.
    plain = html.unescape(re.sub(r'<[^>]+>', '', body))[:1800]
    requests = Requests(admin.store, clock=admin.wall)
    return requests.create(
        thread=thread, source={'kind': 'ce', 'op': op['id']}, reference=kind + ':' + (reference_key or op['state']),
        kind=kind, question=text(plain), silent=silent)


def caller_facts(pid, uid, *, proc=pathlib.Path('/proc'), owner_uid=None):
    """Kernel-pinned owner connector; native attribution is checked separately.

    Same-owner software can copy those fields. Native pane/incarnation readback
    catches stale/mistaken identities; this is not hostile same-uid isolation.
    """
    import om_core as c
    import om_peer
    facts = om_peer.proc_facts(pid, proc)
    expected = c.uidgid()[0] if owner_uid is None else owner_uid
    if uid != expected or facts['uids'] != [uid] * 4:
        raise om_peer.Refusal('caller', 'Only the owner account may use the question endpoint.')
    if facts['cgroup'] not in ('/system.slice/orca-serve.service', '/om.slice/om-workloads.slice/orca-serve.service'):
        return {'who': {'kind': 'owner-question-view', 'peer': 'owner-question-view'},
                'cgroup': facts['cgroup'], 'nnp': facts['no_new_privileges']}
    return {'who': {'kind': 'orca-question', 'peer': 'orca-question'},
            'cgroup': facts['cgroup'], 'nnp': facts['no_new_privileges']}


_SENDER_IDENTITY_FIELDS = ('handle', 'incarnationId', 'worktreePath', 'executionHostId', 'agentIdentity')
_ABSENT_TERMINAL_CODES = ('terminal_handle_stale', 'terminal_not_found', 'terminal_gone')


def recipient_retry_at(delivery):
    scheduled = delivery.get('recipient_retry_at')
    if scheduled is None and str(delivery.get('detail') or '').startswith(RECIPIENT_UNREADABLE):
        scheduled = delivery.get('next_check_at')
    return scheduled if type(scheduled) in (int, float) and math.isfinite(scheduled) else None


def verify_sender(who, native, *, check_pane=True, recorded=None):
    reply = native.orca('terminal', 'show', '--terminal', who['handle'])
    result = reply.get('result') if reply.get('ok') is True else None
    row = result.get('terminal') if isinstance(result, dict) else None
    if recorded is not None:
        from om_admin_fam_pod import OUTAGE, _reply_runtime

        if not isinstance(row, dict):
            code = reply.get('code')
            outage = isinstance(code, str) and code in OUTAGE
            if outage or code in _ABSENT_TERMINAL_CODES:
                raise RecipientUnreadable(f'Terminal read returned {code}.', retryable=outage)
            raise RecipientUnreadable('Terminal read returned no identity row.', retryable=_reply_runtime(reply) is not None)
        from om_roles_thin import _is_operator_close_pane
        if _is_operator_close_pane(row, who['handle']):
            raise RecipientUnreadable('The recorded terminal closed.', retryable=False)
        missing = [key for key in _SENDER_IDENTITY_FIELDS if not isinstance(row.get(key), str) or not row[key]]
        if missing:
            agrees = all(row[key] == recorded.get(key) for key in _SENDER_IDENTITY_FIELDS if key not in missing)
            raise RecipientUnreadable('Incomplete terminal fields ' + ', '.join(missing) + '.',
                                      retryable=agrees and _reply_runtime(reply) is not None)
        if not same_sender(row, recorded):
            raise SenderChanged('The recorded agent identity changed; nothing new sent.')
    if (not isinstance(row, dict) or row.get('handle') != who['handle'] or row.get('connected') is not True
            or row.get('orphaned') is True or not row.get('incarnationId') or not row.get('agentIdentity')
            or row.get('executionHostId') != 'local'):
        raise Refused('Orca did not prove this caller\'s live local agent pane and incarnation.')
    if check_pane and str(row.get('tabId')) + ':' + str(row.get('leafId')) != who['pane']:
        raise Refused('The terminal pane changed since the agent started, or the supplied pane does not match; '
                      'the question was not recorded. Start the asking agent in its current pane and retry.')
    return {key: row[key] for key in ('handle', 'incarnationId', 'worktreePath', 'tabId', 'leafId',
                                     'executionHostId', 'agentIdentity')}


def same_sender(first, second):
    return all(first.get(k) == second.get(k) for k in _SENDER_IDENTITY_FIELDS)


def _valid_orphan_proof(proof):
    return (isinstance(proof, dict)
            and proof.get('kind') == 'terminal_census_absent'
            and isinstance(proof.get('terminal'), str) and HANDLE.fullmatch(proof['terminal']) is not None
            and isinstance(proof.get('incarnation'), str) and bool(proof['incarnation'])
            and isinstance(proof.get('orca_runtime'), str) and bool(proof['orca_runtime'])
            and proof.get('show_code') in (*_ABSENT_TERMINAL_CODES, 'operator_close')
            and proof.get('inventory_absent') is True
            and type(proof.get('verified_at')) in (int, float) and math.isfinite(proof['verified_at']))


def is_orphaned_answer(row):
    delivery = row.get('delivery') if isinstance(row, dict) else None
    return (isinstance(row, dict) and row.get('state') == 'answered'
            and isinstance(delivery, dict) and delivery.get('final') is True
            and delivery.get('receipt') is None and not delivery.get('invalidated')
            and _valid_orphan_proof(delivery.get('orphaned')))


def prove_sender_terminal_gone(native, recorded, *, now=None):
    """Prove the recorded sender terminal is permanently absent from Orca's complete local census.

    Fails closed (returns None) if the sender is still present/live, or if Orca's show or
    complete local terminal list is unavailable, truncated, missing runtimeId, or inconsistent.
    """
    import subprocess
    from om_hermes_broker import Refusal as BrokerRefusal
    from om_peer import Refusal as PeerRefusal
    from om_admin_fam_pod import _reply_runtime, inventory_handles

    if not isinstance(recorded, dict) or recorded.get('executionHostId') != 'local':
        return None
    handle = recorded.get('handle')
    incarnation = recorded.get('incarnationId')
    if (not isinstance(handle, str) or not HANDLE.fullmatch(handle)
            or not isinstance(incarnation, str) or not incarnation):
        return None
    read_errors = (OSError, ValueError, subprocess.TimeoutExpired, BrokerRefusal, PeerRefusal)
    try:
        shown = native.orca('terminal', 'show', '--terminal', handle)
    except read_errors:
        return None
    from om_roles_thin import _is_operator_close_pane
    if not isinstance(shown, dict) or shown.get('outage') is True:
        return None
    code = shown.get('code')
    if shown.get('ok') is True and isinstance(shown.get('result'), dict):
        pane = shown['result'].get('terminal')
        if not _is_operator_close_pane(pane, handle) or pane.get('incarnationId') != incarnation:
            return None
        code = 'operator_close'
    elif shown.get('ok') is not False or code not in _ABSENT_TERMINAL_CODES:
        return None
    try:
        listed = native.orca('terminal', 'list', '--environment', 'local', '--limit', '1000')
    except read_errors:
        return None
    if not isinstance(listed, dict) or listed.get('ok') is not True:
        return None
    list_runtime = _reply_runtime(listed)
    if not list_runtime:
        return None
    show_runtime = _reply_runtime(shown)
    if not show_runtime or show_runtime != list_runtime:
        return None
    result = listed.get('result')
    try:
        handles = inventory_handles(result)
    except ValueError:
        return None
    terminals = result.get('terminals') if isinstance(result, dict) else None
    if not isinstance(terminals, list) or len(handles) != len(terminals) or handle in handles:
        return None
    return {
        'kind': 'terminal_census_absent',
        'terminal': handle,
        'incarnation': incarnation,
        'orca_runtime': list_runtime,
        'show_code': code,
        'inventory_absent': True,
        'verified_at': time.time() if now is None else now,
    }


def _read_current_run(native, handle):
    """One `orchestration run-current` read -> (run_id, run, proved_none).

    `proved_none` is True only when Orca answered ok=True with an explicit result.run=None.
    An error, missing `run` key, foreign coordinator_handle, or malformed Run leaves both
    `run_id` None and `proved_none` False (#439)."""
    current = native.orca('orchestration', 'run-current', '--from', handle)
    result = current.get('result') if isinstance(current, dict) and current.get('ok') is True else None
    if not isinstance(result, dict) or 'run' not in result:
        return None, None, False
    run = result['run']
    if run is None:
        return None, None, True
    if (isinstance(run, dict) and run.get('coordinator_handle') == handle
            and isinstance(run.get('id'), str) and re.fullmatch(r'run_[A-Za-z0-9_-]{1,64}', run['id'])):
        return run['id'], run, False
    return None, None, False


def answer_run_detail(native, handle):
    run_id, run, _ = _read_current_run(native, handle)
    return run_id, run


def answer_run(native, handle):
    return answer_run_detail(native, handle)[0]


_DEFAULT_ANSWER_RUN = answer_run


def _current_run_status(native, handle, *, check_none: bool = True):
    """Return (run_id, proved_none) from a single `run-current` read unless `answer_run` is patched."""
    if answer_run is _DEFAULT_ANSWER_RUN:
        run_id, _, proved_none = _read_current_run(native, handle)
        return run_id, proved_none if check_none else False
    run_id = answer_run(native, handle)
    if run_id is not None or not check_none:
        return run_id, False
    return None, _read_current_run(native, handle)[2]


def _run_owner_child(name, argv):
    """Run j3w1's command with its terminal intact; return its exit status, end time and one-line receipt."""
    import signal
    import subprocess
    from om_shared_fmt import short_time

    # Ctrl+C reaches the child too. It is the child's to answer: subprocess would kill it 0.25 s into its rollback.
    # A handler, not SIG_IGN: the child would inherit that.
    before = signal.signal(signal.SIGINT, lambda *_: None)
    # Keep stdout/stderr, stdin and the original entry point for commands that replace their process.
    try:
        status = subprocess.run(argv, check=False).returncode
    finally:
        signal.signal(signal.SIGINT, before)
    status = 128 - status if status < 0 else status
    ended = time.time()
    return status, ended, f'{name} exited with status {status} at {short_time(ended, ended)}.'


def _apply_to_step(store, command_argv, status, ended, body, request_id=None):
    try:
        from om_work.board import apply_owner_command_result

        apply_owner_command_result(store, command_argv=command_argv, exit_status=status, receipt=body, now=ended,
                                   request_id=request_id)
    except Exception:
        pass  # The command already ended; never alter its exit status.


def run_step_command(name, argv, *, command_argv):
    """Run a plain command of j3w1's own session that is an open Workboard step, and settle that step (#1355).

    None when there is no such step or the session is not j3w1's: the caller then runs the command as always."""
    try:
        from om_admin import owner_principal
        from om_work.board import owner_command_has_step

        store = st.Store()
        if not owner_command_has_step(store, command_argv):
            return None
        owner_principal()
    except Exception:
        return None
    status, ended, body = _run_owner_child(name, argv)
    _apply_to_step(store, command_argv, status, ended, body)
    return status


def run_owner_command(ident, name, argv, *, command_argv):
    """Run the owner's normal CLI invocation with tty intact and mail only its exit receipt."""
    import sys
    from om_admin import Refusal, owner_principal
    from om_admin_fam_pod import Native, send_to_run
    from omctl.model import Refused as CLIRefused

    try:
        owner_principal()
    except Refusal as error:
        raise CLIRefused(str(error)) from None
    requests = Requests()
    try:
        row = requests.get(ident, strict=True)
    except FileNotFoundError:
        raise CLIRefused('No owner request matches that exact reference.') from None
    except Refused as error:
        raise CLIRefused(str(error)) from None
    source = row['source']
    run, sender = source.get('answer_run'), source.get('observed') or {}
    handle = sender.get('handle')
    if row.get('id') != ident or source.get('kind') != 'orca' or not run or not handle:
        raise CLIRefused('That owner request has no recorded asking Run.')
    native = Native(row['thread']['project'])

    def verify_destination():
        verify_sender({'handle': handle}, native, check_pane=False, recorded=sender)
        if answer_run(native, handle) != run:
            raise Refused('The recorded asking Run could not be verified.')

    try:
        verify_destination()
    except (OSError, ValueError):
        raise CLIRefused('The recorded asking Run could not be verified.') from None

    status, ended, body = _run_owner_child(name, argv)
    delivered = False
    try:
        verify_destination()
        result = send_to_run(native, run, 'OS owner command result', body,
                             retry_request=str(uuid.uuid4()), require_message_receipt=True)
        delivered = result.get('state') == 'verified' and bool(result.get('message'))
    except Exception:
        pass  # The command already ended. Its exit status and output remain the owner's result.
    if delivered:
        _apply_to_step(requests.store, command_argv, status, ended, body, ident)
        return status
    print('OS could not verify delivery of the command result to the recorded Run.', file=sys.stderr)
    return status


def principal_context():
    """Cheap kernel/terminal facts for the final leaf check, without a blocking native read."""
    return {'euid': os.geteuid(), 'loginuid': pathlib.Path('/proc/self/loginuid').read_text().strip(),
            'sudo_uid': os.environ.get('SUDO_UID'), 'cgroup': pathlib.Path('/proc/self/cgroup').read_text().strip(),
            'tty': os.ttyname(0) if os.isatty(0) and os.isatty(1) else None}


def open_steps_view(store):
    """j3w1's open Workboard steps; the Director closes by hand those that no command of j3w1 settles (#1355)."""
    from om_work.board import Board
    try:
        steps = Board(store).read(wait=False)['steps']
    except (OSError, ValueError, st.StoreError):
        return {'steps': None}
    return {'steps': [{key: step[key] for key in ('id', 'title', 'created')} for step in steps if step['status'] == 'open']}


def _saved_request_proved_run_not_found(saved, rid):
    if not isinstance(saved, dict) or saved.get('requestId') != rid or saved.get('state') != 'failed':
        return False
    if saved.get('method') not in (None, 'orchestration.send'):
        return False
    if saved.get('message') is not None:
        return False
    receipt = saved.get('receipt')
    if isinstance(receipt, dict) and receipt.get('message') is not None:
        return False
    err = saved.get('error')
    err_code = err.get('code') if isinstance(err, dict) else saved.get('code')
    return err_code == 'run_not_found'


def _frozen_send_proved_unsent(row, native):
    """True only when a frozen unknown mail attempt has terminal no-effect Orca evidence bound to its exact send."""
    if not isinstance(row, dict) or row.get('state') != 'unknown':
        return False
    delivery = row.get('delivery')
    if (not isinstance(delivery, dict) or delivery.get('final') is not True
            or not delivery.get('attempted_at')
            or delivery.get('receipt') is not None or delivery.get('invalidated')):
        return False
    send = delivery.get('mail')
    rid = delivery.get('retry_id')
    if not isinstance(send, dict) or not isinstance(rid, str) or not rid or send.get('retry_request') != rid:
        return False
    try:
        shown = native.orca('orchestration', 'request-show', '--request', rid)
    except (OSError, ValueError):
        return False
    if not isinstance(shown, dict) or shown.get('ok') is not True:
        return False
    saved = shown.get('result') if isinstance(shown.get('result'), dict) else None
    if not saved or saved.get('requestId') != rid or saved.get('state') != 'failed':
        return False
    if saved.get('method') not in (None, 'orchestration.send'):
        return False
    if saved.get('message') is not None:
        return False
    receipt = saved.get('receipt')
    if isinstance(receipt, dict) and receipt.get('message') is not None:
        return False
    err = saved.get('error')
    err_code = err.get('code') if isinstance(err, dict) else saved.get('code')
    return (saved.get('missing_mail') is True or err_code == 'run_not_found'
            or delivery.get('send_refused') == 'run_not_found')


def _verify_objective_successor(observer, task, expected_wt, caller_run, old_run):
    """Verify caller holds the open Pod objective in expected_wt and the original asker belonged to that same Run."""
    if not isinstance(old_run, str) or not RUN_ID.fullmatch(old_run) or old_run != caller_run:
        return False
    try:
        pod_info = observer.pod_objective(task, timeout=15, local=True)
    except (OSError, ValueError):
        return False
    if (not isinstance(pod_info, dict) or pod_info.get('objective') != task
            or pod_info.get('state') != 'open' or pod_info.get('run') != caller_run):
        return False
    if 'worktree' in pod_info:
        return pod_info.get('worktree') == expected_wt
    try:
        pod_rows = observer.pod_objectives(timeout=15)
    except Exception:
        return False
    if not isinstance(pod_rows, list):
        return False
    matches = [r for r in pod_rows
               if getattr(r, 'problem', None) is None and getattr(r, 'objective', None) == task
               and getattr(r, 'run', None) == caller_run and getattr(r, 'worktree', None) == expected_wt]
    return len(matches) == 1


def _verify_standing_role_peer(record, attribution, peer):
    """Bind the connecting socket peer to a settled standing role's fenced provider process."""
    from om_admin_callers import _verified_standing_caller
    from om_roles_thin import settled_standing_role

    if not settled_standing_role(record):
        return
    peer_pid = getattr(peer, 'pid', None)
    if type(peer_pid) is not int or peer_pid <= 0:
        raise Refused('Standing role authority requires a kernel-pinned peer process.')
    try:
        _verified_standing_caller(record, peer_pid=peer_pid, pane=attribution['pane'], checkpoint='sender')
    except Refused:
        raise
    except (ValueError, OSError) as error:
        raise Refused(str(error)) from None


def _orphan_retirement_view(row):
    thread = row.get('thread') or {}
    return {
        'id': row['id'],
        'kind': row['kind'],
        'reference': row['reference'],
        'revision': row['revision'],
        'state': row['state'],
        'epoch': row.get('epoch'),
        'thread': {k: thread[k] for k in ('project', 'task', 'route') if k in thread},
        'orphan_retirement': dict(row['orphan_retirement']),
    }


def _orphan_takeover_view(row, *, role_seat=None):
    view = _readback_view(row, role_seat=role_seat)
    if media := row.get('answer_media_paths'):
        view['answer_media_paths'] = list(media)
    view['orphan_takeover'] = dict(row['orphan_takeover'])
    return view


def _eligible_orphan_ordinary(row, epoch):
    """Ordinary answered question eligibility using delivery evidence (including photo-only answers)."""
    blocked = ('decision', 'decision_origin', 'decision_seal', 'followup_of', 'followup_action',
               'other_options_card', 'direct_discussion', 'answer_in_tab', 'silent', 'compacted_at')
    if (not isinstance(row, dict) or row.get('kind') != 'question' or is_ship_confirm(row) or consulting(row)
            or any(row.get(k) for k in blocked) or not isinstance(row.get('source'), dict)
            or row['source'].get('kind') != 'orca' or (row.get('thread') or {}).get('route') != 'standalone'
            or (row.get('epoch') is not None and row['epoch'] != epoch)
            or row.get('state') not in ('answered', 'unknown') or not verified_answer_evidence(row)
            or (row.get('delivery') or {}).get('invalidated')
            or SIGN_IN_REQUEST.search(str(row.get('question') or ''))):
        return False
    question = row.get('question')
    if question is not None:
        try:
            text(question)
        except Refused:
            return False
    return True


def _valid_role_seat(seat):
    from om_roles_thin import RecordError, identity
    try:
        return isinstance(seat, dict) and set(seat) == {'role', 'project'} and identity(seat['role'], seat['project']) == (seat['role'], seat['project'])
    except RecordError:
        return False


def _role_seat_for_path(sender, project):
    from om_roles_thin import RecordError, placement
    worktree = sender.get('worktreePath')
    try:
        place = placement(pathlib.Path(worktree).name, project) if sender.get('executionHostId') == 'local' and isinstance(worktree, str) else None
    except RecordError:
        return None
    return (place['role'], place['project']) if place and worktree == place['worktree'] else None


def _verified_role_record_locked(store, role, project, sender, caller_run):
    """Return (record, worktree, all_rows) for an authoritative running role under store lock, or None."""
    from om_roles_thin import RecordError, RoleRecords, placement
    if not isinstance(caller_run, str) or not RUN_ID.fullmatch(caller_run):
        return None
    try:
        worktree, records = placement(role, project)['worktree'], RoleRecords(store)
        record = records.get_locked(role, project, strict=True)
    except (RecordError, OSError, ValueError, st.StoreError):
        return None
    if (not record or record.get('state') != 'running' or record.get('pending') or record.get('exit_proof')
            or sender.get('worktreePath') != worktree or sender.get('executionHostId') != 'local'
            or (record.get('host'), record.get('role'), record.get('project'), record.get('worktree'),
                record.get('terminal'), record.get('incarnation'), record.get('run'))
            != ('local', role, project, worktree, sender.get('handle'), sender.get('incarnationId'), caller_run)):
        return None
    inv = records.inspect_rows(include_unstarted=True)
    if not inv['ok'] or any(
            (o.get('role'), o.get('project')) != (role, project) and o.get('state') == 'running'
            and (o.get('terminal') == sender.get('handle') or o.get('worktree') == worktree or o.get('run') == caller_run)
            for o in inv['rows']):
        return None
    return record, worktree, inv['rows']


def _standing_run_mismatch_refusal(store, role, project, sender, caller_run, *, settled_only=False):
    """If `sender` is the live standing seat on another Run (or none), return a Refused naming reason and command."""
    from om_roles_thin import RecordError, RoleRecords, placement, settled_standing_role
    try:
        worktree, records = placement(role, project)['worktree'], RoleRecords(store)
        record = records.get_locked(role, project, strict=True)
    except (RecordError, OSError, ValueError, st.StoreError):
        return None
    if (not record or record.get('state') != 'running' or record.get('pending') or record.get('exit_proof')
            or (settled_only and not settled_standing_role(record))
            or sender.get('worktreePath') != worktree or sender.get('executionHostId') != 'local'
            or (record.get('host'), record.get('role'), record.get('project'), record.get('worktree'),
                record.get('terminal'), record.get('incarnation'))
            != ('local', role, project, worktree, sender.get('handle'), sender.get('incarnationId'))):
        return None
    standing_run = record.get('run')
    if not isinstance(standing_run, str) or not RUN_ID.fullmatch(standing_run) or caller_run == standing_run:
        return None
    inv = records.inspect_rows(include_unstarted=True)
    if not inv['ok'] or any(
            (o.get('role'), o.get('project')) != (role, project) and o.get('state') == 'running'
            and (o.get('terminal') == sender.get('handle') or o.get('worktree') == worktree
                 or o.get('run') == standing_run)
            for o in inv['rows']):
        return None
    held = f'Run {caller_run}' if isinstance(caller_run, str) and RUN_ID.fullmatch(caller_run) else 'no Run'
    return Refused(
        f'run_current_mismatch: this seat is on {held}, not its standing Run {standing_run}. '
        f'Run `orca orchestration run-use --id {standing_run}` to return to the standing Run.'
    )


def _eligible_answered_ordinary(row, epoch):
    blocked = ('decision', 'decision_origin', 'decision_seal', 'followup_of', 'followup_action',
               'other_options_card', 'direct_discussion', 'answer_in_tab', 'silent', 'compacted_at')
    if (not isinstance(row, dict) or row.get('kind') != 'question' or is_ship_confirm(row) or consulting(row)
            or any(row.get(k) for k in blocked) or not isinstance(row.get('source'), dict)
            or row['source'].get('kind') != 'orca' or (row.get('thread') or {}).get('route') != 'standalone'
            or (row.get('epoch') is not None and row['epoch'] != epoch)
            or row.get('state') not in ('answered', 'delivered', 'unknown') or row.get('answer') is None
            or not reply_source_valid(row.get('answer_source')) or (row.get('delivery') or {}).get('invalidated')
            or SIGN_IN_REQUEST.search(str(row.get('question') or ''))):
        return False
    try:
        return all(text(row[k]) for k in ('answer', 'question') if k == 'answer' or row.get(k) is not None)
    except Refused:
        return False


def _role_owns_answered_ordinary_locked(record, worktree, all_rows, role, project, row):
    """Prove stable seat ownership via source.role_seat or pre-feature native role history (slot_exited)."""
    from om_roles_thin import slot_exited
    old = row['source'].get('observed')
    if (not isinstance(old, dict) or old.get('worktreePath') != worktree or old.get('executionHostId') != 'local'
            or not isinstance(old.get('handle'), str) or not HANDLE.fullmatch(old['handle'])
            or not isinstance(old.get('incarnationId'), str) or not old['incarnationId']
            or row.get('thread') != {'project': project, 'task': role, 'route': 'standalone', 'host': 'local',
                                     'terminal': old['handle'], 'incarnation': old['incarnationId']}):
        return False
    if 'role_seat' in row['source']:
        return _valid_role_seat(row['source']['role_seat']) and row['source']['role_seat'] == {'role': role, 'project': project}
    old_h, old_inc, old_run = old['handle'], old['incarnationId'], row['source'].get('answer_run')
    if old_run is not None and (not isinstance(old_run, str) or not RUN_ID.fullmatch(old_run)):
        return False
    if any((o.get('role'), o.get('project')) != (role, project) and (
            (o.get('terminal'), o.get('incarnation')) == (old_h, old_inc) or slot_exited(o, old_h, old_inc)
            or any(isinstance(e, dict) and isinstance(e.get('previous'), dict)
                   and (e['previous'].get('terminal'), e['previous'].get('incarnation')) == (old_h, old_inc)
                   for e in (o.get('runtime_history') or ())))
           for o in all_rows) or not slot_exited(record, old_h, old_inc):
        return False
    return any(isinstance(p, dict) and (p.get('terminal'), p.get('incarnation')) == (old_h, old_inc)
               and p.get('role') in (None, role) and p.get('project') in (None, project)
               and p.get('worktree') in (None, worktree) and p.get('host') in (None, 'local')
               and (old_run is None or p.get('run') == old_run)
               for p in (e.get('prior') if isinstance(e, dict) and isinstance(e.get('prior'), dict) else e
                         for e in (record.get('runtime_history') or ())))


def _readback_view(row, *, role_seat=None):
    thread, state = row.get('thread') or {}, row.get('state')
    status = (state if state in ('delivered', 'unknown')
              else 'orphaned' if is_orphaned_answer(row)
              else ('undelivered' if (row.get('delivery') or {}).get('final') else 'pending'))
    answered_at = next((v for v in (row.get('answered_at'), (row.get('answer_source') or {}).get('date'))
                        if type(v) in (int, float) and math.isfinite(v) and v > 0), None)
    view = {k: row.get(k) for k in ('id', 'kind', 'reference', 'revision', 'state', 'question', 'answer', 'created_at', 'updated_at', 'epoch')}
    view.update(thread={k: thread[k] for k in ('project', 'task', 'route') if k in thread},
                options=list(row.get('options') or []), has_parts=bool(row.get('parts')),
                answered_at=answered_at, delivery_status=status)
    return {**view, 'role_seat': dict(role_seat)} if role_seat is not None else view


class Service:
    """The existing root admission process serves these narrow inbox operations."""
    def __init__(self, admin, *, native=None, clock=None, ingress_reader=None):
        self.admin = admin
        self.requests = Requests(admin.store, clock=clock or admin.wall)
        self.native = native
        self.ingress_reader = ingress_reader

    def _read_ingress(self, *, distinguish_failure=False):
        if self.ingress_reader is not None:
            return self.ingress_reader()
        if distinguish_failure:
            return read_relay_ingress_snapshot(distinguish_failure=True)
        return read_relay_ingress_snapshot()

    def _director_card(self, req, peer):
        from om_core import checked_keys
        from om_admin_callers import CallerFlow, _role_sender

        checked_keys(req, {'v', 'op', 'sender'})
        role = _role_sender(CallerFlow(self.admin, native=self.native), req, peer)
        if role.get('role') != 'director':
            raise Refused('Only the current Director can read the state card sources.')
        try:
            rows = self.requests.rows()
        except (OSError, ValueError, st.StoreError, Refused):
            rows = None
        result = director_card_sources(rows, self._read_ingress(distinguish_failure=True),
                                       state=self.admin.state(), now=self.requests.clock())
        peer.check()
        return {'ok': True, **result}

    def _afk(self, req, who, peer):
        import subprocess

        import om_afk
        from om_admin import Refusal, owner_ssh_session
        from om_core import checked_keys

        op, kind = req['op'], who['kind']
        if op == 'owner.afk.observe':
            if peer is None or kind != 'relay':
                raise Refused('AFK activity requires the pinned Telegram relay.')
            peer.check()
            try:
                checked_keys(req, {'v', 'op', 'update_id', 'at'}, {'words'})
                words = om_afk.telegram_switch_words(req.get('words'))
                if 'words' in req and words is None:
                    raise ValueError('Invalid AFK Telegram switch words.')
                state, now = om_afk.transition(self.admin.store, now=self.requests.clock, source='telegram',
                                               event=(req['update_id'], req['at']), words=words, check=peer.check)
            except ValueError as error:
                raise Refused(str(error)) from None
            return {'ok': True, 'afk': state, 'now': now}
        if peer is None or kind not in ('orca-question', 'owner-question-view'):
            raise Refused('AFK mode requires a verified OS seat or the owner shell.')
        peer.check()
        keys = {'v', 'op'} | ({'sender'} if kind == 'orca-question' else set())
        if op == 'owner.afk.start':
            keys.add('words')
        checked_keys(req, keys)
        source = None
        check = None
        words = req.get('words')
        if op != 'owner.afk.status':
            if kind != 'owner-question-view':
                raise Refused('AFK mode toggles require the owner SSH session.')
            if op == 'owner.afk.start' and (not isinstance(words, str) or not words.strip()):
                raise Refused('AFK mode requires nonempty start words.')
            def check():
                peer.check()
                try:
                    uid, group = peer.uid, peer.initial['cgroup']
                    if not re.fullmatch(rf'/user\.slice/user-{uid}\.slice/session-\d+\.scope', group):
                        raise Refused('AFK mode toggles require the owner SSH session.')
                    owner_ssh_session(group, uid, timeout=1)
                except (Refusal, OSError, subprocess.TimeoutExpired, AttributeError, KeyError):
                    raise Refused('AFK mode toggles require the owner SSH session.') from None
                peer.check()

            check()
            source = 'switch'
        try:
            state, now = om_afk.transition(self.admin.store, now=self.requests.clock, source=source,
                                           words=words, check=check)
        except ValueError as error:
            raise Refused(str(error)) from None
        peer.check()
        return {'ok': True, 'afk': state, 'now': now}

    def _native(self, project):
        if self.native is not None:
            return self.native
        from om_admin_fam_pod import Native
        return Native(project)

    def internal(self, req, who, peer=None):
        import om_core as c
        op = req.get('op')
        html_cards = req.get('v') == 2 and who['kind'] == 'relay' and op in HTML_CARD_READS
        card_bind_v2 = req.get('v') == 2 and who['kind'] == 'relay' and op == 'owner.card.bind'
        if req.get('v') != 1 and not (html_cards or card_bind_v2):
            raise Refused(OWNER_PROTOCOL_UNKNOWN)
        if str(op).startswith('board.'):
            # The Workboard (#362): any verified peer reads; only j3w1's own shell and the Director's tab write.
            from om_work.board import internal
            return internal(self.admin, req, who, peer, clock=self.requests.clock)
        if op == 'owner.director_card':
            if who['kind'] != 'orca-question' or peer is None:
                raise Refused('Only the current Director can read the state card sources.')
            return self._director_card(req, peer)
        if op in ('owner.afk.status', 'owner.afk.start', 'owner.afk.end', 'owner.afk.observe'):
            return self._afk(req, who, peer)
        if who['kind'] == 'owner-question-view':
            c.checked_keys(req, {'v', 'op'})
            if op != 'owner.needs_you' or peer is None:
                raise Refused('Outside Orca the owner endpoint only reads Needs you.')
            peer.check()
            return {'ok': True, 'requests': needs_you(self.requests.rows(), now=self.requests.clock()),
                    **open_steps_view(self.admin.store)}
        if who['kind'] == 'orca-question':
            if op not in ('owner.ask', 'owner.read', 'owner.needs_you', 'owner.close', 'owner.ack', 'owner.reply',
                          'owner.coordinator_exception', 'owner.afk.delegate', 'owner.afk.select'):
                raise Refused('This endpoint only accepts an agent question, its resolution or the inbox view.')
            if peer is None:
                raise Refused('The connector must be kernel-pinned.')
            peer.check()
            if op == 'owner.needs_you':
                c.checked_keys(req, {'v', 'op'})
                return {'ok': True, 'requests': needs_you(self.requests.rows(), now=self.requests.clock()),
                        **open_steps_view(self.admin.store)}
            if op == 'owner.coordinator_exception':
                approved = self._coordinator_exception(req)
                peer.check()
                return {'ok': True, 'approved': approved}
            return self._standalone(req, who, peer)
        if who['kind'] not in ('relay', 'monitor') or not str(op).startswith('owner.'):
            raise Refused('Only OS\'s relay and monitor operate request cards and answers.')
        if op in ('owner.reply.pending', 'owner.reply.begin', 'owner.reply.outcome'):
            if who['kind'] != 'relay' or peer is None:
                raise Refused('A reply proof requires the kernel-pinned Telegram relay.')
            return {'owner.reply.pending': self._reply_pending, 'owner.reply.begin': self._reply_begin,
                    'owner.reply.outcome': self._reply_outcome}[op](req, peer)
        if peer is not None:
            peer.check()
        if op in ('owner.answer', 'owner.card.reply_mode', 'owner.card.reply', 'owner.card.discuss',
                  'owner.card.other_options') and self.admin.state().get('mode') != 'normal':
            raise Refused('Administration is stopped; answer after resume.')
        self.requests.expire()
        self.requests.retire_epoch(self.admin.state().get('epoch'))
        if op in ('owner.needs_you', 'owner.cards'):
            if op == 'owner.cards':
                from om_orca_maintenance import reconcile_pod_drain_hold
                reconcile_pod_drain_hold(self.admin)
            c.checked_keys(req, {'v', 'op'})
            rows = self.requests.rows()
            if op == 'owner.cards':
                for i, row in enumerate(rows):
                    if (row.get('silent') and row['kind'] == 'notice' and row['reference'] == 'notice:lead-fyi'
                            and row['state'] not in SETTLED):
                        # #403: a lead's FYI about its answer to a Pod 0.21 question, which an earlier release
                        # recorded and sent; nothing is sent any more and the record is kept, settled once.
                        rows[i] = row = self.requests.settle(row['id'], 'superseded', final=True,
                                                             detail='OS no longer sends lead FYIs; nothing was sent')
                    now = self.requests.clock()
                    view = card_view(row, now=now, store=self.admin.store)
                    if (row['state'] in SETTLED and row['card']['status'] in ('unsent', 'refused')
                            and not row['card'].get('message_id')
                            and (row['card'].get('edited_state') != row['state']
                                 or row['card'].get('edited_view') != view)):
                        def mark_not_sent(r, _now=now):
                            current_view = card_view(r, now=_now, store=self.admin.store)
                            r['card'].update(edited_state=r['state'], edit_status='not_sent')
                            if current_view is not None:
                                r['card']['edited_view'] = current_view
                            else:
                                r['card'].pop('edited_view', None)
                        rows[i] = self.requests.update(row['id'], mark_not_sent)
            if op == 'owner.needs_you':
                if who['kind'] == 'relay' and not html_cards:
                    rows = [dict(row, card=_legacy_card_stub()) if row.get('html') is True else row for row in rows]
                return {'ok': True, 'requests': needs_you(rows, now=self.requests.clock())}
            now = self.requests.clock()
            cards = []
            ids = {row['id'] for row in rows}
            def _with_restart_facts(row_in):
                if not isinstance(row_in, dict) or row_in.get('state') != 'open':
                    return row_in
                dec = row_in.get('decision')
                if not isinstance(dec, dict) or dec.get('capability') not in (
                        'dev.orca.maintain', 'dev.reboot', 'dev.system.maintain'):
                    return row_in
                try:
                    import om_orca_maintenance as om
                    facts = om.restart_card_facts(self.admin.store, dec)
                    if facts:
                        return dict(row_in, restart_facts=facts)
                except Exception:
                    pass
                return row_in

            for row in rows:
                due = delivery_due(row, now)
                if op == 'owner.cards' and (pending := pending_other_options(row)):
                    due |= pending['id'] not in ids
                if not html_cards and row.get('html') is True:
                    # A legacy relay can wake delivery, but never send or edit this card.
                    row = dict(row, card=_legacy_card_stub())
                card = row['card']
                if due or (not row.get('compacted_at') and not consulting(row)
                           and card['status'] not in ('not_required', 'preparing')
                           and (row['state'] not in SETTLED
                                or (card.get('message_id') and card.get('edit_status') == 'unknown')
                                or card.get('edited_state') != row['state']
                                or card.get('edited_view') != card_view(row, now=now, store=self.admin.store))):
                    card_row = {**row, 'delivery_due': due}
                    if row['state'] != 'open' and card.get('message_id'):
                        card_row['redraw_binding'] = self.requests.retirement_row_digest(row)
                    cards.append(_with_restart_facts(card_row))
            return {'ok': True, 'requests': cards}
        if who['kind'] != 'relay':
            raise Refused('Only OS\'s Telegram relay binds an owner answer or a card.')
        if op == 'owner.card.lookup':
            c.checked_keys(req, {'v', 'op'}, {'nonce', 'message_id'})
            if set(req) - {'v', 'op'} not in ({'nonce'}, {'message_id'}):
                raise Refused('Look up exactly one card binding.')
            return {'ok': True, 'reply_origin_supported': True,
                    'request': self.requests.by_card(include_html=html_cards,
                        **{k: req[k] for k in ('nonce', 'message_id') if k in req})}
        if op == 'owner.card.claim':
            c.checked_keys(req, {'v', 'op', 'id'}, {'html'})
            if 'html' in req and req['html'] is not True:
                raise Refused('Invalid HTML opt-in.')
            import om_decisions as decisions

            def _attach_restart_facts(row_in):
                if not isinstance(row_in, dict) or row_in.get('state') != 'open':
                    return row_in
                dec = row_in.get('decision')
                if not isinstance(dec, dict) or dec.get('capability') not in (
                        'dev.orca.maintain', 'dev.reboot', 'dev.system.maintain'):
                    return row_in
                try:
                    import om_orca_maintenance as om
                    facts = om.restart_card_facts(self.admin.store, dec)
                    if facts:
                        return dict(row_in, restart_facts=facts)
                except Exception:
                    pass
                return row_in

            row = self.requests.get(req['id'])
            if decisions.is_drain_confirm(row) and 'html' not in req:
                if row['decision']['capability'] == 'dev.orca.maintain':
                    from om_orca_maintenance import claim_pod_drain_card
                    preview = _attach_restart_facts(row)
                    facts = preview.get('restart_facts')
                    claimed = claim_pod_drain_card(self.admin, self.requests, row, peer=peer, restart_facts=facts)
                    if facts and claimed.get('state') == 'open':
                        claimed = dict(claimed, restart_facts=facts)
                    return {'ok': True, 'request': claimed}
                import om_orca_maintenance as om
                # Size the exact card we return. Attaching package facts after
                # sizing can send the relay to a list we never published.
                preview = _attach_restart_facts(row)
                if om.drain_names_need_workboard(preview):
                    om.publish_drain_list(workboard_card_id(row['id']), row['decision']['binding'])
                claimed = self.requests.claim_card(req['id'])
                if 'restart_facts' in preview:
                    claimed = dict(claimed, restart_facts=preview['restart_facts'])
                return {'ok': True, 'request': claimed, 'send_failure_supported': ordinary_asked_card(claimed)}
            row = self.requests.claim_card(req['id'], use_html=req.get('html', False))
            return {'ok': True, 'request': _attach_restart_facts(row), 'send_failure_supported': ordinary_asked_card(row)}
        if op == 'owner.card.bind':
            c.checked_keys(req, {'v', 'op', 'id', 'nonce', 'status'},
                           {'message_id', 'owner', 'parts', 'message_date', 'send_failure'}
                           | ({'destination_verified'} if card_bind_v2 else set()))
            import om_admin
            if req.get('owner') is not None and req['owner'] != int(om_admin.owner_telegram_id()):
                raise Refused('Wrong owner.')
            row = self.requests.bind_card(req['id'], **{
                k: req[k] for k in ('nonce', 'status', 'message_id', 'owner', 'parts', 'message_date', 'send_failure',
                                   'destination_verified')
                if k in req})
            if req['status'] == 'refused':
                from om_orca_maintenance import reconcile_pod_drain_hold
                reconcile_pod_drain_hold(self.admin)
            return {'ok': True, 'request': row}
        if op == 'owner.card.edited':
            c.checked_keys(req, {'v', 'op', 'id', 'state'}, {'status', 'view', 'redraw_binding'})
            status = req.get('status', 'edited')
            if status not in ('edited', 'correction_sending', 'corrected', 'failed', 'unknown'):
                raise Refused('Unknown card edit receipt.')
            def edited(row):
                if is_ship_confirm(row) and status in ('correction_sending', 'corrected'):
                    raise Refused('Ship confirmation cards do not send fallback correction replies.')
                current_view = card_view(row, now=self.requests.clock(), store=self.admin.store)
                same_view = row['state'] == req['state'] and st.canonical(req.get('view')) == st.canonical(current_view)
                bound_redraw = 'redraw_binding' in req
                if bound_redraw and (not same_view
                        or req['redraw_binding'] != self.requests.retirement_row_digest(row)):
                    raise Refused('The card changed before the redraw receipt was recorded.')
                if status == 'correction_sending' and (
                        not same_view or row['card'].get('edit_status') in CARD_REDRAW_UNCERTAIN):
                    raise Refused('The card view changed or a correction may already have been sent.')
                if (row['state'] == 'open' and current_view and current_view[0] == 'options' and status != 'edited'):
                    return  # Only confirmed edits clear a pending options refresh.
                if same_view:
                    row['card']['edited_state'] = row['state']
                    prior_status = row['card'].get('edit_status')
                    if status == 'correction_sending' and bound_redraw:
                        # Keep the original eligible for edit-only recovery even if either reply is lost.
                        row['card']['edit_status'] = 'unknown'
                    elif (status in ('edited', 'failed') and prior_status in CARD_REDRAW_UNCERTAIN
                          and not is_ship_confirm(row)):
                        # Settle the redraw without allowing another correction on a later view.
                        row['card']['edit_status'] = 'correction_sending'
                    else:
                        row['card']['edit_status'] = status
                    if current_view is not None:
                        row['card']['edited_view'] = current_view
                    else:
                        row['card'].pop('edited_view', None)
            return {'ok': True, 'request': self.requests.update(req['id'], edited)}
        if op == 'owner.card.reply_edited':
            c.checked_keys(req, {'v', 'op', 'nonce', 'message_id', 'owner', 'source'})
            # Revocation only: accepted while administration is stopped too.
            return {'ok': True, 'request': self.requests.change_edited(nonce=req['nonce'], message_id=req['message_id'],
                owner=req['owner'], source=self._telegram_source(req))}
        if op == 'owner.card.other_options':
            c.checked_keys(req, {'v', 'op', 'nonce', 'message_id', 'owner', 'source'})
            import om_admin
            source = req['source']
            if (peer is None or req['owner'] != int(om_admin.owner_telegram_id())
                    or not isinstance(source, dict) or 'date' in source):
                raise Refused('Other options requires a verified Telegram relay callback.')
            binding = {k: req[k] for k in ('nonce', 'message_id', 'owner')}
            row = self.requests.record_other_options_tap(**binding, source=source,
                                                         epoch=self.admin.state().get('epoch'))
            job = self.requests.other_options_delivery(row['id'], **binding, tap_update_id=source['update_id'])
            return {'ok': True, 'delivery_id': job['id']}
        if op == 'owner.card.discuss':
            c.checked_keys(req, {'v', 'op', 'nonce', 'message_id', 'owner', 'source', 'answer'},
                           {'bot_sha256', 'thread_id'})
            bot = req.get('bot_sha256')
            if peer is None or 'bot_sha256' in req and not reply_bot_valid(bot):
                raise Refused('A direct card question requires the kernel-pinned Telegram relay.')
            source = self._telegram_source(req)
            child = self.requests.record_discussion(nonce=req['nonce'], message_id=req['message_id'],
                owner=req['owner'], source=source, answer=req['answer'], bot_sha256=bot, thread_id=req.get('thread_id'))
            return {'ok': True, 'delivery_id': child['id']}
        if op in ('owner.card.reply_mode', 'owner.card.reply'):
            field = 'action' if op == 'owner.card.reply_mode' else 'answer'
            c.checked_keys(req, {'v', 'op', 'nonce', 'message_id', 'owner', 'source', field}, {'bot_sha256'})
            if field == 'action' and req[field] not in ('q', 'c', 'b'):
                raise Refused('Unknown owner-card reply mode.')
            bot = req.get('bot_sha256')
            if 'bot_sha256' in req and (peer is None or not reply_bot_valid(bot)):
                raise Refused('Bot provenance requires the kernel-pinned Telegram relay.')
            source = self._telegram_source(req)
            return {'ok': True, 'request': self.requests.card_followup(nonce=req['nonce'], message_id=req['message_id'],
                owner=req['owner'], source=source, bot_sha256=bot, **{field: req[field]})}
        if op == 'owner.answer':
            c.checked_keys(req, {'v', 'op', 'nonce', 'message_id', 'owner', 'chat', 'source'},
                           {'option', 'answer', 'media_paths', 'card_date'})
            source = self._telegram_source(req)
            media_paths = ()
            if 'media_paths' in req:
                if peer is None:
                    raise Refused('Photo answers require the kernel-pinned Telegram relay.')
                media_paths = owner_photo_paths(self.admin, source, req['media_paths'])
            row = self.requests.answer(**{
                k: req[k] for k in ('nonce', 'message_id', 'owner', 'chat', 'source', 'option', 'answer', 'card_date')
                if k in req},
                media_paths=media_paths)
            if row.get('answer') == 'Decline':
                from om_orca_maintenance import reconcile_pod_drain_hold
                reconcile_pod_drain_hold(self.admin)
            return {'ok': True, 'request': row}
        if op == 'owner.deliver':
            c.checked_keys(req, {'v', 'op', 'id'})
            row = self.deliver(req['id'])
            from om_orca_maintenance import reconcile_pod_drain_hold
            reconcile_pod_drain_hold(self.admin)
            return {'ok': True, 'request': row}
        raise Refused('Unknown owner-request operation.')

    def _coordinator_exception(self, req):
        import om_core as c

        c.checked_keys(req, {'v', 'op', 'id', 'project', 'task'})
        ident, project, task = (req[key] for key in ('id', 'project', 'task'))
        if (not isinstance(ident, str) or not IDENT.fullmatch(ident)
                or not isinstance(project, str) or project not in self.admin.registered
                or not isinstance(task, str) or not c.SLUG.fullmatch(task)):
            return False
        reference, question = coordinator_exception_prompt(project, task)
        try:
            row = self.requests.get(ident)
            card, source = row['card'], row['answer_source']
            return (row['id'] == ident and row['kind'] == 'question' and row.get('decision') is None
                    and row['state'] in ('answered', 'delivered') and row['thread']['project'] == project
                    and row['reference'] == reference and row['question'] == question
                    and row['options'] == COORDINATOR_EXCEPTION_OPTIONS and row['answer'] == 'Approve'
                    and card['status'] == 'sent' and source['kind'] == 'telegram'
                    and type(source['message_id']) is int and source['message_id'] == card['message_id'])
        except (OSError, KeyError, ValueError, TypeError):
            return False

    def _telegram_source(self, req):
        import om_admin
        if req['owner'] != int(om_admin.owner_telegram_id()):
            raise Refused('Wrong owner.')
        source = req['source']
        if (not isinstance(source, dict) or set(source) != {'kind', 'update_id', 'message_id', 'date'}
                or source['kind'] != 'telegram' or any(type(source[k]) is not int for k in ('update_id', 'message_id', 'date'))
                or not -60 <= self.requests.clock() - source['date'] <= 86400):
            raise Refused('The answer needs a fresh, relay-verified Telegram source.')
        return source

    def _pod_afk(self, req, sender, project, native, peer):
        from om_admin_callers import _coordinator_process, _verified_standing_caller
        from om_core import checked_keys
        from om_hermes_broker import canonical_origin_repository
        from om_roles_thin import settled_standing_role

        checked_keys(req, {'v', 'op', 'id', 'sender', 'repository', 'objective', 'kind'}, {'scope', 'failed_reviews'})
        action, scope = req['kind'], req.get('scope')
        failed_reviews = _valid_failed_reviews(req.get('failed_reviews')) if 'failed_reviews' in req else None
        if (action not in ('one-more-round', 'split', 'scope')
                or ('scope' in req) != (action == 'scope')
                or ('scope' in req and not isinstance(scope, str))
                or ('failed_reviews' in req) != (action in ('one-more-round', 'split'))
                or (action in ('one-more-round', 'split') and failed_reviews is None)):
            raise Refused('Use a typed AFK progress choice.')
        repository = canonical_origin_repository(project)
        if not repository or req['repository'] != repository:
            raise Refused('AFK delegation requires a matching registered repository.')
        seat = _role_seat_for_path(sender, project)
        run, proved_none = _current_run_status(native, sender['handle'], check_none=bool(seat))
        record = None
        if seat:
            with self.admin.store.lock():
                verified = _verified_role_record_locked(self.admin.store, *seat, sender, run) if run else None
                mismatch = (None if verified or (run is None and not proved_none)
                            else _standing_run_mismatch_refusal(self.admin.store, *seat, sender, run, settled_only=True))
            if mismatch is not None:
                raise mismatch
            if run is None:
                raise Unavailable('AFK delegation requires a verified current Run.')
            if not verified or not settled_standing_role(verified[0]):
                raise Refused('AFK delegation requires a verified live seat process.')
            record = verified[0]
            _verified_standing_caller(record, peer_pid=peer.pid, pane=req['sender']['pane'], checkpoint='afk_claim')
        else:
            if run is None:
                raise Unavailable('AFK delegation requires a verified current Run.')
            _coordinator_process(sender, peer)
        epoch = self.admin.state().get('epoch')

        def check():
            peer.check()
            current = self.admin.state()
            if (not self.admin.ready() or self.admin.store.foreign() or current.get('mode') != 'normal'
                    or type(epoch) is not int or epoch < 1 or current.get('epoch') != epoch):
                raise Unavailable('Administration changed during AFK delegation.')
            if record is not None:
                locked = _verified_role_record_locked(self.admin.store, *seat, sender, run)
                if not locked or locked[0] != record:
                    raise Refused('The AFK claiming seat changed.')

        window = self.requests.claim_pod_afk(req['id'], project=project, run=run, claimant=sender['handle'],
                                             objective=req['objective'], action=action, scope=scope,
                                             failed_reviews=failed_reviews, epoch=epoch, check=check)
        if window is None:
            raise Refused('AFK delegation needs an active window and an eligible bound recommendation.')
        return {'ok': True, 'window': window}

    def _select_pod_afk(self, req, sender, project, native, peer):
        from om_admin_callers import _verified_standing_caller
        from om_core import checked_keys
        from om_roles_thin import settled_standing_role

        checked_keys(req, {'v', 'op', 'id', 'sender', 'revision', 'window'})
        seat = _role_seat_for_path(sender, project)
        run, proved_none = _current_run_status(native, sender['handle']) if seat else (None, False)
        if not seat:
            raise Refused('An AFK selection requires a verified lead or Director seat.')
        with self.admin.store.lock():
            verified = _verified_role_record_locked(self.admin.store, *seat, sender, run) if run else None
            mismatch = (None if verified or (run is None and not proved_none)
                        else _standing_run_mismatch_refusal(self.admin.store, *seat, sender, run, settled_only=True))
        if mismatch is not None:
            raise mismatch
        if not run:
            raise Refused('An AFK selection requires a verified lead or Director seat.')
        if not verified or not settled_standing_role(verified[0]):
            raise Refused('An AFK selection requires a verified live standing lead or Director seat.')
        record = verified[0]
        _verified_standing_caller(record, peer_pid=peer.pid, pane=req['sender']['pane'], checkpoint='afk_select')
        epoch = self.admin.state().get('epoch')

        def check(row):
            peer.check()
            state = self.admin.state()
            if (not self.admin.ready() or self.admin.store.foreign() or state.get('mode') != 'normal'
                    or type(epoch) is not int or epoch < 1 or state.get('epoch') != epoch):
                raise Unavailable('Administration changed during AFK selection.')
            locked = _verified_role_record_locked(self.admin.store, *seat, sender, run)
            if not locked or locked[0] != record:
                raise Refused('The AFK selecting seat changed.')
            asker_seat = row['source'].get('role_seat')
            if (asker_seat == {'role': seat[0], 'project': seat[1]}
                    or seat[0] == 'lead' and row['thread']['project'] != seat[1]
                    or row['source'].get('answer_run') == run):
                raise Refused('Use a distinct verified seat for this Pod card.')

        selected = self.requests.select_pod_afk(req['id'], revision=req['revision'], window_id=req['window'],
                                                selector=sender['handle'], epoch=epoch, check=check,
                                                raise_refused=True)
        return {'ok': True, 'selection': selected}

    def _standalone(self, req, who, peer):
        import om_core as c
        if req['op'] == 'owner.ask':
            state = self.admin.state()
            if not self.admin.ready() or self.admin.store.foreign() or state.get('mode') != 'normal':
                raise Unavailable('Administration is not running; no question was admitted.')
        # No caller-chosen project or terminal: Orca supplies the current worktree and exact pane.
        native = self._native('os')
        attribution = req.get('sender')
        if (not isinstance(attribution, dict) or set(attribution) != {'handle', 'pane'}
                or not isinstance(attribution['handle'], str) or not HANDLE.fullmatch(attribution['handle'])
                or not isinstance(attribution['pane'], str)
                or not re.fullmatch(r'[A-Za-z0-9-]{1,96}:[A-Za-z0-9-]{1,96}', attribution['pane'])):
            raise Refused('Supply this caller\'s native Orca handle and pane attribution.')
        try:
            sender = verify_sender(attribution, native, check_pane=req['op'] not in ('owner.close', 'owner.ack'))
        except Refused as error:
            if req['op'] != 'owner.ask':
                raise
            raise Unavailable(str(error)) from error
        source = {'kind': 'orca', 'supplied': attribution, 'observed': sender}
        path = pathlib.Path(sender['worktreePath'])
        home = c.HOME
        roots = [home / 'dev', home / 'worktrees']
        matching = [root for root in roots if root in path.parents]
        if not matching:
            if req['op'] == 'owner.ask':
                from om_coordinator_launch import analysts_root
                if path == analysts_root():
                    raise Refused('Lab Analysts send questions and options to their dispatcher Run through Orca mail. '
                                  'The dispatcher opens the owner card.')
            raise Refused('The agent is outside the registered workspace roots.')
        project = path.relative_to(matching[0]).parts[0]
        if project not in self.admin.registered:
            raise Refused('The agent project is not registered.')
        peer.check()
        if req['op'] == 'owner.afk.delegate':
            return self._pod_afk(req, sender, project, native, peer)
        if req['op'] == 'owner.afk.select':
            return self._select_pod_afk(req, sender, project, native, peer)
        if req['op'] == 'owner.read':
            return self._read_request(req, sender, attribution, project, native, peer)
        if req['op'] == 'owner.reply':
            return self._thread_reply(req, sender, peer)
        if req['op'] == 'owner.ack':
            c.checked_keys(req, {'v', 'op', 'id', 'retry_id', 'sender'})
            row = self.requests.get(req['id'])
            if (row['source'].get('kind') != 'orca' or not same_sender(
                    row['delivery'].get('successor') or row['source'].get('observed', {}), sender)
                    or not row['delivery'].get('attempted_at')
                    or row['delivery']['retry_id'] != req['retry_id'] or row['state'] not in ('unknown', 'answered', 'delivered')):
                raise Refused('The acknowledgment does not name this sender\'s exact attempted answer delivery.')
            return {'ok': True, 'request': self.requests.settle(row['id'], 'delivered', receipt={
                'request_id': req['retry_id'], 'stage': 'asker_acknowledged', 'terminal': sender['handle'],
                'incarnation': sender['incarnationId']})}
        if req['op'] == 'owner.close':
            c.checked_keys(req, {'v', 'op', 'id', 'sender'}, {'takeover', 'reason'})
            if 'takeover' in req and req['takeover'] is not True:
                raise Refused('Invalid --takeover flag.')
            if 'takeover' in req and 'reason' in req:
                raise Refused('Use either --takeover or --reason, not both.')
            row = self.requests.get(req['id'])
            if req.get('takeover'):
                return {'ok': True, 'request': self._takeover_orphaned_answer(row, sender, attribution, project, native, peer)}
            if 'reason' in req:
                return {'ok': True, 'request': self._retire_orphaned_answer(
                    row, sender, attribution, project, native, peer, reason=req['reason'])}
            if row['source'].get('kind') == 'orca' and same_sender(row['source'].get('observed', {}), sender):
                return {'ok': True, 'request': self.requests.retire(row['id'], 'closed')}
            return {'ok': True, 'request': self._retire_role_question(row, sender, attribution, project, native, peer)}
        c.checked_keys(req, {'v', 'op', 'reference', 'question', 'sender'},
                       {'options', 'revision', 'expires_in_s', 'recommend', 'readback', 'option_labels', 'exact_first',
                        'html', 'append_options', 'parts', 'new_question', 'retry_only', 'pod_card', 'afk'})
        if 'html' in req and req['html'] is not True:
            raise Refused('Invalid HTML opt-in.')
        if 'new_question' in req and req['new_question'] is not True:
            raise Refused('Invalid --new-question flag.')
        if 'retry_only' in req and (req['retry_only'] is not True or any(
                key in req for key in ('append_options', 'new_question', 'readback'))):
            raise Refused('A historical retry requires the exact original question and options.')
        if 'append_options' in req:
            append_tap = req['append_options']
            if type(append_tap) is not int or append_tap <= 0:
                raise Refused('Append options requires a positive Telegram tap update ID.')
            if any(k in req for k in ('readback', 'expires_in_s', 'option_labels', 'exact_first', 'parts', 'new_question')):
                raise Refused('Append options accepts only --option, --recommend, --revision and matching --html.')
        if 'readback' in req and (req['readback'] is not True or req.get('options', []) or 'parts' in req
                                  or 'new_question' in req):
            raise Refused('Readback is for an existing request with no options or parts.')
        if ('option_labels' in req and not isinstance(req['option_labels'], list)
                or 'exact_first' in req and (req['exact_first'] is not True or 'option_labels' not in req)):
            raise Refused('Invalid decision choice metadata.')
        if 'recommend' in req and type(req['recommend']) is not int:
            raise Refused('Recommendation must be an integer option index (zero-based).')
        expiry = req.get('expires_in_s')
        if expiry is not None and (type(expiry) is not int or not 60 <= expiry <= 7 * 86400):
            raise Refused('Question expiry must be 60 seconds to seven days.')
        epoch = state.get('epoch')

        def still_running():
            peer.check()
            current = self.admin.state()
            if (not self.admin.ready() or self.admin.store.foreign()
                    or current.get('mode') != 'normal' or current.get('epoch') != epoch):
                raise Unavailable('Administration changed during admission; no question was recorded.')

        def resolve_answer_run():
            run = answer_run(native, sender['handle'])
            try:
                verify_sender(attribution, native, recorded=sender)
            except SenderChanged:
                raise
            except Refused as error:
                raise Unavailable(str(error)) from error
            return run

        answer_run_fn = resolve_answer_run
        pod_card = req.get('pod_card')
        if isinstance(pod_card, dict) and 'append_options' not in req:
            def resolve_pod_answer_run():
                from om_pod_reads import NAME as POD_NAME, RUN as POD_RUN

                objective = pod_card.get('objective')
                card_kind = 'pod-scope' if pod_card.get('kind') == 'scope' else 'review-cap'
                if not isinstance(objective, str) or not POD_NAME.fullmatch(objective):
                    raise Refused('Pod card objective name is missing or invalid; nothing was saved or sent.')
                observer = native if project == 'os' else self._native(project)
                try:
                    objective_status = observer.pod_objective(objective, timeout=15, local=True)
                except (OSError, ValueError, Refused, Unavailable, TimeoutError, AttributeError):
                    objective_status = None
                valid_open = (isinstance(objective_status, dict)
                              and objective_status.get('objective') == objective
                              and objective_status.get('state') == 'open')
                job_run = objective_status.get('run') if valid_open else None
                if not isinstance(job_run, str) or not POD_RUN.fullmatch(job_run):
                    raise Refused(
                        f"Could not read an open job Run from Pod for {objective}; no {card_kind} card was saved or sent. "
                        'Confirm the objective is open with a recorded Run and ask from its coordinator seat.'
                    )
                resolved_run = resolve_answer_run()
                if resolved_run != job_run:
                    held = resolved_run or 'no Run'
                    raise Refused(
                        f"Ask {card_kind} for {objective} from its coordinator seat holding {job_run} "
                        f'(this seat holds {held}); mail that coordinator to run omctl tasks ask. '
                        'Nothing was saved or sent.'
                    )
                return resolved_run

            answer_run_fn = resolve_pod_answer_run

        candidate = _role_seat_for_path(sender, project)
        role_seat_stamp = (lambda src: {'role': candidate[0], 'project': candidate[1]}
                           if candidate and _verified_role_record_locked(self.admin.store, *candidate, sender, src.get('answer_run')) else None)

        thread = {'project': project, 'task': path.name, 'route': 'standalone', 'terminal': sender['handle'],
                  'incarnation': sender['incarnationId'], 'host': sender['executionHostId']}
        revision = req.get('revision', '1')
        prior_out: list[dict] = []
        changed = False

        def created():
            nonlocal changed
            changed = True

        if 'append_options' in req:
            row = self.requests.append_options(
                thread=thread, source=source, reference=req['reference'], question=req['question'],
                options=req.get('options'), recommend=req.get('recommend'), tap_update_id=req['append_options'],
                revision=revision, use_html=req.get('html', False), epoch=epoch,
                _before_write=still_running, _on_create=created,
            )
        else:
            try:
                row = self.requests.create(thread=thread, source=source, reference=req['reference'],
                                           question=req['question'], options=req.get('options', []),
                                           revision=revision, recommend=req.get('recommend'),
                                           option_labels=req.get('option_labels'), exact_first=req.get('exact_first', False),
                                           use_html=req.get('html', False),
                                           parts=req['parts'] if 'parts' in req else _UNSET,
                                           new_question=req.get('new_question', False),
                                           expires_in_s=expiry, epoch=epoch, _before_write=still_running,
                                           _answer_run=answer_run_fn, _role_seat_stamp=role_seat_stamp,
                                           _prior_ingress=self._read_ingress, _prior_out=prior_out,
                                           _on_create=created, _retry_only=req.get('retry_only', False),
                                           _pod_card=req.get('pod_card'), _afk=req.get('afk'))
            except EarlierAnswersFound as found:
                return {'ok': False, 'error': 'earlier_answers_found', 'message': str(found),
                        'earlier_answers': found.answers}
            except PhoneStartExists as error:
                return {'ok': False, 'error': 'phone_start_exists', 'reference': FOLD_START_REFERENCE,
                        'revision': revision, 'message': str(error)}
        # Persisted before the best-effort immediate card wake; monitor/relay tick is the backstop.
        if changed and row['state'] == 'open' and len(row['options']) >= 2:
            try:
                self.admin.relay({'v': 1, 'op': 'owner.requests.refresh'})
            except (OSError, ValueError):
                pass
        return {'ok': True, 'request': row, 'accepted': True,
                **({'earlier_answers': prior_out} if prior_out else {}),
                **({'card_delivery': card_failure_detail(row['card'])}
                   if missing_card_receipt(row, self.requests.clock()) else {})}

    def _read_request(self, req, sender, attribution, project, native, peer):
        """Read-only least-access answer readback by exact request ID for the asker or its verified current role seat."""
        import om_core as c
        from om_roles_thin import RecordError, RoleRecords
        c.checked_keys(req, {'v', 'op', 'id', 'sender'})
        self.requests._path(ident := req['id'])
        state = self.admin.state()
        if not self.admin.ready() or self.admin.store.foreign() or state.get('mode') != 'normal':
            raise Unavailable('Administration is not running; cannot verify request readback.')
        epoch, candidate, role_run = state.get('epoch'), _role_seat_for_path(sender, project), None
        if candidate:
            hint = None
            with contextlib.suppress(RecordError, OSError, ValueError, st.StoreError):
                hint = RoleRecords(self.admin.store).get(*candidate, strict=True)
            if (hint and hint.get('state') == 'running' and not hint.get('pending') and not hint.get('exit_proof')
                    and (hint.get('terminal'), hint.get('incarnation')) == (sender['handle'], sender['incarnationId'])
                    and (run := answer_run(native, sender['handle'])) is not None):
                verify_sender(attribution, native, check_pane=True, recorded=sender)
                role_run = run
        refusal = Refused('This request is unavailable for readback from this seat.')
        self.requests._directory(create=False)
        with self.requests.store.lock():
            peer.check()
            current = self.admin.state()
            if self.admin.store.foreign() or current.get('mode') != 'normal' or current.get('epoch') != epoch:
                raise Unavailable('Administration changed during request readback.')
            try:
                row = self.requests._read(ident, strict=True)
            except FileNotFoundError:
                raise Refused('Unknown owner-request reference.') from None
            if not _eligible_answered_ordinary(row, epoch):
                raise refusal
            if same_sender(row['source'].get('observed') or {}, sender):
                seat = row['source'].get('role_seat')
                return {'ok': True, 'request': _readback_view(row, role_seat=seat if _valid_role_seat(seat) else None)}
            verified = candidate and role_run and _verified_role_record_locked(self.admin.store, *candidate, sender, role_run)
            if not verified or not _role_owns_answered_ordinary_locked(*verified, *candidate, row):
                raise refusal
            return {'ok': True, 'request': _readback_view(row, role_seat={'role': candidate[0], 'project': candidate[1]})}

    def _reply_control(self, epoch, owner, peer):
        import om_admin

        peer.check()
        current = self.admin.state()
        if (not self.admin.ready() or self.admin.store.foreign() or current.get('mode') != 'normal'
                or type(epoch) is not int or type(current.get('epoch')) is not int or current['epoch'] != epoch
                or om_admin.owner_telegram_id() != str(owner)):
            raise Unavailable('Administration or the Telegram owner changed before reply admission.')

    def _reply_start_control(self, claim, peer):
        import om_hermes_paths as hp
        from om_telegram_relay import STATE

        peer.check()
        try:
            current = st.read_json(self.admin.store.state_path, strict=True)
            settings = st.read_json(hp.SETTINGS, strict=True)
            pinned_bot = reply_identity_bot(STATE)
        except (OSError, ValueError, st.StoreError) as error:
            raise Unavailable('The current administration, Telegram owner or bot pin is unproved.') from error
        setup = current.get('setup') if isinstance(current, dict) else None
        owner = settings.get('telegram_user_id') if isinstance(settings, dict) else None
        if (not isinstance(setup, dict) or not setup or not self.admin.policy.get('owner')
                or current.get('mode') != 'normal' or type(current.get('epoch')) is not int
                or current['epoch'] != claim['epoch'] or self.admin.store.foreign()
                or not isinstance(owner, str) or not hp.TELEGRAM_USER.fullmatch(owner)
                or owner != str(claim['owner']) or pinned_bot != claim['bot_sha256']):
            raise Unavailable('Administration or the Telegram owner or bot changed before reply start.')

    def _reply_child(self, ident):
        child = self.requests._read(ident, strict=True)
        original, source = child.get('followup_of'), child.get('answer_source')
        if (not isinstance(original, str) or not IDENT.fullmatch(original) or not reply_source_valid(source)
                or child.get('followup_action') not in ('q', 'c') or child.get('kind') != 'question'
                or child.get('decision') is not None or child.get('card', {}).get('status') != 'not_required'
                or child['id'] != ident or child['reference'] != ident or child['logical'] != ident
                or ident != 'oq-' + key_of([original, 'followup', source['update_id']])
                or child['source'].get('kind') != 'orca'):
            raise Refused('Use the exact follow-up reference from its Orca delivery.')
        return child

    @staticmethod
    def _reply_binding(child):
        origin = child.get('reply_origin')
        question = child.get('answer')
        digest = reply_digest(question) if isinstance(question, str) else child.get('answer_sha256')
        expected = {'request_id': child['id'], 'parent_id': child['followup_of'], 'epoch': child['epoch'],
                    'source': child['answer_source'], 'sender_sha256': st.digest(child['source'].get('observed')),
                    'question_sha256': digest}
        if (not reply_origin_valid(origin) or origin.get('action', 'q') != child['followup_action']
                or any(st.canonical(origin[k]) != st.canonical(v) for k, v in expected.items())):
            raise Unavailable('The original Telegram owner and bot for this follow-up are unproved.')
        return origin

    def _active_reply_followup(self, parent, child, origin):
        card, source = parent['card'], child['answer_source']
        if child.get('direct_discussion') is True:
            mode = {'action': 'q', 'answer_source': source, 'answer': child['answer'], 'thread_id': child.get('thread_id')}
            if (not self.requests._discussion_parent(parent)
                    or card.get('status') != 'sent'
                    or (parent['state'] == 'open' and parent.get('expires_at') is not None
                        and self.requests.clock() >= parent['expires_at'])
                    or child['state'] not in ('answered', 'delivered', 'unknown') or child['delivery'].get('invalidated')
                    or self.requests.reply_origin(parent, mode, origin['bot_sha256']) != origin
                    or any(child.get(k) != parent.get(k) for k in ('thread', 'source', 'revision'))):
                raise Refused('This question no longer matches its original card.')
            return
        mode = card.get('followup') or {}
        tap, expires = mode.get('tap'), parent.get('expires_at')
        action = origin.get('action', 'q')
        change = action == 'c'
        if change and child.get('reply_revoked'):
            raise Refused('This change follow-up was resolved; no reply was sent.')
        if change and mode.get('answer_edited'):
            raise Refused('j3w1 edited this change request in Telegram; no reply was sent.')
        if (parent['id'] != origin['parent_id'] or parent['kind'] != 'question' or parent.get('decision') is not None
                or parent.get('followup_of') or parent.get('answer_in_tab') or parent['source'].get('kind') != 'orca'
                or card.get('status') != 'sent' or parent['state'] != ('closed' if change else 'open')
                or (change and (parent.get('owner_retirement') or parent.get('role_retirement')
                                or parent['delivery'].get('invalidated')))
                or (expires is not None and self.requests.clock() >= expires)
                or parent.get('answer') is not None or parent.get('answer_source') is not None
                or child['state'] not in ('answered', 'delivered', 'unknown') or child['delivery'].get('invalidated')
                or mode.get('action') != action or mode.get('answer') != child['answer']
                or not reply_source_valid(mode.get('answer_source')) or mode['answer_source'] != source
                or not reply_origin_valid(mode.get('reply_origin')) or mode['reply_origin'] != origin
                or mode.get('tap_bot_sha256') != origin['bot_sha256']
                or not reply_source_valid(tap) or tap['message_id'] != card['message_id']
                or tap['update_id'] >= source['update_id'] or tap['date'] > source['date']
                or st.canonical(self.requests.reply_origin(parent, mode, origin['bot_sha256'])) != st.canonical(origin)
                or any(st.canonical(child.get(k)) != st.canonical(parent.get(k)) for k in ('thread', 'source', 'revision'))):
            raise Refused('This follow-up no longer matches its original card.')

    @staticmethod
    def _legacy_reply(parent, child, content):
        # The held implementation escaped the stripped text for notice.send and kept its claim
        # on the original card. Its untyped relay cache cannot prove (or disprove) a send.
        card, source = parent['card'], child['answer_source']
        mode = card.get('followup') or {}
        if (not reply_source_valid(mode.get('answer_source')) or mode['answer_source'] != source
                or 'agent_replies' not in mode):
            return None
        replies = mode['agent_replies']
        if not isinstance(replies, dict):
            return 'unknown', None
        answer = content['text'] if isinstance(content, dict) else content
        key = key_of([child['followup_of'], source, html.escape(answer.strip(), quote=False)])
        old = replies.get(key)
        if not replies:
            return None
        if (parent['id'] == child['followup_of'] and parent['kind'] == 'question' and parent.get('decision') is None
                and not parent.get('answer_in_tab') and parent['source'] == child['source']
                and st.canonical(parent.get('epoch')) == st.canonical(child.get('epoch'))
                and mode.get('action') == 'q' and card.get('status') == 'sent'
                and type(card.get('owner')) is int and card['owner'] > 0
                and type(card.get('message_id')) is int and 0 < card['message_id'] < source['message_id']
                and isinstance(old, dict) and set(old) == {'state', 'message_id'} and old['state'] == 'sent'
                and type(old['message_id']) is int and old['message_id'] > source['message_id']):
            return 'legacy_unverified', old['message_id']
        return 'unknown', None

    @staticmethod
    def _reply_record(child, origin, *, verify_text=True):
        record, content = child.get('telegram_reply'), child.get('telegram_reply_text')
        claim = record.get('claim') if isinstance(record, dict) else None
        state = reply_record_state(record, claim)
        if (state not in ('queued', 'started', 'unknown', 'sent', 'rejected')
                or any(claim[k] != v for k, v in reply_origin_binding(origin).items())
                or ('telegram_reply_rejection_seen' in child
                    and (state != 'rejected' or child['telegram_reply_rejection_seen'] != claim['attempt']))):
            raise Refused(REPLY_CONFLICT)
        if verify_text:
            _, digest = reply_content(content)
            if claim['text_sha256'] != digest:
                raise Refused(REPLY_CONFLICT)
        return record, claim, state, content

    @staticmethod
    def _reply_status(ident, state, message_id=None):
        result = {'ok': state in ('queued', 'sent', 'legacy_unverified'), 'state': state, 'request_id': ident}
        if state == 'sent':
            result['message_id'] = message_id
        elif state == 'legacy_unverified':
            result['historical_message_id'] = message_id
        elif state == 'unknown':
            result.update(error='owner_request_unavailable', message=REPLY_UNKNOWN)
        elif state == 'rejected':
            result.update(error='owner_request',
                          message=REPLY_NOT_SENT + ' Reuse the exact reference, text and --html choice to retry.')
        return result

    def _thread_reply(self, req, sender, peer):
        import om_core as c

        c.checked_keys(req, {'v', 'op', 'id', 'text', 'sender'}, {'html', 'retry_only'})
        if 'html' in req and req['html'] is not True:
            raise Refused('Invalid HTML opt-in.')
        retry_only = req.get('retry_only', False)
        if 'retry_only' in req and retry_only is not True:
            raise Refused('Invalid historical retry.')
        ident, answer = req['id'], reply_text(req['text'])
        formatted = req.get('html') is True
        content, digest = answer, reply_digest(answer)
        if formatted:
            # The typed payload fences older pickup readers. The claim and ledger keep their legacy schema.
            content = {'html': True, 'text': answer, 'input_sha256': digest}
        self.requests._directory(create=not retry_only)
        with self.requests.store.lock():
            peer.check()
            child = self._reply_child(ident)
            if not same_sender(child['source'].get('observed') or {}, sender):
                raise Refused('Only the original Orca asker can reply to this follow-up.')
            change = child['followup_action'] == 'c'
            if 'telegram_reply' in child:
                # Older reserved claims might already have sent. They can never be requeued.
                record = child['telegram_reply']
                if (not change and not formatted and 'reply_origin' not in child and isinstance(record, dict)
                        and reply_claim_valid(record.get('claim'))
                        and record['claim']['text_sha256'] == digest):
                    return self._reply_status(ident, 'unknown')
                origin = self._reply_binding(child)
                record, claim, state, saved_content = self._reply_record(child, origin, verify_text=False)
                if saved_content != content:
                    raise Refused(REPLY_CONFLICT)
                if state == 'sent':
                    return self._reply_status(ident, state, record['telegram']['message_id'])
                if state in ('started', 'unknown'):
                    return self._reply_status(ident, 'unknown')
                if retry_only:
                    return self._reply_status(ident, state)
                if state == 'rejected' and 'telegram_reply_rejection_seen' not in child:
                    child['telegram_reply_rejection_seen'] = claim['attempt']
                    peer.check()
                    self.requests._save(child)
                    return self._reply_status(ident, state)
                if state == 'rejected':
                    wire, visible = render_owner_html(answer, allow_blockquote=False) if formatted else (None, answer)
                    try:
                        check_post_format(answer, visible, wire=wire)
                    except Refused:
                        return self._reply_status(ident, state)
            if retry_only:
                raise Refused(REPLY_CONFLICT)
            parent = self.requests._read(child['followup_of'], strict=True)
            origin = self._reply_binding(child) if change else None
            legacy = self._legacy_reply(parent, child, content)
            if legacy is not None:
                if formatted:
                    raise Refused(REPLY_CONFLICT)
                return self._reply_status(ident, *legacy)
            if origin is None:
                origin = self._reply_binding(child)
            self._reply_enqueue_control(origin, peer)
            self._active_reply_followup(parent, child, origin)
            if 'telegram_reply' not in child or state == 'rejected':
                if 'telegram_reply' not in child:
                    wire, visible = render_owner_html(answer, allow_blockquote=False) if formatted else (None, answer)
                    check_post_format(answer, visible, wire=wire)
                    check_owner_wording(visible)
                if formatted:
                    _, digest = reply_content(content)
                claim = dict(reply_origin_binding(origin), text_sha256=digest, attempt=uuid.uuid4().hex)
                child['telegram_reply'] = {'kind': 'owner-reply', 'claim': claim, 'state': 'queued'}
                child['telegram_reply_text'] = content
                child.pop('telegram_reply_rejection_seen', None)
                self.requests._queue_reply_id(ident, origin['epoch'])
                self._reply_enqueue_control(origin, peer)
                self.requests._save(child)
            return self._reply_status(ident, 'queued')

    def _reply_asker(self, child):
        """The recorded native asker, proven still live in the same incarnation."""
        recorded = child['source'].get('observed') or {}
        if child['source'].get('kind') != 'orca' or not isinstance(recorded.get('handle'), str):
            raise Refused('The original Orca asker for this change reply is unproved; nothing was sent.')
        try:
            return verify_sender({'handle': recorded['handle'], 'pane': ''}, self._native('os'),
                                 check_pane=False, recorded=recorded)
        except SenderChanged as error:
            raise Refused('The original Orca asker changed; nothing was sent.') from error
        except Refused as error:
            raise Unavailable(str(error)) from error
        except (OSError, ValueError) as error:
            raise Unavailable('Orca did not prove the original asker; nothing was sent.') from error

    def _reply_enqueue_control(self, origin, peer):
        if origin.get('action') == 'c':
            self._reply_start_control(origin, peer)
        else:
            self._reply_control(origin['epoch'], origin['owner'], peer)

    def _reply_pending(self, req, peer):
        import om_core as c

        c.checked_keys(req, {'v', 'op', 'owner', 'bot_sha256', 'after'}, {'quick'})
        after, owner, bot = req['after'], req['owner'], req['bot_sha256']
        quick = req.get('quick', False)
        if (after is not None and (not isinstance(after, str) or not IDENT.fullmatch(after))
                or type(owner) is not int or owner <= 0 or not reply_bot_valid(bot) or type(quick) is not bool):
            raise Refused('Invalid owner reply pickup.')
        self.requests._directory()
        if quick:
            return self._quick_reply_pending(owner, bot, after, peer)
        # The index is the one exempt directory name. Count every other name, including unmatched entries.
        with os.scandir(self.requests.root) as entries:
            names = (entry.name for entry in entries if entry.name != REPLY_PENDING_INDEX)
            names = list(itertools.islice(names, REPLY_PICKUP_SCAN_LIMIT + 1))
        if len(names) > REPLY_PICKUP_SCAN_LIMIT:
            raise Unavailable('The owner reply pickup directory exceeds its scan limit.')
        candidates = sorted(name[:-5] for name in names if name.endswith('.json') and IDENT.fullmatch(name[:-5])
                            and (after is None or name[:-5] > after))
        queued, scanned = [], 0
        with self.requests.store.lock():
            epoch = self.admin.state().get('epoch')
            self._reply_control(epoch, owner, peer)
            for scanned, ident in enumerate(candidates[:REPLY_PICKUP_READ_LIMIT], 1):
                try:
                    candidate, _ = self._pending_reply_candidate(ident, owner, epoch, bot)
                except (OSError, ValueError, KeyError, TypeError, AttributeError, st.StoreError):
                    continue  # An unreadable candidate cannot authorize a send or block another candidate.
                if candidate is None:
                    continue
                queued.append(candidate)
                if len(queued) == REPLY_PICKUP_LIMIT:
                    break
            peer.check()
        return {'ok': True, 'queued': queued, 'next': candidates[scanned - 1] if 0 < scanned < len(candidates) else None}

    def _quick_reply_pending(self, owner, bot, after, peer):
        queued, stale, scanned = [], set(), 0
        with self.requests.store.lock():
            epoch = self.admin.state().get('epoch')
            self._reply_control(epoch, owner, peer)
            pending = self.requests._reply_pending_ids(epoch)
            start = pending.index(after) + 1 if after in pending else 0
            candidates = pending[start:] + pending[:start]
            for scanned, ident in enumerate(candidates[:REPLY_PICKUP_READ_LIMIT], 1):
                try:
                    candidate, retired = self._pending_reply_candidate(ident, owner, epoch, bot)
                except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError, st.StoreError):
                    stale.add(ident)
                    continue
                except OSError:
                    continue
                if retired:
                    stale.add(ident)
                if candidate is not None:
                    queued.append(candidate)
                    if len(queued) == REPLY_PICKUP_LIMIT:
                        break
            peer.check()
            if stale:
                self.requests._save_reply_pending_ids(epoch, [ident for ident in pending if ident not in stale])
        next_id = candidates[scanned - 1] if 0 < scanned < len(candidates) else None
        return {'ok': True, 'queued': queued, 'next': next_id}

    def _pending_reply_candidate(self, ident, owner, epoch, bot):
        child = self._reply_child(ident)
        origin = self._reply_binding(child)
        if origin['owner'] != owner or origin['epoch'] != epoch or origin['bot_sha256'] != bot:
            return None, origin['epoch'] < epoch
        _, claim, state, content = self._reply_record(child, origin)
        if state != 'queued':
            return None, True
        parent = self.requests._read(origin['parent_id'], strict=True)
        try:
            self._active_reply_followup(parent, child, origin)  # change-reply revocations refuse here
        except Refused:
            return None, True
        if self._legacy_reply(parent, child, content) is not None:
            return None, True
        entry = {'claim': claim, 'text': content}
        if origin.get('action') == 'c':
            entry['action'] = 'c'
        if 'thread_id' in child:
            entry['thread_id'] = child['thread_id']
        return entry, False

    def _reply_begin(self, req, peer):
        import om_core as c

        c.checked_keys(req, {'v', 'op', 'fence', 'bot_sha256'}, {'input_sha256', 'action', 'thread_id'})
        fence = req['fence']
        claim = fence.get('claim') if isinstance(fence, dict) else None
        if reply_record_state(fence, claim) != 'fenced' or req['bot_sha256'] != claim['bot_sha256']:
            raise Refused('The relay must prove the exact local reply fence and original bot.')
        asker = None
        if req.get('action') == 'c':
            # Blocking native proof first; the locked transaction below rechecks the same recorded asker.
            asker = self._reply_asker(self._reply_child(claim['request_id']))
        with self.requests.store.lock():
            self._reply_start_control(claim, peer)
            child = self._reply_child(claim['request_id'])
            origin = self._reply_binding(child)
            if origin.get('action') == 'c' and (asker is None or not same_sender(child['source'].get('observed') or {}, asker)):
                raise Refused('The original Orca asker for this change reply is unproved; nothing was sent.')
            record, saved, state, content = self._reply_record(child, origin)
            raw_binding = {'input_sha256': content['input_sha256']} if isinstance(content, dict) else {}
            if origin.get('action') == 'c':
                raw_binding['action'] = 'c'
            if 'thread_id' in child:
                raw_binding['thread_id'] = child['thread_id']
            if (state != 'queued' or saved != claim
                    or {k: req[k] for k in ('input_sha256', 'action', 'thread_id') if k in req} != raw_binding):
                raise Refused('The exact reply start was already consumed or changed.')
            parent = self.requests._read(claim['parent_id'], strict=True)
            self._active_reply_followup(parent, child, origin)
            if self._legacy_reply(parent, child, content) is not None:
                raise Refused('A historic reply attempt still holds this follow-up.')
            child['telegram_reply'] = dict(record, state='started')
            self._reply_start_control(claim, peer)
            self.requests._save(child)
        return {'ok': True, 'started': claim}

    def _reply_outcome(self, req, peer):
        import om_core as c

        c.checked_keys(req, {'v', 'op', 'receipt'})
        receipt = req['receipt']
        claim = receipt.get('claim') if isinstance(receipt, dict) else None
        outcome = reply_record_state(receipt, claim)
        if outcome not in ('sent', 'rejected', 'fenced'):
            raise Refused('Invalid strict Telegram reply receipt.')
        with self.requests.store.lock():
            peer.check()
            child = self._reply_child(claim['request_id'])
            origin = self._reply_binding(child)
            record, saved, state, _ = self._reply_record(child, origin)
            if (any(claim[k] != v for k, v in reply_origin_binding(origin).items())
                    or claim['text_sha256'] != saved['text_sha256']):
                raise Refused('The receipt does not match this exact follow-up and text.')
            # A relay fence proves preparation only. START is root's durable transition.
            if saved == claim and record != receipt and outcome != 'fenced':
                if state != 'started':
                    raise Refused('The exact start required for this receipt is unproved.')
                child['telegram_reply'] = receipt
                peer.check()
                self.requests._save(child)
        return {'ok': True}

    def _retire_role_question(self, row, sender, attribution, project, native, peer):
        from om_roles_thin import placement, slot_exited
        from om_telegram_results import target_ref

        refusal = Refused('Only the recorded native sender can resolve this question directly. A verified '
                          'successor may retire its own role question with exact exit proof.')
        old = row['source'].get('observed') or {}
        role = pathlib.Path(sender['worktreePath']).name
        if (row['kind'] != 'question' or row.get('decision') is not None or row['source'].get('kind') != 'orca'
                or role not in ('lead', 'director') or (role == 'director' and project != 'os')
                or old.get('worktreePath') != sender['worktreePath']
                or sender['worktreePath'] != placement(role, project)['worktree']
                or row['thread'] != {'project': project, 'task': role, 'route': 'standalone', 'host': 'local',
                                     'terminal': old.get('handle'), 'incarnation': old.get('incarnationId')}
                or old.get('executionHostId') != 'local' or not self.admin.ready()
                or self.admin.store.foreign() or self.admin.state().get('mode') != 'normal'):
            raise refusal
        # The caller's live pane and Run prove the seat now; its last role write may be hours old.
        caller_run = answer_run(native, sender['handle'])

        def seat():
            verified = _verified_role_record_locked(self.admin.store, role, project, sender, caller_run)
            if (verified is None or verified[0].get('last_code') or verified[0].get('owner_report')
                    or not slot_exited(verified[0], old.get('handle'), old.get('incarnationId'))):
                raise refusal
            return verified[0]

        with self.admin.store.lock():
            record = seat()
        _verify_standing_role_peer(record, attribution, peer)
        verified_at = self.requests.clock()
        target = target_ref(record)
        epoch = self.admin.state().get('epoch')

        def guard(current):
            peer.check()
            control = self.admin.state()
            if (current != row or self.admin.store.foreign() or control.get('mode') != 'normal'
                    or control.get('epoch') != epoch or seat() != record):
                raise refusal
            prior = current.get('role_retirement')
            if current['state'] == 'superseded' and prior and prior['incarnation'] == sender['incarnationId']:
                return prior
            if (current['state'] != 'open' or current.get('answer') is not None or current.get('answer_source')
                    or current['delivery'].get('attempted_at') or current['delivery'].get('receipt')):
                raise refusal
            return {**target, 'incarnation': sender['incarnationId'], 'verified_at': verified_at,
                    'at': self.requests.clock(), 'epoch': epoch}

        return self.requests.retire(row['id'], 'superseded', role_guard=guard)

    def _eligible_orphan_end(self, row, epoch, *, allow_proved_unsent=False):
        if not _eligible_orphan_ordinary(row, epoch):
            return False
        delivery = row.get('delivery') or {}
        if delivery.get('receipt') is not None or delivery.get('invalidated'):
            return False
        if row['state'] == 'answered' and (not delivery.get('attempted_at') or is_orphaned_answer(row)):
            return True
        return (allow_proved_unsent and row['state'] == 'unknown'
                and delivery.get('final') is True and bool(delivery.get('attempted_at')))

    def _takeover_orphaned_answer(self, row, sender, attribution, project, native, peer):
        import om_core as c

        state = self.admin.state()
        if not self.admin.ready() or self.admin.store.foreign() or state.get('mode') != 'normal':
            raise Unavailable('Administration is not running; orphaned answer takeover refused.')
        epoch = state.get('epoch')
        verify_sender(attribution, native, check_pane=True, recorded=sender)
        caller_run = answer_run(native, sender['handle'])
        if caller_run is None:
            raise Refused('Orphaned answer takeover requires a verified live Run on this successor seat.')
        if same_sender(row['source'].get('observed') or {}, sender):
            raise Refused('The original sender does not take over its own answer; acknowledge it normally.')
        with c.lock(str(self.requests.root / (row['id'] + '.delivery.lock'))):
            row = self.requests.get(row['id'])
            prior = row.get('orphan_takeover')
            if (row.get('state') == 'delivered' and isinstance(prior, dict)
                    and prior.get('terminal') == sender['handle']
                    and prior.get('incarnation') == sender['incarnationId']
                    and prior.get('run') == caller_run):
                if prior.get('kind') == 'role' and prior.get('role') and prior.get('project'):
                    with self.admin.store.lock():
                        verified = _verified_role_record_locked(
                            self.admin.store, prior['role'], prior['project'], sender, caller_run)
                    if verified is None:
                        raise Refused('Only a verified successor seat for the same role or open objective can take over this orphaned answer.')
                    _verify_standing_role_peer(verified[0], attribution, peer)
                    return _orphan_takeover_view(row, role_seat={'role': prior['role'], 'project': prior['project']})
                if prior.get('kind') == 'objective' and prior.get('objective') and prior.get('project'):
                    observer = native if prior['project'] == 'os' else self._native(prior['project'])
                    expected_wt = str(c.WORKTREES / prior['project'] / prior['objective'])
                    if not _verify_objective_successor(observer, prior['objective'], expected_wt, caller_run,
                                                       row['source'].get('answer_run')):
                        raise Refused('Only a verified successor seat for the same role or open objective can take over this orphaned answer.')
                    return _orphan_takeover_view(row)
                raise Refused('Only a verified successor seat for the same role or open objective can take over this orphaned answer.')
            proved_unsent = row.get('state') == 'unknown' and _frozen_send_proved_unsent(row, native)
            if not self._eligible_orphan_end(row, epoch, allow_proved_unsent=proved_unsent):
                raise Refused('Only an unsettled ordinary answered question can be taken over as orphaned.')
            old = row['source'].get('observed') or {}
            proof = prove_sender_terminal_gone(native, old, now=self.requests.clock())
            if proof is None:
                raise Refused('Orca did not prove the recorded sender terminal is absent from its local census.')

            candidate = _role_seat_for_path(sender, project)
            seat_meta = None
            role_record = None
            if candidate:
                with self.admin.store.lock():
                    verified = _verified_role_record_locked(self.admin.store, *candidate, sender, caller_run)
                    if verified is not None:
                        role_name, role_project = candidate
                        if _role_owns_answered_ordinary_locked(*verified, role_name, role_project, row):
                            role_record = verified[0]
                            seat_meta = {'kind': 'role', 'role': role_name, 'project': role_project}
                if role_record is not None:
                    _verify_standing_role_peer(role_record, attribution, peer)
            if seat_meta is None and not candidate:
                task = pathlib.Path(sender['worktreePath']).name
                expected_wt = str(c.WORKTREES / project / task)
                if (sender['worktreePath'] == expected_wt and old.get('worktreePath') == expected_wt
                        and old.get('executionHostId') == 'local'
                        and row.get('thread') == {
                            'project': project, 'task': task, 'route': 'standalone', 'host': 'local',
                            'terminal': old.get('handle'), 'incarnation': old.get('incarnationId'),
                        }):
                    observer = native if project == 'os' else self._native(project)
                    if _verify_objective_successor(observer, task, expected_wt, caller_run,
                                                   row['source'].get('answer_run')):
                        seat_meta = {'kind': 'objective', 'objective': task, 'project': project}
            if seat_meta is None:
                raise Refused('Only a verified successor seat for the same role or open objective can take over this orphaned answer.')

            def apply(current):
                peer.check()
                control = self.admin.state()
                if self.admin.store.foreign() or control.get('mode') != 'normal' or control.get('epoch') != epoch:
                    raise Unavailable('Administration changed during orphaned answer takeover.')
                existing = current.get('orphan_takeover')
                if (current.get('state') == 'delivered' and isinstance(existing, dict)
                        and existing.get('terminal') == sender['handle']
                        and existing.get('incarnation') == sender['incarnationId']
                        and existing.get('run') == caller_run):
                    return
                if not self._eligible_orphan_end(current, epoch, allow_proved_unsent=proved_unsent):
                    raise Refused('The request changed before orphaned answer takeover could be recorded.')
                if seat_meta['kind'] == 'role':
                    latest = _verified_role_record_locked(self.admin.store, seat_meta['role'], seat_meta['project'],
                                                          sender, caller_run)
                    if latest is None or latest[0] != role_record:
                        raise Refused('The successor role seat changed during verification.')
                now = self.requests.clock()
                current['state'] = 'delivered'
                current['delivery']['final'] = True
                current['delivery']['orphaned'] = dict(proof)
                current['delivery']['receipt'] = {
                    'request_id': current['delivery']['retry_id'],
                    'stage': 'successor_takeover',
                    'terminal': sender['handle'],
                    'incarnation': sender['incarnationId'],
                    'run': caller_run,
                }
                current['delivery']['detail'] = 'Orphaned answer taken over by verified successor seat.'
                current['orphan_takeover'] = {
                    'schema': 'ce-owner-orphan-takeover/v1',
                    **seat_meta,
                    'terminal': sender['handle'],
                    'incarnation': sender['incarnationId'],
                    'run': caller_run,
                    'worktree': sender['worktreePath'],
                    'exit_proof': dict(proof),
                    'at': now,
                    'epoch': epoch,
                }
                current['card'].pop('edited_state', None)
                current['card'].pop('edited_view', None)

            updated = self.requests.update(row['id'], apply)
            seat = {'role': seat_meta['role'], 'project': seat_meta['project']} if seat_meta['kind'] == 'role' else None
            return _orphan_takeover_view(updated, role_seat=seat)

    def _retire_orphaned_answer(self, row, sender, attribution, project, native, peer, *, reason):
        import om_core as c

        if not isinstance(reason, str) or not reason.strip() or credential_literals(reason):
            raise Refused('Retiring an orphaned answer requires a short nonsecret --reason.')
        clean_reason = text(reason, 400)
        state = self.admin.state()
        if not self.admin.ready() or self.admin.store.foreign() or state.get('mode') != 'normal':
            raise Unavailable('Administration is not running; orphaned answer retirement refused.')
        epoch = state.get('epoch')
        verify_sender(attribution, native, check_pane=True, recorded=sender)
        is_director = _role_seat_for_path(sender, project) == ('director', 'os')
        caller_run, proved_none = _current_run_status(native, sender['handle'], check_none=is_director)
        if not is_director:
            raise Refused('Only the current verified Director can retire an orphaned answer with a reason.')
        with self.admin.store.lock():
            verified = (_verified_role_record_locked(self.admin.store, 'director', 'os', sender, caller_run)
                        if caller_run else None)
            mismatch = (None if verified or (caller_run is None and not proved_none)
                        else _standing_run_mismatch_refusal(self.admin.store, 'director', 'os', sender, caller_run))
        if mismatch is not None:
            raise mismatch
        if verified is None:
            raise Refused('Only the current verified Director can retire an orphaned answer with a reason.')
        director_record = verified[0]
        _verify_standing_role_peer(director_record, attribution, peer)
        with c.lock(str(self.requests.root / (row['id'] + '.delivery.lock'))):
            row = self.requests.get(row['id'])
            prior = row.get('orphan_retirement')
            if (row.get('state') == 'superseded' and isinstance(prior, dict)
                    and prior.get('terminal') == sender['handle']
                    and prior.get('incarnation') == sender['incarnationId']
                    and prior.get('run') == caller_run
                    and prior.get('reason') == clean_reason):
                return _orphan_retirement_view(row)
            proved_unsent = row.get('state') == 'unknown' and _frozen_send_proved_unsent(row, native)

            def eligible(item, rows):
                return (self._eligible_orphan_end(item, epoch, allow_proved_unsent=proved_unsent)
                        or recorded_afk_review(item, epoch=epoch, now=self.requests.clock(), rows=rows))

            if not eligible(row, self.requests.rows):
                raise Refused('Only an unsettled ordinary answered question or recorded AFK review can be retired as orphaned.')
            if row['state'] == 'open' and not pod_afk_recorded(self._native(row['thread']['project']), row['afk_claim'], 15):
                raise Refused('Pod did not confirm this delegated review answer.')
            old = row['source'].get('observed') or {}
            proof = prove_sender_terminal_gone(native, old, now=self.requests.clock())
            if proof is None:
                raise Refused('Orca did not prove the recorded sender terminal is absent from its local census.')

            def apply(current):
                peer.check()
                control = self.admin.state()
                if self.admin.store.foreign() or control.get('mode') != 'normal' or control.get('epoch') != epoch:
                    raise Unavailable('Administration changed during orphaned answer retirement.')
                existing = current.get('orphan_retirement')
                if (current.get('state') == 'superseded' and isinstance(existing, dict)
                        and existing.get('terminal') == sender['handle']
                        and existing.get('incarnation') == sender['incarnationId']
                        and existing.get('run') == caller_run
                        and existing.get('reason') == clean_reason):
                    return
                if (not eligible(current, self.requests._rows) or current['source'] != row['source']
                        or current.get('afk_claimed_at') != row.get('afk_claimed_at')
                        or current.get('afk_claim') != row.get('afk_claim') or current['state'] != row['state']):
                    raise Refused('The request changed before orphaned answer retirement could be recorded.')
                latest = _verified_role_record_locked(self.admin.store, 'director', 'os', sender, caller_run)
                if latest is None or latest[0] != director_record:
                    raise Refused('The Director seat changed during verification.')
                now = self.requests.clock()
                current['state'] = 'superseded'
                current['delivery']['final'] = True
                current['delivery']['orphaned'] = dict(proof)
                current['delivery']['detail'] = 'Orphaned answer retired by Director.'
                current['orphan_retirement'] = {
                    'schema': 'ce-owner-orphan-retirement/v1',
                    'role': 'director',
                    'project': 'os',
                    'terminal': sender['handle'],
                    'incarnation': sender['incarnationId'],
                    'run': caller_run,
                    'reason': clean_reason,
                    'exit_proof': dict(proof),
                    'at': now,
                    'epoch': epoch,
                }
                current['card'].pop('edited_state', None)
                current['card'].pop('edited_view', None)

            updated = self.requests.update(row['id'], apply)
            return _orphan_retirement_view(updated)

    def deliver(self, ident):
        import om_core as c
        row = self.requests.get(ident)
        if card_notice_run(row, self.requests.clock()):
            return self._card_failure_notice(row)
        if pending := pending_other_options(row):
            card = row['card']
            try:
                job = self.requests.other_options_delivery(ident, nonce=card['nonce'], message_id=card['message_id'],
                                                           owner=card['owner'], tap_update_id=pending['source']['update_id'])
            except Refused:
                pass  # The card or tap settled since pickup.
            else:
                self.deliver(job['id'])
        mode = row['card'].get('followup') or {}
        if mode.get('answer_source') and not mode.get('final'):
            self._deliver_followup(row, mode)
            row = self.requests.get(ident)
        if ((row['state'] not in ('answered', 'unknown') or row.get('answer') is None)
                and not delivery_due(row, self.requests.clock())):
            return row
        # One adapter at a time, without holding the shared store lock over native calls.
        with c.lock(str(self.requests.root / (ident + '.delivery.lock'))):
            self.requests.retire_epoch(self.admin.state().get('epoch'))
            row = self.requests.get(ident)
            if row['state'] not in ('answered', 'unknown'):
                return row
            if _coordinator_orphan(row):
                return self._resume_card(row)
            if row['delivery'].get('final'):
                if (row['state'] == 'unknown' and not is_orphaned_answer(row)
                        and row['delivery'].get('send_refused') == 'run_not_found'
                        and _eligible_orphan_ordinary(row, self.admin.state().get('epoch'))
                        and row['delivery'].get('receipt') is None and not row['delivery'].get('invalidated')
                        and self.admin.ready() and not self.admin.store.foreign()
                        and self.admin.state().get('mode') == 'normal'):
                    native = self._native(row['thread']['project'])
                    source = row['source'].get('observed')
                    if _frozen_send_proved_unsent(row, native):
                        proof = prove_sender_terminal_gone(native, source, now=self.requests.clock())
                        if proof is not None:
                            return self._settle_proved_run_not_found(
                                row['id'], proof, row['delivery'].get('detail') or 'asking Run not found; nothing sent')
                        failed_to = ((row['delivery'].get('mail') or {}).get('to') or '').removeprefix('run:')
                        recorded_run = row['source'].get('answer_run')
                        if isinstance(source, dict) and source.get('handle') and recorded_run:
                            try:
                                live = verify_sender({'handle': source['handle']}, native, check_pane=False, recorded=source)
                                cur_run, cur_row = answer_run_detail(native, source['handle'])
                                if cur_run is not None and cur_run != failed_to:
                                    if cur_run == recorded_run:
                                        self._verify_run_pane_and_generation(live, cur_row)
                                    else:
                                        self._verify_rebound_run(row, live, native, recorded_run, cur_run, cur_row)
                                    self._confirm_live_run_binding(live, native, cur_run, cur_row.get('consumer_generation'))
                                    new_retry = str(uuid.uuid4())
                                    def reopen_for_rebound(current):
                                        if current['state'] in SETTLED or current['delivery'].get('invalidated'):
                                            raise Refused('The request settled before rebound recovery.')
                                        if (current['delivery'].get('receipt') is not None
                                                or current['delivery'].get('send_refused') != 'run_not_found'):
                                            raise Refused('The frozen run_not_found state changed.')
                                        cdel = current['delivery']
                                        prior_mail = cdel.pop('mail', None)
                                        prior_rebound = cdel.pop('rebound_run', None)
                                        prior_from = cdel.pop('rebound_from_run', None)
                                        if prior_mail is not None:
                                            entry = dict(prior_mail)
                                            if prior_rebound is not None:
                                                entry['rebound_run'] = prior_rebound
                                            if prior_from is not None:
                                                entry['rebound_from_run'] = prior_from
                                            cdel.setdefault('prior_failed_mails', []).append(entry)
                                        cdel.pop('send_refused', None)
                                        cdel.pop('attempted_at', None)
                                        cdel.update(final=False, retry_id=new_retry, next_check_at=0)
                                        current['state'] = 'answered'
                                    reopened = self.requests.update(ident, reopen_for_rebound)
                                    return self._mail(reopened, verify_post_intent=True)
                            except SeatMismatch as error:
                                return self.requests.settle(ident, 'answered', final=True,
                                                            send_refused=error.code, detail=str(error))
                            except SenderChanged:
                                preserve = _valid_role_seat((row.get('source') or {}).get('role_seat'))
                                return self.requests.settle(
                                    ident, 'answered' if preserve else 'superseded',
                                    final=True, send_refused='sender_changed',
                                    detail='the recorded agent identity changed; nothing new sent',
                                )
                            except Refused:
                                pass
                    def backoff_refused(current):
                        if current['state'] in SETTLED:
                            return
                        if current['delivery'].get('invalidated') in ('closed', 'superseded', 'expired'):
                            current['state'] = current['delivery']['invalidated']
                            current['card'].pop('edited_state', None)
                            current['card'].pop('edited_view', None)
                            return
                        count = min(current['delivery'].get('checks', 0) + 1, 6)
                        current['delivery'].update(checks=count, next_check_at=self.requests.clock() + min(30 * 2**count, 900))
                    return self.requests.update(ident, backoff_refused)
                return row
            invalidated_settle = _invalidated_unknown_settle(row)
            if (row['thread'].get('route') != 'pod' and not verified_answer_evidence(row) and not invalidated_settle
                    and not delegated_answer(row)):
                return row
            if not self.admin.ready() or self.admin.store.foreign() or self.admin.state().get('mode') != 'normal':
                return row
            if row.get('epoch') is not None and row['epoch'] != self.admin.state().get('epoch'):
                return row
            if 'recipient_retry_at' not in row['delivery'] and (scheduled := recipient_retry_at(row['delivery'])) is not None:
                # Keep the deadline from older records before a fresh attempt can replace their failure detail.
                row = self.requests.update(ident, lambda current: current['delivery'].update(recipient_retry_at=scheduled))
            recipient_unreadable = False
            try:
                if (not invalidated_settle
                        and ((row['kind'] == 'decision' and row['decision'].get('type') == 'confirm')
                             or is_ship_confirm(row))):
                    result = self._confirm(row)
                elif row['thread']['route'] == 'pod':
                    result = self._pod_retired(row)
                else:
                    result = self._mail(row)
            except RecipientUnreadable as error:
                recipient_unreadable = True
                result = self.requests.settle(ident, row['state'], detail=str(error))
            except Exception as error:
                current = self.requests.get(ident)
                result = self.requests.settle(ident, 'unknown' if current['delivery'].get('attempted_at') else 'answered',
                                              detail=(current['delivery'].get('detail') if current['delivery'].get('attempted_at') else None)
                                              or 'delivery unproved: ' + type(error).__name__
                                              + ('' if current['delivery'].get('attempted_at') else '; nothing sent'))
            if result['state'] in ('answered', 'unknown') and not result['delivery'].get('final'):
                def backoff(row):
                    delivery = row['delivery']
                    count = min(delivery.get('checks', 0) + 1, 6)
                    scheduled = self.requests.clock() + min(30 * 2**count, 900)
                    delivery.update(checks=count, next_check_at=scheduled)
                    if recipient_unreadable and row['state'] == 'answered' and not delivery.get('attempted_at'):
                        delivery['recipient_retry_at'] = scheduled
                result = self.requests.update(ident, backoff)
            return result

    def _deliver_followup(self, row, mode):
        if (not self.admin.ready() or self.admin.store.foreign() or self.admin.state().get('mode') != 'normal'
                or row.get('epoch') is not None and row['epoch'] != self.admin.state().get('epoch')
                or self.requests.clock() < mode.get('next_check_at', 0)):
            return
        child = self.deliver(self.requests.followup_delivery(row)['id'])

        def seen(current):
            active = current['card'].get('followup') or {}
            if active.get('answer_source') != mode['answer_source']:
                return
            delivery = child['delivery']
            state = child['state'] if child['state'] in ('answered', 'delivered') else 'unknown'
            if state != active['state']:
                current['card'].pop('edited_state', None)
                current['card'].pop('edited_view', None)
            active.update(state=state, next_check_at=delivery.get('next_check_at', 0),
                          final=state == 'delivered' or bool(delivery.get('final')))
        self.requests.update(row['id'], seen)

    def _confirm(self, row):
        """A confirm card after j3w1's tap (OS status), under this row's delivery lock.

        Approve admits the card's operation through Admin.admit_card, which decides everything and is the only
        admission. The outcome (the operation, or why nothing ran) is written to the row once: that field is what
        makes the card single use, and the card is edited with it. Then the asking agent gets one Run mail notice,
        whether or not it is still there. A Decline admits nothing and only sends that notice."""
        import om_admin
        import om_decisions as decisions
        if (not is_ship_confirm(row)
                and row['answer'] == 'Approve' and 'confirm_refused' not in row
                and ('confirm_operation' not in row or decisions.is_word_confirm(row)
                     or decisions.is_recover_confirm(row))):
            try:
                outcome = {'confirm_operation': self.admin.admit_card(row['id'])}
            except om_admin.Refusal as refused:
                outcome = {'confirm_refused': ' '.join(str(refused).split())[:300] or 'refused'}

            def once(current):
                if ('confirm_refused' not in current
                        and ('confirm_operation' not in current or 'confirm_refused' in outcome)):
                    current.update(outcome)
                    current['card'].pop('edited_state', None)      # the relay edits the card with this outcome
            row = self.requests.update(row['id'], once)
        if decisions.is_recover_confirm(row):
            return self.requests.settle(
                row['id'], 'delivered', final=True,
                receipt={'stage': 'recover_direct',
                         **({'operation': row['confirm_operation']} if row.get('confirm_operation') else {})},
                detail='recovery confirmation card settled directly',
            )
        result = self._mail(row, payload=decisions.confirm_notice(row))
        if (result['state'] in ('answered', 'unknown') and not result['delivery'].get('final')
                and result['delivery'].get('checks', 0) >= 6):
            # The notice is a courtesy with an end: the card holds the outcome, plus any admitted operation.
            result = self.requests.settle(row['id'], result['state'], final=True,
                                          detail='the asking agent was not reached; the card holds the outcome and any admitted operation reference')
        return result

    def _card_failure_notice(self, row):
        from om_admin_fam_pod import send_to_run

        ident = row['id']
        notice = {'request_id': str(uuid.uuid4())}

        def active(current):
            control = self.admin.state()
            return (self.admin.ready() and not self.admin.store.foreign() and control.get('mode') == 'normal'
                    and current['epoch'] == control.get('epoch'))

        def claim(current):
            run = card_notice_run(current, self.requests.clock())
            if run and active(current):
                notice['to'] = 'run:' + run
                current['card']['failure_notice'] = dict(notice)

        row = self.requests.update(ident, claim)
        if 'to' not in notice:
            return row
        row = self.requests.get(ident)
        observed_at = self.requests.clock()
        if not missing_card_receipt(row, observed_at) or not active(row):
            return row
        # The card can settle before Orca accepts the notice, so report the observed state and time.
        observed_time = datetime.datetime.fromtimestamp(observed_at, CHINA).strftime('%H:%M')
        detail = card_failure_detail(row['card']).removeprefix('Not delivered. ')
        body = (f'Telegram card {ident} / {row["reference"]} revision {row["revision"]}. '
                f'Not delivered. No confirmed Telegram delivery at {observed_time} China time. {detail} '
                'If the card has been answered, closed or replaced since then, no action is needed. '
                'Otherwise, check whether j3w1 received it. If it did not arrive and is still needed, use a new revision.')
        try:
            outcome = send_to_run(self._native(row['thread']['project']), notice['to'], 'CE owner card: ' + ident, body,
                                  retry_request=notice['request_id'], require_message_receipt=True)
        except OSError:
            return row
        if outcome.get('state') == 'verified' and outcome.get('message'):
            def record(current):
                current['card']['failure_notice']['message'] = outcome['message']
            return self.requests.update(ident, record)
        return row

    def _legacy_receipt(self, row, native):
        """Read an already attempted terminal delivery from an older release; never type or replay it."""
        source, rid = row['source']['observed'], row['delivery']['retry_id']
        shown = native.orca('orchestration', 'request-show', '--request', rid)
        saved = shown.get('result') or {}
        response = saved.get('receipt') or {}
        send = response.get('send') or {}
        from om_admin_fam_pod import receipt
        if (shown.get('ok') and saved.get('requestId') == rid and saved.get('method') == 'terminal.send'
                and send.get('handle') == source['handle']
                and (send.get('prompt') or {}).get('processIncarnation') == source['incarnationId']
                and receipt({'ok': True, 'result': response}, rid, source['handle']).get('turn_started')):
            return self.requests.settle(row['id'], 'delivered', receipt={'request_id': rid, 'stage': 'turn_started'})
        return self.requests.settle(row['id'], 'unknown', final=True,
            detail='historical terminal receipt binding is unproved; no new send')

    def _settle_proved_run_not_found(self, ident, proof, detail_msg):
        def settle(current):
            if current['state'] in SETTLED:
                return
            current['delivery'].pop('successor', None)
            invalidated = current['delivery'].get('invalidated')
            live_epoch = self.admin.state().get('epoch')
            stale_epoch = (type(live_epoch) is int and type(current.get('epoch')) is int
                           and current['epoch'] < live_epoch)
            if invalidated in ('closed', 'superseded', 'expired') or stale_epoch:
                target = invalidated if invalidated in ('closed', 'superseded', 'expired') else 'superseded'
                current['state'] = target
                current['delivery'].update(
                    final=True, invalidated=target, send_refused='run_not_found',
                    detail=('administration changed; no new delivery' if stale_epoch
                            else f'question {target}; asking Run not found and nothing sent'),
                )
                current['card'].pop('edited_state', None)
                current['card'].pop('edited_view', None)
                return
            if proof is not None and _valid_orphan_proof(proof):
                current['state'] = 'answered'
                current['delivery']['final'] = True
                current['delivery']['orphaned'] = dict(proof)
                current['delivery']['send_refused'] = 'run_not_found'
                detail = 'Recorded sender terminal is gone (orphaned); delivery stopped.'
                if current['delivery'].get('detail') != detail:
                    current['card'].pop('edited_state', None)
                    current['card'].pop('edited_view', None)
                current['delivery']['detail'] = detail
                return
            current['state'] = 'unknown'
            current['delivery'].update(final=True, send_refused='run_not_found', detail=detail_msg)
        return self.requests.update(ident, settle)

    @staticmethod
    def _verify_run_pane_and_generation(live, run_row):
        if not isinstance(run_row, dict):
            raise Refused('The sender terminal current Run could not be verified; nothing sent.')
        gen = run_row.get('consumer_generation')
        if type(gen) is not int or gen < 0:
            raise Refused('The sender terminal current Run generation could not be verified; nothing sent.')
        if 'coordinator_pane_key' in run_row:
            pane_key = run_row.get('coordinator_pane_key')
            if pane_key is not None:
                tab_id, leaf_id = live.get('tabId'), live.get('leafId')
                if (not isinstance(pane_key, str) or not pane_key.strip()
                        or not isinstance(tab_id, str) or not tab_id
                        or not isinstance(leaf_id, str) or not leaf_id
                        or pane_key != f'{tab_id}:{leaf_id}'):
                    raise SeatMismatch('pane_mismatch',
                                       'The sender terminal current Run pane does not match the recorded seat; nothing sent.')

    def _verify_rebound_run(self, row, live, native, recorded_run, current_run, current_run_row):
        """Prove a sender terminal whose Run changed still holds the exact same seat (role, repo, objective)."""
        import om_core as c
        from om_admin_fam_git import repo_of
        import om_pod_reads as pod_reads
        from om_roles_thin import RoleRecords

        shown = native.orca('orchestration', 'run-show', '--id', recorded_run)
        if not isinstance(shown, dict):
            raise Refused('The recorded asking Run could not be verified; nothing sent.')
        if shown.get('ok') is False:
            if shown.get('code') != 'run_not_found':
                raise Refused('The recorded asking Run could not be verified; nothing sent.')
        elif shown.get('ok') is True:
            result = shown.get('result')
            old_run = result.get('run') if isinstance(result, dict) else None
            if (not isinstance(old_run, dict) or old_run.get('id') != recorded_run
                    or 'coordinator_handle' not in old_run):
                raise Refused('The recorded asking Run could not be verified; nothing sent.')
            old_holder = old_run['coordinator_handle']
            if old_holder == live['handle']:
                raise Refused('Orca reported contradictory Run bindings for the sender terminal; nothing sent.')
            if old_holder is not None and not isinstance(old_holder, str):
                raise Refused('The recorded asking Run could not be verified; nothing sent.')
            if isinstance(old_holder, str) and old_holder:
                raise SeatMismatch('run_moved_to_other_terminal',
                                   'The recorded asking Run is now held by a different terminal; nothing sent.')
            if old_holder is not None:
                raise Refused('The recorded asking Run could not be verified; nothing sent.')
        else:
            raise Refused('The recorded asking Run could not be verified; nothing sent.')

        self._verify_run_pane_and_generation(live, current_run_row)

        worktree = live.get('worktreePath')
        if not isinstance(worktree, str) or not worktree:
            raise SeatMismatch('worktree_outside_roots',
                               'The sender terminal worktree is missing; nothing sent.')
        path = pathlib.Path(worktree)
        dev_root, wt_root = c.HOME / 'dev', c.HOME / 'worktrees'
        if dev_root in path.parents:
            rel = path.relative_to(dev_root).parts
            if len(rel) != 1:
                raise SeatMismatch('worktree_outside_roots',
                                   'The sender terminal worktree is outside registered seat roots; nothing sent.')
            live_project, live_task = rel[0], path.name
        elif wt_root in path.parents:
            rel = path.relative_to(wt_root).parts
            if len(rel) != 2:
                raise SeatMismatch('worktree_outside_roots',
                                   'The sender terminal worktree is outside registered seat roots; nothing sent.')
            live_project, live_task = rel[0], rel[1]
        else:
            raise SeatMismatch('worktree_outside_roots',
                               'The sender terminal worktree is outside registered seat roots; nothing sent.')

        registered = getattr(self.admin, 'registered', None)
        if registered is not None and live_project not in registered:
            raise SeatMismatch('repository_unregistered',
                               'The sender terminal repository is not registered; nothing sent.')

        thread = row.get('thread') or {}
        if thread.get('project') != live_project:
            raise SeatMismatch('repository_mismatch',
                               'The sender terminal repository does not match the recorded seat; nothing sent.')
        if thread.get('task') != live_task:
            raise SeatMismatch('objective_mismatch',
                               'The sender terminal objective does not match the recorded seat; nothing sent.')
        if (thread.get('host') != 'local' or thread.get('terminal') != live['handle']
                or thread.get('incarnation') != live['incarnationId']):
            raise SeatMismatch('thread_seat_mismatch',
                               'The recorded thread does not match the live sender terminal; nothing sent.')

        live_role_seat = _role_seat_for_path(live, live_project)
        if 'role_seat' in row['source']:
            recorded_seat = row['source']['role_seat']
            if not _valid_role_seat(recorded_seat) or live_role_seat != (recorded_seat['role'], recorded_seat['project']):
                raise SeatMismatch('role_mismatch',
                                   'The sender terminal role seat does not match the recorded seat; nothing sent.')

        with self.admin.store.lock():
            inv = RoleRecords(self.admin.store).inspect_rows(include_unstarted=True)
        if not inv.get('ok'):
            raise Refused('Role seat records are unreadable; nothing sent.')
        role_rows = inv.get('rows') or []
        other_job = False   # The folder's own objective is open on another Run.
        if live_role_seat is not None:
            role, proj = live_role_seat
            if live_task != role or live_project != proj:
                raise SeatMismatch('role_mismatch',
                                   'The sender terminal role seat does not match the recorded thread; nothing sent.')
            own_record = None
            for other in role_rows:
                if (other.get('role'), other.get('project')) == (role, proj):
                    own_record = other
                    continue
                if other.get('state') == 'running' and (
                        other.get('terminal') == live['handle']
                        or other.get('worktree') == worktree
                        or other.get('run') == current_run):
                    raise SeatMismatch('role_conflict',
                                       'The current Run belongs to a different role seat; nothing sent.')
            if own_record is None or own_record.get('state') != 'running':
                raise SeatMismatch('role_not_running',
                                   'The recorded role seat is not running; nothing sent.')
            if (own_record.get('host') != 'local' or own_record.get('worktree') != worktree
                    or own_record.get('terminal') != live['handle']
                    or own_record.get('incarnation') != live['incarnationId']):
                raise SeatMismatch('role_moved',
                                   'The recorded role seat is now held by a different terminal; nothing sent.')
        else:
            for other in role_rows:
                if other.get('state') == 'running' and (
                        other.get('terminal') == live['handle']
                        or other.get('worktree') == worktree
                        or other.get('run') == current_run):
                    raise SeatMismatch('role_conflict',
                                       'The current Run belongs to a role seat, not the asking seat; nothing sent.')

            if hasattr(native, 'pod_objective'):
                try:
                    pod_info = native.pod_objective(live_task, timeout=15, local=True)
                except (OSError, ValueError):
                    raise Refused('Pod objective could not be verified; nothing sent.') from None
                if pod_info is not None and (not isinstance(pod_info, dict) or pod_info.get('problem') is not None):
                    raise Refused('Pod objective could not be verified; nothing sent.')
                if isinstance(pod_info, dict) and pod_info.get('objective') == live_task:
                    if 'worktree' in pod_info and pod_info.get('worktree') != worktree:
                        raise SeatMismatch('objective_mismatch',
                                           'The Pod objective worktree does not match the sender terminal; nothing sent.')
                    if (pod_info.get('state') == 'open'
                            and isinstance(pod_info.get('run'), str) and RUN_ID.fullmatch(pod_info['run'])
                            and pod_info['run'] != current_run):
                        other_job = True

        pod_rows = []
        if hasattr(native, 'pod_objectives'):
            try:
                pod_rows = native.pod_objectives(timeout=15)
            except Exception:
                raise Refused('Pod objectives could not be verified; nothing sent.') from None
            if not isinstance(pod_rows, list):
                raise Refused('Pod objectives could not be verified; nothing sent.')
            if any(getattr(pod_row, 'problem', None) is not None for pod_row in pod_rows):
                raise Refused('Pod objective inventory is partial or unreadable; nothing sent.')
            try:
                expected_repo = repo_of(live_project)
            except Exception:
                expected_repo = None
            wt_prefix = str(wt_root / live_project) + '/'
            dev_path = str(dev_root / live_project)
            card_id = row.get('id')
            wait_ids = {card_id}
            parent_id = row.get('followup_of')
            if isinstance(parent_id, str) and IDENT.fullmatch(parent_id):
                try:
                    parent_row = self.requests.get(parent_id, strict=True)
                except (FileNotFoundError, Refused):
                    parent_row = None
                if (isinstance(parent_row, dict) and parent_row.get('id') == parent_id
                        and parent_row.get('thread') == row.get('thread')
                        and parent_row.get('source') == row.get('source')
                        and parent_row.get('epoch') == row.get('epoch')):
                    wait_ids.add(parent_id)
            for pod_row in pod_rows:
                if getattr(pod_row, 'run', None) != current_run:
                    continue
                if expected_repo is not None and not pod_reads._in(pod_row, expected_repo):
                    raise SeatMismatch('repository_mismatch',
                                       'The sender terminal current Run belongs to a different repository objective; nothing sent.')
                row_wt = getattr(pod_row, 'worktree', None)
                if isinstance(row_wt, str) and row_wt.startswith('/'):
                    if row_wt != dev_path and not row_wt.startswith(wt_prefix):
                        raise SeatMismatch('repository_mismatch',
                                           'The sender terminal current Run belongs to a different repository worktree; nothing sent.')
                if live_role_seat is None:
                    if row_wt != worktree:   # One tab may work on several objectives in its own folder.
                        waits = getattr(pod_row, 'waits', None)
                        if waits is None:
                            raise Refused('Pod objective waits are partial or ambiguous; nothing sent.')
                        verified_wait = any(
                            isinstance(w, pod_reads.Wait) and w.type == 'owner' and w.value in wait_ids
                            for w in waits
                        )
                        if not verified_wait:
                            raise SeatMismatch('objective_mismatch',
                                               'The sender terminal current Run belongs to a different objective; nothing sent.')
        if other_job and not any(getattr(pod_row, 'run', None) == current_run
                                 and getattr(pod_row, 'worktree', None) == worktree for pod_row in pod_rows):
            raise SeatMismatch('objective_mismatch',
                               'The sender terminal current Run does not match the open Pod objective; nothing sent.')

    def _confirm_live_run_binding(self, live, native, target_run, expected_generation):
        """Re-verify right before send that target_run is still held by this exact live terminal and generation."""
        if type(expected_generation) is not int or expected_generation < 0:
            raise Refused('The sender terminal current Run generation could not be verified; nothing sent.')
        current = verify_sender({'handle': live['handle']}, native, check_pane=False, recorded=live)
        cur_run, cur_row = answer_run_detail(native, live['handle'])
        shown = native.orca('orchestration', 'run-show', '--id', target_run)
        shown_run = (shown.get('result') or {}).get('run') if isinstance(shown, dict) and shown.get('ok') is True and isinstance(shown.get('result'), dict) else None
        if isinstance(shown_run, dict) and shown_run.get('id') == target_run:
            holder = shown_run.get('coordinator_handle')
            if isinstance(holder, str) and holder and holder != live['handle']:
                raise SeatMismatch('recipient_changed',
                                   'The selected current Run moved to a different terminal before send; nothing sent.')
        if (cur_run != target_run or not isinstance(cur_row, dict)
                or not isinstance(shown_run, dict) or shown_run.get('id') != target_run
                or shown_run.get('coordinator_handle') != live['handle']):
            raise Refused('The sender terminal Run binding changed before send; nothing sent.')
        shown_gen = shown_run.get('consumer_generation')
        cur_gen = cur_row.get('consumer_generation')
        if (type(shown_gen) is not int or type(cur_gen) is not int
                or shown_gen != expected_generation or cur_gen != expected_generation):
            raise Refused('The sender terminal Run binding generation changed before send; nothing sent.')
        return current, cur_row, shown_run, shown.get('_meta')

    def _carry_terminal_pending_runs(self, live, old_run, new_run, *, project, task, role_seat, epoch, exclude):
        """Carry other pending cards of this verified terminal+seat over to its new Run (keeping source immutable)."""
        for other in self.requests.rows():
            oid = other.get('id')
            if not isinstance(oid, str) or oid == exclude:
                continue
            if other.get('state') not in ('open', 'answered'):
                continue
            src = other.get('source') or {}
            if (src.get('kind') != 'orca' or src.get('answer_run') != old_run
                    or not same_sender(src.get('observed') or {}, live)):
                continue
            thread = other.get('thread') or {}
            if (thread.get('project') != project or thread.get('task') != task
                    or src.get('role_seat') != role_seat or other.get('epoch') != epoch):
                continue
            delivery = other.get('delivery') or {}
            if delivery.get('final') or delivery.get('invalidated') or delivery.get('mail') or delivery.get('attempted_at'):
                continue

            def carry(current):
                csrc = current.get('source') or {}
                cthread = current.get('thread') or {}
                cdel = current.get('delivery') or {}
                if (current.get('state') not in ('open', 'answered')
                        or csrc.get('kind') != 'orca' or csrc.get('answer_run') != old_run
                        or not same_sender(csrc.get('observed') or {}, live)
                        or cthread.get('project') != project or cthread.get('task') != task
                        or csrc.get('role_seat') != role_seat or current.get('epoch') != epoch
                        or cdel.get('final') or cdel.get('invalidated') or cdel.get('mail') or cdel.get('attempted_at')):
                    return
                cdel['rebound_run'] = new_run
                cdel['rebound_from_run'] = old_run
                if current.get('state') == 'answered':
                    cdel['next_check_at'] = 0
            try:
                self.requests.update(oid, carry)
            except (FileNotFoundError, Refused):
                pass

    def _resume_card(self, row):
        """Called under the delivery lock. A recorded owner wait identifies a job even on a shared Run."""
        import subprocess
        from om_hermes_broker import Refusal as BrokerRefusal
        from om_peer import Refusal as PeerRefusal
        import om_coordinator_launch as launch
        import om_pod_reads as pod
        from om_admin_fam_git import repo_of

        state, now = self.admin.state(), self.requests.clock()
        if (not _coordinator_orphan(row) or not self.admin.ready() or self.admin.store.foreign()
                or state.get('mode') != 'normal' or row.get('epoch') != state.get('epoch')):
            return row
        old, run = row['source']['observed'], row['source']['answer_run']
        project = row['thread']['project']
        path = pathlib.Path(old['worktreePath'])
        native = self._native(project)
        retry = now + (60 if now - row['answered_at'] < 86400 else 3600)
        self.requests.update(row['id'], lambda r: r['delivery'].update(next_check_at=retry) if r == row else None)
        expected = (row.get('pod_card') or {}).get('objective')
        typed = ((row.get('afk') or {}).get('pod') or {}).get('objective')
        if typed and expected and typed != expected:
            return row
        expected = expected or typed

        proof_errors = (OSError, ValueError, KeyError, TypeError, AttributeError, launch.Refused,
                        BrokerRefusal, PeerRefusal, subprocess.TimeoutExpired, st.StoreError)

        def job():
            rows = native.pod_objectives(timeout=15)
            if not isinstance(rows, list) or any(r.problem or r.waits is None for r in rows):
                return None
            matches = [(r, w) for r in rows for w in r.waits if w.type == 'owner' and w.value == row['id']]
            if not matches and not expected:
                return None if any(r.run == run or r.worktree == str(path) for r in rows) else False
            if not matches and not any(r.objective == expected and pod._in(r, repo_of(project)) for r in rows):
                closed = native.pod_objective(expected, timeout=15, local=True)
                if (closed and closed.get('objective') == expected and closed.get('run') == run
                        and closed.get('state') in ('closed', 'dropped')):
                    return False
            if len(matches) != 1:
                return None
            match, wait = matches[0]
            if (wait.objective == match.objective and 0 < wait.at <= now and match.run == run
                    and pod._in(match, repo_of(project)) and (not expected or match.objective == expected)
                    and pathlib.Path(match.worktree).parent == path.parent):
                return match.objective
            return None

        try:
            objective = job()
            if objective is None or not (proof := prove_sender_terminal_gone(native, old, now=now)):
                return row
            if objective is False:
                return self.requests.settle(row['id'], 'superseded', final=True, detail='Job closed. Answer no longer needed.')
            if not 0 <= now - row['answered_at'] < 86400:
                return row
            caller = launch._orca_caller(native, proof['orca_runtime'])
            holder, handle, _ = launch._read_open_coordinator_run(
                run, native=lambda *args: caller(*(a for a in args if a != '--full')))
            if holder.get('id') != run or holder.get('legacy') != 0 or handle == old['handle']:
                return row
            live = verify_sender({'handle': handle}, native, check_pane=False)
            if live['worktreePath'] != str(path) or not live['tabId'] or not live['leafId']:
                return row
            self._verify_run_pane_and_generation(live, holder)
        except proof_errors:
            return row

        return self._mail(row, successor=(live, holder, objective, job, proof_errors, proof['orca_runtime']))

    def _mail(self, row, *, payload=None, verify_post_intent=False, successor=None):
        """Direct root -> Run delivery for owner answers and confirm card outcomes (replaces Path B in R3)."""
        from om_admin_fam_pod import OUTAGE, _sha, send_to_run
        native = self._native(row['thread']['project'])
        row = self.requests.get(row['id'])
        if row['state'] in SETTLED or (not _coordinator_orphan(row) if successor else row['delivery'].get('final')):
            return row
        source, rid = row['source'].get('observed'), row['delivery']['retry_id']
        if not isinstance(source, dict) or not source.get('handle'):
            return self.requests.settle(row['id'], row['state'],
                                        detail='The exact asking agent is unproved; nothing sent.')
        send = row['delivery'].get('mail')
        if row['delivery'].get('attempted_at') and not send:
            return self._legacy_receipt(row, native)
        followup = row.get('followup_action')

        def tapped_first():
            return followup == 'afk' and self.requests._read(row['followup_of'], strict=True)['state'] != 'open'

        def question_holds():
            return followup == 'afk' and afk_question_holds(self.requests._read(row['followup_of'], strict=True),
                                                            self.requests._rows(), now=self.requests.clock())

        tapped_detail = 'the card was settled before the Delegated answer was sent'
        if followup == 'afk':
            self.requests.mark_afk_answer(row)
            if not send and tapped_first():
                return self.requests.settle(row['id'], 'superseded', final=True, detail=tapped_detail)
            due = 'send' if send else self.requests.afk_answer_due(row)
            if due == 'hold':
                return row                               # a later pass sends or drops it
            if due == 'drop':
                def reopen(card):
                    card.pop('afk_answer', None)
                    card['card'].pop('edited_state', None)
                    card['card'].pop('edited_view', None)
                self.requests.update(row['followup_of'], reopen)
                return self.requests.settle(row['id'], 'superseded', final=True,
                                            detail='j3w1 asked about this card first; the Delegated answer was not sent')
            payload = ('Delegated (AFK) answer for ' + row['followup_of'] + ': ' + row['answer']
                       + "\nj3w1 is away. OS applied the card's own typed progress option. These are not j3w1's "
                       'words and they grant no publish, merge, deployment, waiver or protected-input authority.\n'
                       'Continue with this option. Leave the card open: a later tap by j3w1 replaces this answer. '
                       'If an answer from j3w1 to this card already reached you, follow that instead.\n'
                       'After reading this answer, acknowledge its exact delivery: omctl tasks acknowledge-request '
                       + row['id'] + ' ' + rid)
        elif followup:
            label = ('Other options requested by j3w1' if row.get('other_options_card')
                     else 'Question from j3w1' if followup == 'q' else 'Changes requested by j3w1')
            payload = (label + ' on owner card ' + row['followup_of'] + ':\n' + row['answer']
                       + '\nSource: verified Telegram update ' + str(row['answer_source']['update_id'])
                       + '. This is discussion only and grants no approval, operation or protected-input authority.\n'
                       'After reading this message, acknowledge its exact delivery: omctl tasks acknowledge-request '
                       + row['id'] + ' ' + rid)
        answer = row['answer']
        if media := row.get('answer_media_paths'):
            answer = '\n'.join(filter(None, [answer, *(f'Attached photo (read-only inbox): {path}' for path in media)]))
        replaced = ('\nThis replaces the Delegated (AFK) answer: ' + row['afk_answer']['option'] + '. Follow j3w1.'
                    if row.get('afk_answer') else '')
        payload = payload or ('CE owner answer for ' + row['id'] + ' / ' + row['reference'] + ' revision '
            + row['revision'] + ': ' + answer + replaced + '\nSource: verified Telegram update '
            + str(row['answer_source']['update_id']) + '. This answers only the recorded ordinary question; '
            'it grants no publish, merge, deployment or protected-input authority.\n'
            'After reading this answer, acknowledge its exact delivery: omctl tasks acknowledge-request '
            + row['id'] + ' ' + rid)
        if row['delivery'].get('invalidated'):
            return self.requests.settle(row['id'], 'unknown', final=True,
                                        detail='delivery invalidated; nothing sent')
        initial = not send
        if send:
            if send['text_sha256'] != _sha(payload) or send['retry_request'] != rid:
                return self.requests.settle(row['id'], 'unknown', final=True,
                                            detail='the recorded mail binding changed; no new send')
            shown = native.orca('orchestration', 'request-show', '--request', rid)
            saved = shown.get('result') if shown.get('ok') and isinstance(shown.get('result'), dict) else None
            if saved and saved.get('state') == 'completed' and not saved.get('missing_mail'):
                return self.requests.settle(row['id'], 'delivered', receipt={
                    'request_id': rid, 'stage': 'mailbox_delivered',
                    'message': saved.get('message'), 'to': send['to'],
                })
            if not shown.get('ok') or (saved and saved.get('state') == 'pending'):
                return self.requests.settle(row['id'], 'unknown',
                                            detail=row['delivery'].get('detail') or 'answer recorded; mail delivery is unproved')
            if (_saved_request_proved_run_not_found(saved, rid)
                    and not followup and row.get('kind') == 'question' and row.get('decision') is None
                    and not is_ship_confirm(row) and not row.get('answer_in_tab') and row.get('answer') is not None):
                proof = prove_sender_terminal_gone(native, source, now=self.requests.clock())
                return self._settle_proved_run_not_found(
                    row['id'], proof, 'asking Run not found; waiting for terminal census exit proof')
            return self.requests.settle(row['id'], 'unknown', final=True,
                                        detail='completed receipt has no mailbox message' if (saved and saved.get('missing_mail'))
                                        else 'mail receipt binding is unproved')
        ordinary = _eligible_orphan_ordinary(row, self.admin.state().get('epoch'))
        proof_errors = (SeatMismatch, SenderChanged, Refused)
        recipient = source
        if successor:
            recipient, holder, objective, job, proof_errors, runtime = successor
        sender = {'handle': recipient['handle']}
        rebound_from = None
        recovered_send = bool(successor) or verify_post_intent or bool(row['delivery'].get('prior_failed_mails'))
        try:
            try:
                live = verify_sender(sender, native, check_pane=False, recorded=recipient)
            except RecipientUnreadable as error:
                if not ordinary or not error.retryable:
                    raise
                live = verify_sender(sender, native, check_pane=False, recorded=recipient)
            run, run_row = answer_run_detail(native, recipient['handle'])
            recorded_run = row['source'].get('answer_run')
            if successor and (run != recorded_run or not run_row
                              or run_row.get('consumer_generation') != holder['consumer_generation']):
                return row
            if run is None:
                raise Refused('The asking Run could not be resolved from the recorded sender (sender terminal has no current Run); nothing sent.')
            if recorded_run is not None and recorded_run != run:
                self._verify_rebound_run(row, live, native, recorded_run, run, run_row)
                self._confirm_live_run_binding(live, native, run, run_row.get('consumer_generation'))
                rebound_from = recorded_run
            elif recovered_send:
                self._verify_run_pane_and_generation(live, run_row)
                self._confirm_live_run_binding(live, native, run, run_row.get('consumer_generation'))
        except (proof_errors if successor else ()):
            return row
        except SenderChanged:
            preserve = (initial and not followup and row.get('kind') == 'question' and row.get('decision') is None
                        and not row.get('answer_in_tab') and row.get('answer') is not None
                        and _valid_role_seat((row.get('source') or {}).get('role_seat')))
            return self.requests.settle(row['id'], 'answered' if preserve else ('superseded' if initial and not followup else 'unknown'),
                                        final=True, send_refused='sender_changed',
                                        detail='the recorded agent identity changed; nothing new sent')
        except SeatMismatch as error:
            return self.requests.settle(row['id'], row['state'], final=True,
                                        send_refused=error.code, detail=str(error))
        except Refused as error:
            if (initial and not followup and row.get('kind') == 'question' and row.get('decision') is None
                    and not is_ship_confirm(row) and not row.get('answer_in_tab') and row.get('answer') is not None):
                proof = prove_sender_terminal_gone(native, source, now=self.requests.clock())
                if proof is not None:
                    return self._resume_card(self.requests.mark_orphaned(row['id'], proof))
            if ordinary and isinstance(error, RecipientUnreadable):
                raise
            return self.requests.settle(row['id'], row['state'], detail=str(error))
        subject = 'CE confirmation outcome: ' if row['kind'] == 'decision' or is_ship_confirm(row) else 'CE owner answer: '
        send = {'to': 'run:' + run, 'subject': subject + row['id'],
                'text_sha256': _sha(payload), 'retry_request': rid}
        state = self.admin.state()
        if state.get('mode') != 'normal' or row.get('epoch') is not None and row['epoch'] != state.get('epoch'):
            return self.requests.get(row['id'])

        def intent(current):
            if successor:
                if current != row or not _coordinator_orphan(current):
                    raise Refused('The answer changed during handover.')
                current['delivery'].update(final=False, successor=live)
                current['delivery'].pop('detail', None)
            cur_state = self.admin.state()
            if (current['state'] not in ('answered', 'unknown') or current['delivery'].get('invalidated')
                    or tapped_first() or question_holds() or current['delivery'].get('final') or cur_state.get('mode') != 'normal'
                    or current.get('epoch') is not None and current['epoch'] != cur_state.get('epoch')):
                raise Refused('The request or administration changed before mail; nothing sent.')
            current.update(state='unknown')
            delivery = current['delivery']
            if rebound_from is not None:
                delivery['rebound_run'] = run
                delivery['rebound_from_run'] = rebound_from
            else:
                delivery.pop('rebound_run', None)
                delivery.pop('rebound_from_run', None)
            delivery.update(attempted_at=delivery.get('attempted_at') or self.requests.clock(), mail=send)
        try:
            self.requests.update(row['id'], intent)
        except Refused:
            return self.requests.get(row['id'])
        if not successor:
            state = self.admin.state()
        if not successor and (state.get('mode') != 'normal' or row.get('epoch') is not None and row['epoch'] != state.get('epoch')):
            def not_sent(current):
                current.update(state='superseded')
                current['delivery'].pop('attempted_at', None)
                current['delivery'].update(final=True, detail='administration changed before send; nothing sent')
            return self.requests.update(row['id'], not_sent)

        if rebound_from is not None or recovered_send:
            # Orca's `orchestration send --to run:<id>` has no atomic holder/generation compare-and-swap flag,
            # so re-verify the live terminal holder and consumer_generation immediately before send_to_run
            # (after durable intent and admin state checks) to narrow the race window as tightly as Orca allows.
            try:
                if successor:
                    state = self.admin.state()
                    if state.get('mode') != 'normal' or state.get('epoch') != row.get('epoch'):
                        raise Refused('Administration changed during handover.')
                    proof = prove_sender_terminal_gone(native, row['source']['observed'])
                    if not proof or proof['orca_runtime'] != runtime or job() != objective:
                        raise Refused('The coordinator handover changed before delivery.')
                binding = self._confirm_live_run_binding(live, native, run, run_row.get('consumer_generation'))
                if successor:
                    from om_coordinator_launch import _CLOSED_RUN_STATES
                    current, active, shown, observed = binding
                    if current != recipient or (observed or {}).get('runtimeId') != runtime:
                        raise Refused('The successor pane or runtime changed.')
                    if any(str(r.get(k)).strip().lower() in _CLOSED_RUN_STATES for r in (active, shown) for k in ('state', 'status')):
                        raise Refused('The successor Run closed before delivery.')
                    self._verify_run_pane_and_generation(current, active)
                    self._verify_run_pane_and_generation(current, shown)
                with self.admin.store.lock():
                    latest = self.requests._read(row['id'], strict=True)
                    state = self.admin.state()
                    tapped = tapped_first()
                    must_abort = (tapped or state.get('mode') != 'normal' or latest['state'] in SETTLED
                                  or row.get('epoch') is not None and row['epoch'] != state.get('epoch')
                                  or latest['delivery'].get('invalidated') or latest['delivery'].get('final'))
                if successor and not 0 <= self.admin.wall() - row['answered_at'] < 86400:
                    raise Refused('Answer outside the one-day handover window.')
            except proof_errors as error:
                def rollback_unsent(current):
                    if current['delivery'].get('receipt') is not None:
                        return
                    cdel = current['delivery']
                    cdel.pop('attempted_at', None)
                    cdel.pop('mail', None)
                    cdel.pop('successor', None)
                    cdel.pop('rebound_run', None)
                    cdel.pop('rebound_from_run', None)
                    if current['state'] in SETTLED:
                        return
                    invalidated = cdel.get('invalidated')
                    if invalidated in ('closed', 'superseded', 'expired'):
                        current['state'] = invalidated
                        cdel.update(final=True, detail=f'question {invalidated} before send; nothing sent')
                        return
                    try:
                        cur_state = self.admin.state()
                    except Exception:
                        current['state'] = 'answered'
                        if successor:
                            cdel['final'] = True
                        cdel['detail'] = 'Control state unreadable during pre-send rollback; nothing sent.'
                        return
                    if (cur_state.get('mode') != 'normal'
                            or (current.get('epoch') is not None and current['epoch'] != cur_state.get('epoch'))):
                        current.update(state='superseded')
                        cdel.update(final=True, detail='administration changed before send; nothing sent')
                        return
                    if successor:
                        current['state'] = 'answered'
                        cdel.update(final=True, detail='Coordinator handover unproved. Nothing sent.')
                    elif isinstance(error, SeatMismatch):
                        current['state'] = 'answered'
                        cdel.update(final=True, send_refused=error.code, detail=text(str(error), 400))
                    elif isinstance(error, SenderChanged):
                        preserve = (initial and not followup and current.get('kind') == 'question'
                                    and current.get('decision') is None and not current.get('answer_in_tab')
                                    and current.get('answer') is not None
                                    and _valid_role_seat((current.get('source') or {}).get('role_seat')))
                        current['state'] = 'answered' if preserve else ('superseded' if initial and not followup else 'unknown')
                        cdel.update(final=True, send_refused='sender_changed',
                                    detail='the recorded agent identity changed; nothing new sent')
                    else:
                        current['state'] = 'answered'
                        cdel['detail'] = text(str(error), 400)
                return self.requests.update(row['id'], rollback_unsent)
            if must_abort:
                def abort_before_send(current):
                    if current['delivery'].get('receipt') is not None:
                        return
                    cdel = current['delivery']
                    cdel.pop('attempted_at', None)
                    cdel.pop('mail', None)
                    cdel.pop('successor', None)
                    cdel.pop('rebound_run', None)
                    cdel.pop('rebound_from_run', None)
                    if current['state'] in SETTLED:
                        return
                    invalidated = cdel.get('invalidated')
                    if invalidated in ('closed', 'superseded', 'expired'):
                        current['state'] = invalidated
                        cdel.update(final=True, detail=f'question {invalidated} before send; nothing sent')
                        return
                    current.update(state='superseded')
                    cdel.update(final=True, detail=tapped_detail if tapped
                                else 'administration changed before send; nothing sent')
                return self.requests.update(row['id'], abort_before_send)

        outcome = send_to_run(native, send['to'], send['subject'], payload, retry_request=rid)
        if outcome.get('state') == 'verified':
            if rebound_from is not None:
                self._carry_terminal_pending_runs(
                    live, rebound_from, run,
                    project=row['thread']['project'], task=row['thread']['task'],
                    role_seat=row['source'].get('role_seat'), epoch=row.get('epoch'), exclude=row['id'],
                )
            return self.requests.settle(row['id'], 'delivered', receipt={
                'request_id': rid, 'stage': 'mailbox_delivered',
                'message': outcome.get('message'), 'to': send['to'],
            })
        if (outcome.get('state') == 'failed' and outcome.get('code') == 'run_not_found'
                and not followup and row.get('kind') == 'question' and row.get('decision') is None
                and not is_ship_confirm(row) and not row.get('answer_in_tab') and row.get('answer') is not None):
            proof = prove_sender_terminal_gone(native, source, now=self.requests.clock())
            detail_msg = text(outcome.get('message') or outcome.get('detail') or 'asking Run not found; nothing sent', 400)
            return self._settle_proved_run_not_found(row['id'], proof, detail_msg)
        ambiguous_outage = outcome.get('code') in OUTAGE or outcome.get('outage') is True
        detail_msg = text(outcome.get('message') or outcome.get('detail') or 'answer recorded; mail delivery is unproved', 400)
        def record_unproved(current):
            if current['state'] in SETTLED:
                return
            current['state'] = 'unknown'
            final_flag = (bool(current['delivery'].get('final'))
                          or bool(current['delivery'].get('invalidated'))
                          or (not ambiguous_outage and outcome.get('state') in ('failed', 'unknown')))
            current['delivery']['final'] = final_flag
            if current['delivery'].get('detail') != detail_msg:
                current['card'].pop('edited_state', None)
            current['delivery']['detail'] = detail_msg
        return self.requests.update(row['id'], record_unproved)

    def _pod_retired(self, row):
        """A Pod 0.21 question answer or lead answer (route `pod`) an earlier release recorded. OS no longer
        delivers to a Pod 0.21 objective (#403): the row is retired as superseded, once, nothing new is sent, and an
        earlier attempt's delivery evidence stays as it is."""
        return self.requests.settle(row['id'], 'superseded', final=True,
                                    detail='OS no longer delivers answers to Pod 0.21 objectives; nothing new was sent')
