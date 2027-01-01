"""Shared typed parts for Workboard steps and owner question cards (#784, D47).

Every part declares exactly one kind:
  - instruction: {"kind": "instruction", "text": T}
  - command:     {"kind": "command", "where": W, "text": T}
  - prompt:      {"kind": "prompt", "to": S, "text": T}
"""
from __future__ import annotations

import argparse
from html import unescape
import unicodedata
from urllib.parse import unquote

from om_owner_requests import Refused

PART_KINDS = ('instruction', 'command', 'prompt')
LABEL_LIMIT = 200
TEXT_LIMIT = 2000
MAX_PARTS = 10
CARD_TEXT_LIMIT = 2400
TELEGRAM_TEXT_LIMIT = 4096

_SHELL_CHARS = frozenset('-/|=$~')
_LINE_SEPARATORS = frozenset('\x85\u2028\u2029')


def _has_surrogate(value: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in value)


def _is_blank(value: str) -> bool:
    """True when value is blank under either Python str.strip() or JavaScript String.prototype.trim()."""
    return all(ch.isspace() or ch == '\ufeff' for ch in value)


def _strip_ws(value: str) -> str:
    """Strip leading and trailing whitespace matching _is_blank (Python isspace() plus U+FEFF)."""
    start, end = 0, len(value)
    while start < end and (value[start].isspace() or value[start] == '\ufeff'):
        start += 1
    while end > start and (value[end - 1].isspace() or value[end - 1] == '\ufeff'):
        end -= 1
    return value[start:end]


def _single_line(value, label, *, missing_message):
    if not isinstance(value, str) or _is_blank(value):
        raise Refused(missing_message)
    if (len(value) > LABEL_LIMIT
            or any(ord(ch) < 32 or ord(ch) == 127 or ch in _LINE_SEPARATORS or 0xD800 <= ord(ch) <= 0xDFFF
                   for ch in value)):
        raise Refused(f'A {label} must be one line of 1 to {LABEL_LIMIT} characters. Nothing was recorded.')
    return ' '.join(value.split())


def _body_text(value, kind):
    if (not isinstance(value, str) or _is_blank(value) or len(value) > TEXT_LIMIT
            or any((ord(ch) < 32 and ch not in '\n\t') or ord(ch) == 127 or 0xD800 <= ord(ch) <= 0xDFFF
                   for ch in value)):
        noun = 'non-control text' if kind == 'instruction' else 'copyable text'
        raise Refused(f'Each {kind} text must be 1 to {TEXT_LIMIT} characters of {noun}. Nothing was recorded.')
    if kind == 'instruction':
        return value.strip('\n').rstrip()
    return value


def _is_capitalised_word(word: str) -> bool:
    core = unicodedata.normalize('NFC', word)
    if core[-1:] in ':,':
        core = core[:-1]
    return bool(core) and (core[0].isupper() or core[0].istitle()) and all(ch.islower() for ch in core[1:])


def _is_lowercase_word(word: str) -> bool:
    core = unicodedata.normalize('NFC', word)
    if core[-1:] in ',.:;!?':
        core = core[:-1]
    return bool(core) and all(ch.islower() for ch in core)


def looks_like_prose(command_text: str) -> bool:
    """Explicit R2 prose rule for command parts.

    Refuses when:
      1. The first word is a capitalised word immediately followed by a lowercase word
         (an intervening shell option or non-lowercase token stops the predicate), or
      2. The text ends in '.', '?' or '!' with no shell character ('-', '/', '|', '=', '$', '~').
    """
    stripped = _strip_ws(command_text)
    if not stripped:
        return True
    first_words = stripped.split(None, 2)
    if len(first_words) >= 2 and _is_capitalised_word(first_words[0]) and _is_lowercase_word(first_words[1]):
        return True
    if stripped[-1] in '.?!' and not any(ch in _SHELL_CHARS for ch in stripped):
        return True
    return False


