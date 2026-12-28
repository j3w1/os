"""FF-2: Compact <=2 KB Director state card and Claude Code PreCompact/SessionStart hooks.

OS builds one small private markdown file (<=2048 bytes) for the Director tab,
summarizing active authorizations, recorded decisions, open asks to j3w1 and pending
standardized rules. PreCompact passes the card as preservation instructions;
SessionStart (for compact and resume events) prints it back so compaction and restarts
never lose track of owner decisions. Any other session of the proven Director tab gets it
once, with its first message (#1355).

Prompt-Cache Prefix Stability: keep static system/role/tool prefixes immutable mid-session;
append dynamic FF-2 state cards and rule diffs strictly at the tail.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import pathlib
import stat
import sys
import tempfile
import time

import om_settings

import om_core as c

MAX_BYTES = 2048
MAX_ITEM_BYTES = 200
MAX_SOURCE_ITEMS = 64
REFRESH_SECONDS = 600
UNAVAILABLE = '(source unavailable)'
FULL_RECORDS = 'omctl tasks needs-you, Workboard Answers, Telegram and pod status --all'
MAX_STDIN_BYTES = 65536
CARD_ENV = 'OM_DIRECTOR_STATE_CARD'
DEFAULT_CARD = c.HOME / '.local/state/om/director-state-card.md'
ENTRYPOINT = '/usr/local/lib/om/bin/om-director-card-hook'
PRE_COMPACT_COMMAND = f'/usr/bin/python3 -I {ENTRYPOINT} pre-compact'
SESSION_START_COMMAND = f'/usr/bin/python3 -I {ENTRYPOINT} session-start'
MAIL_WAKE_COMMAND = f'/usr/bin/python3 -I {ENTRYPOINT} mail-wake'
RULE_HOMES = (
    ('Rule home map', 'docs/agents/MODEL-STRATEGY.md', '#rule-home-map'),
    ('Owner-facing format and cards', 'docs/agents/ROLES.md', '#standing-rules'),
    ('Telegram wording and release notices', 'docs/agents/HERMES.md', '#telegram-text-standard'),
    ('Director handoff and Analyst output', 'templates/roles/director.md', ''),
)
SECTIONS = (
    ('open_cards', 'Open cards for {owner}'),
    ('recent_words', 'Verified owner words from the last 7 days'),
    ('authorizations', 'Active authorizations'),
    ('decisions', 'Recorded decisions'),
    ('open_asks', 'Open asks to {owner}'),
    ('pending_rules', 'Pending standardized rules'),
)


def card_path(environ=None) -> pathlib.Path:
    env = os.environ if environ is None else environ
    override = env.get(CARD_ENV)
    if isinstance(override, str) and override.strip():
        candidate = pathlib.Path(override.strip())
        if candidate.is_absolute() and '..' not in candidate.parts:
            return candidate
    return DEFAULT_CARD


def _reject_secret(content: str):
    from om_redact import credential_literals
    found = credential_literals(content)
    if found:
        raise ValueError('Director state card contains a secret literal (' + found[0] + ').')


def _validate_text(content: str) -> bytes:
    if not isinstance(content, str):
        raise ValueError('Director state card must be UTF-8 text.')
    encoded = content.encode('utf-8')
    if len(encoded) > MAX_BYTES:
        raise ValueError(f'Director state card exceeds {MAX_BYTES} bytes ({len(encoded)} bytes).')
    _reject_secret(content)
    return encoded


def render_card(*, authorizations=(), decisions=(), open_asks=(), pending_rules=(),
                open_cards=(), recent_words=(), dropped=0) -> str:
    """Render a compact <=2 KB Director state card."""
    values = {
        'authorizations': authorizations,
        'decisions': decisions,
        'open_asks': open_asks,
        'pending_rules': pending_rules,
        'open_cards': open_cards,
        'recent_words': recent_words,
    }
    owner = str(om_settings.core_snapshot()['owner_name'])
    lines = ['# Director State Card', '']
    for key, heading in SECTIONS:
        if key == 'pending_rules' and not values[key]:
            continue
        items = [str(item) for item in (values[key] or ()) if str(item).strip()]
        lines.append(f'## {heading.format(owner=owner)}')
        if items:
            for item in items:
                lines.append('- ' + item)
        else:
            lines.append('- (none)')
        lines.append('')
    if dropped:
        lines.append(f'{dropped} dropped. Full records: {FULL_RECORDS}.')
    text = '\n'.join(lines).rstrip() + '\n'
    _validate_text(text)
    return text


def bounded_items(items: list[str]) -> dict:
    """Keep a bounded snapshot and report its full count to the card fitter."""
    shown = []
    for item in items[:MAX_SOURCE_ITEMS]:
        _reject_secret(item)
        raw = item.encode('utf-8')
        if len(raw) > MAX_ITEM_BYTES:
            item = raw[:MAX_ITEM_BYTES - len('…'.encode())].decode('utf-8', errors='ignore') + '…'
        shown.append(item)
    return {'items': shown, 'count': len(items)}


def _read_sources(environ, *, timeout=4):
    from om_owner_requests import SOCKET
    from om_telegram_relay import exchange

    sender = {'handle': environ.get('ORCA_TERMINAL_HANDLE'), 'pane': environ.get('ORCA_PANE_KEY')}
    reply = exchange(SOCKET, {'v': 1, 'op': 'owner.director_card', 'sender': sender}, timeout=timeout)
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        raise ValueError('The state card sources did not answer.')
    return {**reply, 'decisions': _rule_homes(pathlib.Path(ENTRYPOINT).parents[1])}


def _rule_homes(root):
    items = []
    for label, relative, anchor in RULE_HOMES:
        path = root / relative
        if path.is_file():
            items.append(f'{label} · {path}{anchor}')
    return {**bounded_items(items), 'partial': len(items) != len(RULE_HOMES)}


def rebuild_card(*, environ=None, **limits):
    env = os.environ if environ is None else environ
    sources = _read_sources(env, **limits)
    sections = {}
    items = []
    total = 0
    source_clipped = False
    for key, _ in SECTIONS:
        if key == 'pending_rules':
            continue
        source = sources.get(key)
        if source is None:
            sections[key] = [UNAVAILABLE]
        else:
            sections[key] = [UNAVAILABLE] if source.get('partial') else []
            total += source['count']
            if not source_clipped:
                items.extend((key, item) for item in source['items'])
                source_clipped = source['count'] > len(source['items'])
    # Check before clipping the card, including rows that will be dropped.
    _reject_secret('\n'.join(item for _, item in items))
    dropped = total
    content = render_card(**sections, dropped=dropped)
    for key, item in items:
        sections[key].append(item)
        try:
            candidate = render_card(**sections, dropped=dropped - 1)
        except ValueError:
            sections[key].pop()
            break
        content = candidate
        dropped -= 1
    return write_card(content, environ=env)


def write_card(content: str, path: pathlib.Path | str | None = None, *, environ=None) -> dict:
    """Atomically write the <=2 KB state card with mode 0600 (no symlink following)."""
    encoded = _validate_text(content)
    target = card_path(environ) if path is None else pathlib.Path(path)
    if not target.is_absolute() or '..' in target.parts:
        raise ValueError('Director state card path must be an absolute path without "..".')
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if target.is_symlink():
        raise ValueError('Director state card path must not be a symlink.')
    fd, staged = tempfile.mkstemp(prefix=f'.{target.name}.', dir=target.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(encoded)
            stream.flush()
            os.fsync(fd)
        os.replace(staged, target)
    finally:
        pathlib.Path(staged).unlink(missing_ok=True)
    return {'ok': True, 'path': str(target), 'bytes': len(encoded),
            'sha256': hashlib.sha256(encoded).hexdigest()}


def read_card(path: pathlib.Path | str | None = None, *, environ=None) -> str | None:
    """Read the <=2 KB Director state card safely; returns None if absent, oversized, symlinked, or secret-bearing."""
    target = card_path(environ) if path is None else pathlib.Path(path)
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size == 0 or info.st_size > MAX_BYTES:
            return None
        raw = os.read(fd, MAX_BYTES + 1)
    finally:
        os.close(fd)
    if not raw or len(raw) > MAX_BYTES:
        return None
    try:
        text = raw.decode('utf-8')
        _validate_text(text)
    except (UnicodeDecodeError, ValueError):
        return None
    return text.strip()


def hook_settings() -> dict:
    """Claude Code hooks for the Director's state card and Run wake."""
    return {
        'PreCompact': [{
            'hooks': [{
                'type': 'command',
                'command': PRE_COMPACT_COMMAND,
                'timeout': 10,
            }],
        }],
        'SessionStart': [{
            'matcher': 'compact|resume',
            'hooks': [{
                'type': 'command',
                'command': SESSION_START_COMMAND,
                'timeout': 10,
            }],
        }],
        'UserPromptSubmit': [{
            'hooks': [{'type': 'command', 'command': MAIL_WAKE_COMMAND, 'timeout': 5}],
        }],
    }


