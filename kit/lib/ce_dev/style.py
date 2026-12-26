"""One look for everything omctl prints for a person to read.

Every human-facing line goes through a `Style`, decided once per output stream:

    NO_COLOR set (any value)          plain
    FORCE_COLOR or CLICOLOR_FORCE     styled, even into a pipe
    TERM=dumb                         plain
    otherwise                         styled only when the stream is a terminal

Plain means exactly the text: no escape codes and no emoji, so a pipe, a log,
captured probe output and anything that parses the output see stable words.
Styled output uses 24-bit colour when COLORTERM says truecolor or 24bit and the
nearest of the 16 ANSI colours otherwise, and npm-style emoji only with a UTF-8
locale on a terminal that can draw them (not the Linux console); an ASCII glyph
stands in otherwise. Colour never carries meaning on its own: every status also
has a word or a glyph.

`--json` output, completion scripts and anything another program parses never pass
through here.

Stdlib only, and nothing from ce_core: help and error messages must work on edge and
with python alone. The palette is read from the generated
ce_dev.theme (semantic roles of the pinned j3w1 theme; see theme.lock.json).
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import textwrap
from dataclasses import dataclass

# role -> (theme role for 24-bit colour, ANSI SGR for the 16-colour fallback or '', bold)
#
# The theme's accent is a red close to its danger red, so red is kept for what went
# wrong: structure (titles, headings, commands) is told apart by weight and the
# theme's light text roles, and a heading never reads as an error.
PALETTE = {
    'title': ('text-bright', '95', True),
    'heading': ('text-prose', '', True),
    'command': ('text-bright', '', True),
    'flag': ('status-info-text', '36', False),
    'label': ('text-prose', '', False),
    'muted': ('text-muted', '2', False),
    'ok': ('status-success-text', '32', False),
    'warn': ('status-warning-text', '33', False),
    'error': ('status-danger-text', '31', True),
    'info': ('status-info-text', '36', False),
    'neutral': ('status-neutral-text', '35', False),
}

# name -> (emoji, ASCII stand-in). One vocabulary for every command.
# Every emoji is one wide code point: a sequence such as U+26A0 U+FE0F (⚠️) is drawn
# one cell wide by many terminals, and the text after it overlaps the glyph.
ICONS = {
    'command': ('📦', '>'),
    'group': ('📁', '>'),
    'usage': ('🚀', '$'),
    'sudo': ('🔒', '#'),
    'options': ('🧰', '-'),
    'args': ('🔖', '-'),
    'actions': ('🧩', '-'),
    'notes': ('📝', '*'),
    'examples': ('💡', '*'),
    'json': ('🤖', '@'),
    'exit': ('🚪', '*'),
    'plan': ('📋', '*'),
    'safety': ('🚦', '!'),
    'ok': ('✅', '+'),
    'warn': ('🟡', '!'),
    'error': ('❌', 'x'),
    'refused': ('⛔', 'x'),
    'drain': ('🛑', '!'),
    'next': ('🧭', '>'),
    'info': ('💬', 'i'),
    'skip': ('➖', '-'),
    'busy': ('⏳', '~'),
    'deferred': ('💤', '-'),
    'maintenance': ('🔧', '~'),
    'unknown': ('❔', '?'),
}

# Status words the kit already prints, and how they look.
LEVELS = {
    'PASS': ('ok', 'ok'), 'OK': ('ok', 'ok'), 'CURRENT': ('ok', 'ok'), 'done': ('ok', 'ok'),
    'WARN': ('warn', 'warn'), 'DRIFT': ('warn', 'warn'), 'DRIFTED': ('warn', 'warn'),
    'PARTIAL': ('warn', 'warn'), 'PENDING': ('warn', 'warn'),
    'FAIL': ('error', 'error'), 'ERROR': ('error', 'error'), 'FAILED': ('error', 'error'),
    'REFUSED': ('refused', 'error'), 'BLOCKED': ('refused', 'error'),
    'NOT_TESTED': ('skip', 'muted'), 'SKIP': ('skip', 'muted'), 'INFO': ('info', 'info'),
    'NA': ('skip', 'muted'),
    # The monitor's states (#62): deliberate ones read quietly, and UNKNOWN is never healthy.
    'DEFERRED': ('deferred', 'muted'), 'PAUSED': ('busy', 'info'), 'MAINTENANCE': ('maintenance', 'info'),
    'UNKNOWN': ('unknown', 'warn'),
}

MIN_WIDTH, MAX_WIDTH, PLAIN_WIDTH = 60, 100, 80
_ANSI = re.compile(r'\x1b\[[0-9;]*m')


def _hex(value: str):
    m = re.fullmatch(r'#([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})', value or '')
    return tuple(int(x, 16) for x in m.groups()) if m else None


def _roles() -> dict:
    try:
        from ce_dev.theme import ROLES
        return ROLES
    except ImportError:          # a partial tree still prints, in the fallback colours
        return {}


@dataclass(frozen=True)
class Style:
    """How one stream is written. `Style()` is plain, which every renderer defaults to."""
    color: bool = False
    truecolor: bool = False
    emoji: bool = False
    width: int = PLAIN_WIDTH

    @property
    def plain(self) -> bool:
        return not self.color

    # ---------- primitives ----------

    def paint(self, text: str, role: str) -> str:
        if not self.color or not text or role not in PALETTE:
            return text
        theme_role, fallback, bold = PALETTE[role]
        rgb = _hex(_roles().get(theme_role, '')) if self.truecolor else None
        codes = (['1'] if bold else []) + (['38;2;%d;%d;%d' % rgb] if rgb else [fallback] if fallback else [])
        if not codes:
            return text
        return '\x1b[' + ';'.join(codes) + 'm' + text + '\x1b[0m'

    def icon(self, name: str) -> str:
        """The glyph for `name`, followed by a space; empty in plain output."""
        if not self.color:
            return ''
        emoji, ascii_ = ICONS.get(name, ('', ''))
        glyph = emoji if self.emoji else ascii_
        return glyph + ' ' if glyph else ''

    # ---------- semantic helpers ----------

    def title(self, text: str, icon: str = 'command') -> str:
        return self.icon(icon) + self.paint(text, 'title')

    def heading(self, text: str, icon: str = '') -> str:
        return self.icon(icon) + self.paint(text + ':', 'heading')

    def command(self, text: str) -> str:
        return self.paint(text, 'command')

    def flag(self, text: str) -> str:
        return self.paint(text, 'flag')

    def label(self, text: str) -> str:
        return self.paint(text, 'label')

    def muted(self, text: str) -> str:
        return self.paint(text, 'muted')

    def level(self, word: str, text: str = '') -> str:
        """A status word (PASS, WARN, FAIL, NOT_TESTED, ...) with its glyph and colour.

        The word itself is always kept, so the line reads the same without colour."""
        icon, role = LEVELS.get(word, ('', ''))
        return self.icon(icon) + self.paint(word, role) + (' ' + text if text else '')

    def mark(self, word: str, glyph: str) -> str:
        """A report's own status glyph when plain; the level's icon when styled."""
        if not self.color:
            return glyph
        icon, role = LEVELS.get(word, ('', ''))
        return (self.icon(icon).rstrip() or self.paint(glyph, role)) if icon else self.paint(glyph, role)

    def status(self, kind: str, text: str) -> str:
        """A whole line in one semantic role: ok, warn, error, refused, info, next."""
        role = {'refused': 'error', 'next': 'info', 'drain': 'error'}.get(kind, kind)
        return self.icon(kind) + self.paint(text, role)

    # ---------- layout ----------

    def wrap(self, text: str, indent: int = 2, hang: int | None = None) -> list:
        """Word-wrapped lines for a paragraph, never splitting a word or a command."""
        first = ' ' * indent
        rest = ' ' * (indent if hang is None else hang)
        lines = _wrap(text, max(self.width, 40), first, rest) or [first.rstrip()]
        return lines if self.plain else [_body(line, self) for line in lines]

    def columns(self, rows, indent: int = 2, gap: int = 2, left=None, cap: int = 28) -> list:
        """Two aligned columns: a name and its wrapped description.

        `left` paints the name column. A name longer than `cap` gets its own line, with
        the description below it at the common column, so one long name never pushes
        every other row off the screen."""
        rows = [(str(a), str(b)) for a, b in rows]
        if not rows:
            return []
        col = min(max(len(a) for a, _ in rows), cap) + gap
        out = []
        for name, text in rows:
            shown = left(name) if left else name
            body = _wrap(text, max(self.width - indent - col, 24)) or ['']
            body = body if self.plain else [_body(b, self) for b in body]
            if len(name) + gap > col:
                out.append(' ' * indent + shown)
                out += [' ' * (indent + col) + b for b in body]
                continue
            out.append(' ' * indent + shown + ' ' * (col - len(name)) + body[0])
            out += [' ' * (indent + col) + b for b in body[1:]]
        return out


PLAIN = Style()


def _forced(env) -> bool:
    return any(env.get(k, '') not in ('', '0', 'false') for k in ('FORCE_COLOR', 'CLICOLOR_FORCE'))


def _utf8(env) -> bool:
    for key in ('LC_ALL', 'LC_CTYPE', 'LANG'):
        value = env.get(key)
        if value:
            return bool(re.search(r'utf-?8', value, re.I))
    return False


def detect(stream=None, env=None) -> Style:
    """Decide once, for one stream, how everything written to it looks."""
    stream = sys.stdout if stream is None else stream
    env = os.environ if env is None else env
    if env.get('NO_COLOR'):
        color = False
    elif _forced(env):
        color = True
    elif env.get('TERM') == 'dumb':
        color = False
    else:
        try:
            color = bool(stream.isatty())
        except (AttributeError, ValueError, OSError):
            color = False
    if not color:
        return PLAIN
    truecolor = env.get('COLORTERM', '').lower() in ('truecolor', '24bit')
    emoji = _utf8(env) and env.get('TERM', '') not in ('linux', 'dumb', 'vt100', 'vt220')
    try:
        columns = shutil.get_terminal_size((PLAIN_WIDTH, 24)).columns
    except (OSError, ValueError):
        columns = PLAIN_WIDTH
    return Style(color=True, truecolor=truecolor, emoji=emoji,
                 width=max(MIN_WIDTH, min(columns, MAX_WIDTH)))


def strip(text: str) -> str:
    """The text without escape codes: what a plain reader would have seen."""
    return _ANSI.sub('', text)


# ---------- guidance text ----------

_COMMAND = re.compile(r'^(\s+)((?:sudo\s+)?omctl\b.*|ssh\s+\S+\s+.*omctl\b.*)$')
_HEADING = re.compile(r'^([A-Z][A-Za-z ,/()\'-]*[?:])$')
_NEXT = ('Did you mean', 'Try', 'Run', 'Discover commands with', 'To find one', 'Inspect')


def guidance(text: str, style: Style = PLAIN) -> str:
    """Decorate the plain guidance an error carries, line by line, without changing a word.

    Guidance is built as plain text where the mistake is found, far from the stream
    it is printed to; it is styled here, at the printer, so the exception itself
    stays plain for tests, logs and anyone who catches it."""
    if style.plain or not text:
        return text
    out = []
    for line in text.split('\n'):
        m = _COMMAND.match(line)
        if m:
            out.append(m.group(1) + style.command(m.group(2)))
            continue
        h = _HEADING.match(line)
        if h:
            icon = 'next' if line.startswith(_NEXT) else ''
            out.append(style.icon(icon) + style.paint(line, 'heading'))
            continue
        if line.startswith('Run: ') or line.startswith('JSON: '):
            word, _, rest = line.partition(' ')
            out.append(style.icon('next') + style.paint(word, 'heading') + ' ' + style.command(rest))
            continue
        out += [_body(piece, style) for piece in fold(line, style.width)]
    return '\n'.join(out)


def problem(kind: str, message: str, guidance_text: str = '', style: Style = PLAIN) -> str:
    """The one shape every omctl error takes: `error: ...` or `refused: ...`.

    Before, three printers said `error:`, `ERROR:` and `REFUSED:`. The word says
    which kind it is and the exit code says the same; the guidance follows after a
    blank line."""
    word = 'refused' if kind == 'refused' else 'error'
    icon = style.icon(word)
    # A long message hangs under its own first word, past the icon (two cells when it
    # is an emoji) and the prefix, so the prefix stands alone at the left edge.
    at = (3 if style.emoji and icon else len(icon)) + len(word) + 2
    pieces = [message] if style.plain else _wrap(message, max(style.width - at, 30)) or [message]
    body = ('\n' + ' ' * at).join(_body(piece, style) for piece in pieces) if not style.plain else message
    head = icon + style.paint(word + ':', 'error') + ' ' + body
    if guidance_text:
        return head + '\n\n' + guidance(guidance_text, style)
    return head


# ---------- reports ----------

# Status words that open a report line, longest first so PENDING ACTIVATION beats PENDING.
_OPENERS = ('PENDING ACTIVATION', 'NOT INSPECTED', 'PLAN ONLY', 'NOT_TESTED', 'REFUSED', 'BLOCKED',
            'PARTIAL', 'DRIFTED', 'CURRENT', 'FAILED', 'ERROR', 'DRIFT', 'PASS', 'FAIL', 'WARN',
            'INFO', 'SKIP', 'OK')
_OPENER_LEVEL = {'PENDING ACTIVATION': 'PENDING', 'NOT INSPECTED': 'NOT_TESTED', 'PLAN ONLY': ''}
_LEADING = re.compile(r'^(\s*)(' + '|'.join(re.escape(w) for w in _OPENERS) + r')(?=$|[\s:])')
_INLINE = re.compile(r'(?<![\w-])(PASS|FAIL|FAILED|WARN|DRIFT|DRIFTED|NOT_TESTED|PARTIAL|REFUSED|'
                     r'BLOCKED|PENDING ACTIVATION)(?![\w-])')
_GLYPHS = {'✓': 'ok', '⚠': 'warn', '—': 'skip', '✗': 'error', '✕': 'error', '·': 'skip'}
_TITLE = re.compile(r'^[A-Z][A-Z0-9]*(?: [A-Z0-9()/:,.—-]+)+$')
_CMD = re.compile(r'(?<![\w/.-])(?:sudo )?omctl(?: (?:--?[a-z][\w-]*|[a-z0-9<][\w./@<>|-]*|[A-Z][A-Z_]+|/[\w./-]+))*')
_STOP = {'when', 'to', 'from', 'and', 'or', 'for', 'the', 'first', 'again', 'in', 'with', 'if',
         'then', 'before', 'after', 'is', 'on', 'as', 'at', 'it', 'that', 'this', 'a', 'an', 'from',
         'instead', 'once', 'only', 'here', 'there', 'now', 'later', 'afterwards', 'into', 'by', 'of',
         'be', 'are', 'not', 'no', 'until', 'while', 'so', 'also', 'still'}


def _command_spans(line):
    """Where each `omctl ...` command sits in a line of prose.

    A command ends at the first ordinary English word after it ("... apply when
    convenient") and before trailing punctuation, so only the command is painted."""
    spans = []
    for m in _CMD.finditer(line):
        words = m.group(0).split(' ')
        first = 2 if words[0] == 'sudo' else 1
        for i in range(first, len(words)):
            if words[i].lower().rstrip('.,;:') in _STOP:
                words = words[:i]
                break
        text = ' '.join(words).rstrip('.,;:)')
        spans.append((m.start(), m.start() + len(text)))
    return spans


_FLAG = re.compile(r'(?<![\w-])(--[a-z][a-z0-9-]*)')


def _inline(segment, style):
    """Status words in their colour and --flags as flags, inside ordinary prose."""
    segment = _FLAG.sub(lambda m: style.flag(m.group(1)), segment)
    return _INLINE.sub(lambda m: style.paint(m.group(1), LEVELS.get(
        _OPENER_LEVEL.get(m.group(1), m.group(1)), ('', 'warn'))[1]), segment)


def _body(line, style):
    """Commands painted as commands, status words in their colour, everything else as is."""
    out, at = [], 0
    for start, end in _command_spans(line):
        out.append(_inline(line[at:start], style))
        out.append(style.command(line[start:end]))
        at = end
    out.append(_inline(line[at:], style))
    return ''.join(out)


_GAP = re.compile(r'^(\s*\S.*?\S)( {2,})(?=\S)')


def _wrap(text: str, width: int, first: str = '', rest: str = '') -> list:
    """textwrap, except that a `omctl ...` command is never split across lines."""
    kept = list(text)
    for start, end in _command_spans(text):
        for i in range(start, end):
            if kept[i] == ' ':
                kept[i] = '\x00'
    pieces = textwrap.wrap(''.join(kept), width=width, initial_indent=first, subsequent_indent=rest,
                           break_long_words=False, break_on_hyphens=False)
    return [piece.replace('\x00', ' ') for piece in pieces]


def fold(line: str, width: int) -> list:
    """One long report line as several, none wider than `width` where a break exists.

    No word changes. A continuation hangs under the line's value column when it has
    one (two or more spaces after a name, within the first half of the line) and two
    cells past the indent otherwise. A command stays whole so it can be copied, and
    nothing is split inside a word."""
    if len(line) <= width:
        return [line]
    indent = len(line) - len(line.lstrip(' '))
    gap = _GAP.match(line)
    at, hang = (gap.end(), gap.end()) if gap and gap.end() <= width // 2 else (indent, indent + 2)
    return _wrap(line[at:], width, line[:at], ' ' * hang) or [line]


def decorate(text: str, style: Style = PLAIN) -> str:
    """Style a plain report without changing a word of it.

    Kit modules build their reports as plain text, which is what tests, logs and
    captured probes see. On a styled terminal this recognises the shapes
    those reports already share and paints them: an ALL-CAPS title (the first one; any
    later ALL-CAPS line is a section heading), a section heading (an unindented line
    whose next line is indented, or one ending in a colon), a status word opening a
    line (PASS, FAIL, WARN, NOT_TESTED, ...) with its glyph, the ✓ ⚠ — marks, and every
    `omctl ...` command. A line wider than the terminal is folded (see `fold`).
    Plain in, plain out."""
    if style.plain or not text:
        return text
    lines = text.split('\n')
    out = []
    titled = False
    for i, line in enumerate(lines):
        nxt = lines[i + 1] if i + 1 < len(lines) else ''
        stripped = line.strip()
        if not stripped:
            out.append(line)
            continue
        first, *more = fold(line, style.width)
        role = ''
        m = _LEADING.match(first)
        g = re.match(r'^(\s*)([✓⚠—✗✕·]) (.*)$', first)
        if m:
            indent, word = m.group(1), m.group(2)
            level = _OPENER_LEVEL.get(word, word)
            icon, role = LEVELS.get(level, ('plan', 'heading')) if level else ('plan', 'heading')
            out.append(indent + style.icon(icon) + style.paint(word, role) + _body(first[m.end():], style))
            role = ''       # only the word is coloured, so its continuation is ordinary text too
        elif g and g.group(2) in _GLYPHS:
            kind = _GLYPHS[g.group(2)]
            glyph = style.icon(kind) or g.group(2) + ' '
            role = kind if kind in ('warn', 'error') else ''
            rest = style.paint(g.group(3), role) if role else _body(g.group(3), style)
            out.append(g.group(1) + glyph + rest)
        elif not line[0].isspace() and _TITLE.match(stripped) and len(stripped) > 3 and not more:
            bad = any(w in stripped for w in ('FAILED', 'BLOCKED', 'REFUSED'))
            warn = 'PENDING' in stripped
            if bad or warn:
                out.append(style.icon('error' if bad else 'warn') + style.paint(stripped, 'error' if bad else 'warn'))
            elif titled:
                out.append(style.paint(stripped, 'heading'))
            else:
                out.append(style.icon('plan') + style.paint(stripped, 'title'))
            titled = True
        elif (not line[0].isspace() and not more and len(stripped) <= 60 and not _CMD.match(stripped) and (
                stripped.endswith(':') or (nxt[:1].isspace() and nxt.strip() and not stripped.endswith('.')))):
            out.append(style.paint(line, 'heading'))
        else:
            out.append(_body(first, style))
        out += [style.paint(piece, role) if role else _body(piece, style) for piece in more]
    return '\n'.join(out)


def stdout() -> Style:
    """The style for whatever sys.stdout is right now."""
    return detect(sys.stdout)


def echo(text: str = '', file=None, end: str = '\n') -> None:
    """print() for a human-facing report: decorated on a styled terminal, verbatim otherwise."""
    stream = sys.stdout if file is None else file
    print(decorate(str(text), detect(stream)), file=stream, end=end)