def validate_part(value):
    """Validate and normalize one typed part."""
    if not isinstance(value, dict):
        raise Refused('Each part must declare kind as instruction, command or prompt. Nothing was recorded.')
    kind = value.get('kind')
    if not isinstance(kind, str) or kind not in PART_KINDS:
        raise Refused('Each part must declare kind as instruction, command or prompt. Nothing was recorded.')
    if kind == 'instruction':
        if set(value) != {'kind', 'text'}:
            raise Refused('An instruction part takes only kind and text. Nothing was recorded.')
        return {'kind': 'instruction', 'text': _body_text(value['text'], 'instruction')}
    if kind == 'command':
        if 'where' not in value or not isinstance(value.get('where'), str) or _is_blank(value['where']):
            raise Refused(
                'A command part requires where (one line, 1 to 200 characters); '
                'use an instruction part (--instruction) when nothing is run. Nothing was recorded.'
            )
        if set(value) != {'kind', 'where', 'text'}:
            raise Refused('A command part takes only kind, where and text. Nothing was recorded.')
        where = _single_line(
            value['where'], 'command part where',
            missing_message=(
                'A command part requires where (one line, 1 to 200 characters); '
                'use an instruction part (--instruction) when nothing is run. Nothing was recorded.'
            ),
        )
        text = _body_text(value['text'], 'command')
        if looks_like_prose(text):
            raise Refused(
                'Command text reads as prose, not a shell command or typed word; '
                'use an instruction part (--instruction) or prompt part (--prompt) instead. Nothing was recorded.'
            )
        return {'kind': 'command', 'where': where, 'text': text}
    # kind == 'prompt'
    if 'to' not in value or not isinstance(value.get('to'), str) or _is_blank(value['to']):
        raise Refused(
            'A prompt part requires to (one line, 1 to 200 characters), '
            'naming the agent or tab to paste it to. Nothing was recorded.'
        )
    if set(value) != {'kind', 'to', 'text'}:
        raise Refused('A prompt part takes only kind, to and text. Nothing was recorded.')
    target = _single_line(
        value['to'], 'prompt part to',
        missing_message=(
            'A prompt part requires to (one line, 1 to 200 characters), '
            'naming the agent or tab to paste it to. Nothing was recorded.'
        ),
    )
    return {'kind': 'prompt', 'to': target, 'text': _body_text(value['text'], 'prompt')}


def part_texts(parts) -> tuple[str, ...]:
    """Every text field carried by validated parts, for secret and privacy checks."""
    out = []
    for part in parts:
        if 'where' in part:
            out.append(part['where'])
        if 'to' in part:
            out.append(part['to'])
        out.append(part['text'])
    return tuple(out)


def normalized_forms(value: str) -> tuple[str, ...]:
    """Raw, HTML/URL-decoded, and double-URL-decoded forms with backticks and backslashes stripped."""
    plain = unescape(unquote(value)).replace(chr(96), '').replace('\\', '')
    decoded = unquote(unescape(unquote(value))).replace(chr(96), '').replace('\\', '')
    forms = [value]
    for form in (plain, decoded):
        if form not in forms:
            forms.append(form)
    return tuple(forms)


def part_credential_literals(texts) -> list[str]:
    """Detect credential literals in typed-part text fields using om_redact.credential_literals unchanged."""
    from om_redact import credential_literals
    found = []
    for piece in texts:
        for kind in credential_literals(piece):
            if kind not in found:
                found.append(kind)
    return found


def _default_secret_check(texts):
    found = part_credential_literals(texts)
    if found:
        raise Refused(
            'This looks like it holds ' + ', '.join(found)
            + '; typed parts never carry a secret: name where it comes from (omctl secrets ...), '
              'never the value. Nothing was recorded.'
        )


def validate_parts(parts, *, count_message=None, check_secret=True):
    """Validate 1..MAX_PARTS typed parts and verify none carries credential literals."""
    if not isinstance(parts, list) or not 1 <= len(parts) <= MAX_PARTS:
        raise Refused(
            count_message or f'Expected 1 to {MAX_PARTS} typed parts (instruction, command or prompt). Nothing was recorded.'
        )
    checked = [validate_part(part) for part in parts]
    if check_secret:
        _default_secret_check(part_texts(checked))
    return checked