def _read_event(stdin) -> dict:
    if stdin is None:
        return {}
    try:
        raw = stdin.read(MAX_STDIN_BYTES + 1)
    except OSError:
        return {}
    if not raw or len(raw) > MAX_STDIN_BYTES:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def _current_card(environ, *, rebuild=False, **limits):
    """The saved card, rebuilt first when asked or older than REFRESH_SECONDS."""
    try:
        rebuild = rebuild or not 0 <= time.time() - card_path(environ).lstat().st_mtime <= REFRESH_SECONDS
    except OSError:
        rebuild = True
    if rebuild:
        with contextlib.suppress(OSError, ValueError):   # A rejected rebuild leaves the last safe card available.
            rebuild_card(environ=environ, **limits)
    return read_card(environ=environ)


def _first_card(event, environ):
    """The card for a session of the proven Director tab that did not get it yet.

    A new Director's role record is written after its tab has started, so a SessionStart hook cannot prove that tab."""
    from om_lead_mail import _binding

    session, handle = event.get('session_id'), environ.get('ORCA_TERMINAL_HANDLE')
    given = card_path(environ).with_suffix('.session')
    if (not session or not handle or 'agent_id' in event or environ.get('OM_OWNER_SESSION') == '1'
            or read_card(given) == session or (_binding() or {}).get('director_terminal') != handle):
        return None
    card = _current_card(environ, timeout=2)    # The hook has 5 seconds, and j3w1 waits for this message.
    if card:
        write_card(session, given)
    return card


def _user_prompt(event, out, environ):
    """One reply for both users of this hook: a new session's state card and the Run wake."""
    from om_lead_mail import director_wake

    try:
        card = _first_card(event, environ)
    except Exception:   # The Run wake below must never be lost to the card.
        card = None
    wake = io.StringIO()
    director_wake(event, wake, environ)
    if not card:
        out.write(wake.getvalue())
        return
    context = 'Director state card (re-read live OS / Pod records before acting):\n\n' + card
    if wake.getvalue():
        context += '\n\n' + json.loads(wake.getvalue())['hookSpecificOutput']['additionalContext']
    out.write(json.dumps({'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': context}},
                         ensure_ascii=False) + '\n')


def hook_main(argv=None, *, stdin=None, stdout=None, environ=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    mode = args[0] if args else ''
    if mode not in ('pre-compact', 'session-start', 'mail-wake'):
        return 0
    out = sys.stdout if stdout is None else stdout
    event = _read_event(sys.stdin if stdin is None else stdin)
    if mode == 'mail-wake':
        if event.get('hook_event_name') == 'UserPromptSubmit':
            _user_prompt(event, out, os.environ if environ is None else environ)
        return 0
    source = str(event.get('source') or '').strip().lower()
    if mode == 'session-start' and source and source not in ('compact', 'resume'):
        return 0
    card = _current_card(environ, rebuild=mode == 'pre-compact')
    if not card:
        return 0
    if mode == 'pre-compact':
        # Claude Code consumes plain stdout as compaction-summary instructions.
        out.write('Preserve this Director state card verbatim across compaction:\n\n' + card + '\n')
        return 0
    payload = {
        'hookSpecificOutput': {
            'hookEventName': 'SessionStart',
            'additionalContext': (
                'Restored Director state card (re-read live OS / Pod records before acting):\n\n'
                + card
            ),
        },
    }
    out.write(json.dumps(payload, ensure_ascii=False) + '\n')
    with contextlib.suppress(OSError, ValueError):
        write_card(str(event.get('session_id') or ''), card_path(environ).with_suffix('.session'))
    return 0