def utf16_len(value: str) -> int:
    """Count UTF-16 code units, matching Telegram's single-message limit."""
    if _has_surrogate(value):
        raise Refused('Expected valid Unicode text without unpaired surrogates. Nothing was recorded.')
    return len(value.encode('utf-16-le')) // 2


def rendered_part_plain(part) -> str:
    """Plain-text rendering of one validated part, matching Telegram's visible card text."""
    kind = part['kind']
    if kind == 'instruction':
        return part['text']
    if kind == 'command':
        return 'Run ' + part['where'] + ':\n' + part['text']
    return 'Paste to ' + part['to'] + ':\n' + part['text']


def rendered_card_body(visible_question: str, parts) -> str:
    """Visible question and typed parts with the card's actual rendered framing."""
    return '\n\n'.join(('What ' + visible_question, *(rendered_part_plain(part) for part in parts)))


def validate_card_size(visible_question: str, parts, *, thread=None):
    """Verify the question plus its typed parts fit within the 2400-unit card limit and one Telegram message."""
    body_units = utf16_len(rendered_card_body(visible_question, parts))
    if body_units > CARD_TEXT_LIMIT:
        raise Refused(
            f'Question and parts exceed the {CARD_TEXT_LIMIT}-character card limit; shorten them. Nothing was recorded.'
        )
    if thread is not None:
        footer = ('Asks ' + str(thread.get('project') or '') + ' ' + str(thread.get('task') or '')
                  + ' · Post-boot seat report (Agent Map)')
        # Reserve Telegram heading (<=60), open-card notices (<=145), and section separators (<=5) plus footer.
        if body_units + 210 + utf16_len(footer) > TELEGRAM_TEXT_LIMIT:
            raise Refused(
                f'Question and parts exceed the {CARD_TEXT_LIMIT}-character card limit; shorten them. Nothing was recorded.'
            )


def parse_cli_part(kind: str, raw: str) -> dict:
    """Parse one repeatable CLI flag value into an unvalidated part dict."""
    if kind == 'instruction':
        return {'kind': 'instruction', 'text': raw}
    if kind == 'command':
        if '|' not in raw:
            raise Refused(
                'each --command is WHERE|TEXT with a non-empty WHERE '
                '(for example "on dev, in your own SSH shell|sudo systemctl reboot"); '
                'use --instruction for instructions'
            )
        where, body = raw.split('|', 1)
        if _is_blank(where):
            raise Refused(
                'each --command requires a non-empty WHERE before |; '
                'use --instruction when nothing is run'
            )
        return {'kind': 'command', 'where': where, 'text': body}
    if kind == 'prompt':
        if '|' not in raw:
            raise Refused(
                'each --prompt is TO|TEXT with a non-empty TO naming the agent or tab '
                '(for example "Director tab|Check the release status")'
            )
        target, body = raw.split('|', 1)
        if _is_blank(target):
            raise Refused('each --prompt requires a non-empty TO before | naming the agent or tab')
        return {'kind': 'prompt', 'to': target, 'text': body}
    raise Refused('Each part must declare kind as instruction, command or prompt. Nothing was recorded.')


class _OrderedPartAction(argparse.Action):
    """Collect --instruction, --command and --prompt into one ordered list."""

    def __init__(self, option_strings, dest, *, part_kind, **kwargs):
        self.part_kind = part_kind
        super().__init__(option_strings, dest, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        items = getattr(namespace, self.dest, None)
        if items is None:
            items = []
            setattr(namespace, self.dest, items)
        try:
            items.append(parse_cli_part(self.part_kind, values))
        except Refused as error:
            parser.error(str(error))


def add_part_arguments(parser):
    """Register repeatable, order-preserving --instruction, --command and --prompt flags."""
    parser.add_argument('--instruction', dest='parts', action=_OrderedPartAction, part_kind='instruction',
                        metavar='TEXT', default=None)
    parser.add_argument('--command', dest='parts', action=_OrderedPartAction, part_kind='command',
                        metavar='WHERE|TEXT', default=None)
    parser.add_argument('--prompt', dest='parts', action=_OrderedPartAction, part_kind='prompt',
                        metavar='TO|TEXT', default=None)
