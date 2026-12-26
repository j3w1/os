"""Best-effort redaction for anything the kit persists or exports.

The console's heal journal, status output and evidence viewer can leave the
screen, so they are scrubbed before they are written or printed; `scrub_json`
also walks the tuple rows console probes produce.

This is defence in depth, not a guarantee. It reduces the blast radius of an
accidental paste; it is not a licence to route credential files through it.
"""
from __future__ import annotations
import json
import re

ANSI = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))')
PEM = re.compile(r'-----BEGIN (?:[A-Z0-9 ]*PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----.*?(?:-----END (?:[A-Z0-9 ]*PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----|\Z)', re.S)
TOKEN = re.compile(r'\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|dop_v1_[A-Za-z0-9]{16,}|napi_[A-Za-z0-9_\-]{12,}|tskey-[A-Za-z0-9_\-]{12,}|sk-(?:ant-)?[A-Za-z0-9_\-]{16,}|AGE-SECRET-KEY-1[0-9A-Z]{58})\b')
# A Telegram bot token, bare or in an API URL (/bot<id>:<secret>/): every shape
# ce_hermes_paths.TELEGRAM_TOKEN accepts.
TELEGRAM = re.compile(r'(?<![A-Za-z0-9_])(?:bot)?\d{5,15}:[A-Za-z0-9_-]{30,}')
# WhatsApp identities (Baileys JIDs) and the linked-device QR payload Baileys prints.
WHATSAPP = re.compile(r'\b\d{7,15}(?::\d+)?@(?:s\.whatsapp\.net|lid|c\.us)\b|\b2@[A-Za-z0-9+/=]{20,}(?:,[A-Za-z0-9+/=]{20,}){2,}')
JWT = re.compile(r'\beyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b')
PAIR = re.compile(r'(?i)orca(?:://|%3a%2f%2f)pair[^\s\"\'<>]*')
USERINFO = re.compile(r'([A-Za-z][A-Za-z0-9+.-]*://)[^\s/\"\'<>]+:[^\s/@\"\'<>]+@')
QUERY_SECRET = re.compile(r'(?i)([?&](?:api_?key|access_token|refresh_token|token|code|password|secret|signature|sig)=)[^\s&#\"\'<>]*')
_LINE_BREAK_CHARS = '\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029'
_LINE_BREAK = re.compile(r'\r\n|[' + _LINE_BREAK_CHARS + r']')
_ASCII_LINE_BREAK = re.compile(r'\r\n|[\n\r]')
SECRET_ASSIGN = re.compile(r'''(?ix)^\s*(?:export\s+)?["']?(?:[A-Z0-9_.-]*[_-])?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|passwd|private[_-]?key|authorization|token|secret)["']?\s*[:=]\s*(.*)$''')
HEADER_SECRET = re.compile(r'(?i)\b(?:Authorization|Proxy-Authorization)\s*[:=]\s*[^' + _LINE_BREAK_CHARS + r']+')
HASHED_SECRET = re.compile(r'\$(?:2[aby]\$\d\d\$[./A-Za-z0-9]{53}|6\$[^\s:\"\']+\$[^\s:\"\']+)')
SENSITIVE_JSON_KEYS = re.compile(
    r'(?i)^(?:pairing|pairingurl|webclienturl|auth|credentials|privatekey|privatenodekey|'
    r'networklockkey|devicetoken|apikey|refreshtoken|proxy-authorization|'
    r'(?:[a-z0-9_.-]*[_-])?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|'
    r'client[_-]?secret|password|passwd|private[_-]?key|authorization|token|secret))$'
)
_SENSITIVE_JSON_EXACT = frozenset({
    'pairing', 'pairingurl', 'webclienturl', 'auth', 'credentials',
    'privatekey', 'privatenodekey', 'networklockkey', 'devicetoken',
    'apikey', 'refreshtoken', 'proxy-authorization',
})
_SENSITIVE_JSON_SUFFIXES = (
    'api_key', 'api-key', 'apikey',
    'access_token', 'access-token', 'accesstoken',
    'refresh_token', 'refresh-token', 'refreshtoken',
    'client_secret', 'client-secret', 'clientsecret',
    'password', 'passwd',
    'private_key', 'private-key', 'privatekey',
    'authorization', 'token', 'secret',
)
_KEY_CHAR = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-')
_SECRET_SUFFIX_RE = re.compile(
    r'(?i)(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|'
    r'password|passwd|private[_-]?key|authorization|token|secret)'
    r'(?P<kq>["\']?)[ \t]*+[:=][ \t]*+'
)
_BARE_STOP = frozenset(' \t,;)}]"' + "'" + _LINE_BREAK_CHARS)
_QUOTED_CONT = re.compile(r'[ \t]*+(?:\+[ \t]*+)?(?=["\'])')
_KEY_SEP_AHEAD = re.compile(r'[ \t]*+[:=]')
_MAX_JSON_DEPTH = 64
_CSI = re.compile(r'\[[0-?]*[ -/]*[@-~]')
_WORD_CHAR = re.compile(r'\w')
_JWT_PART = re.compile(r'[A-Za-z0-9_-]*')
_SCHEME_CONT = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+.-')
_SCHEME_START = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz')
_USERINFO_STOP = re.compile(r'[\s/\"\'<>]')
_AUTH_CONFIG = re.compile(r'(?i)(?:_authToken|oauth_token|_auth)\s*=')
_ENV_ASSIGN = re.compile(r'(?i)^\s*Environment=.*(?:API_KEY|TOKEN|SECRET|PASSWORD)=')
_INLINE_JSON_SECRET = re.compile(r'(?i)("(?:deviceToken|privateKey|api_key|access_token|refresh_token|client_secret|password)"\s*:\s*)"(?:[^"\\]|\\.)*"')


def _strip_ansi(text: str) -> str:
    """Linear-time equivalent of `ANSI.sub('', text)` (bounded even on unclosed OSC runs)."""
    if '\x1b' not in text:
        return text
    out = []
    pos = 0
    n = len(text)
    next_bel = -2
    last_st = None
    while pos < n:
        esc = text.find('\x1b', pos)
        if esc == -1:
            out.append(text[pos:])
            break
        if esc + 1 < n and text[esc + 1] == '[':
            match = _CSI.match(text, esc + 1)
            if match:
                out.append(text[pos:esc])
                pos = match.end()
                continue
        elif esc + 1 < n and text[esc + 1] == ']':
            start = esc + 2
            if next_bel != -1 and next_bel < start:
                next_bel = text.find('\x07', start)
            if next_bel != -1:
                out.append(text[pos:esc])
                pos = next_bel + 1
                continue
            if last_st is None:
                last_st = text.rfind('\x1b\\')
            if last_st >= start:
                out.append(text[pos:esc])
                pos = last_st + 2
                continue
        out.append(text[pos:esc + 1])
        pos = esc + 1
    return ''.join(out)


def _jwt_seg3_end(text: str, start: int, end: int) -> int:
    """Rightmost non-empty prefix end in `(start, end]` where `\\b` holds, or `-1`."""
    after_is_word = end < len(text) and _WORD_CHAR.match(text, end) is not None
    if (text[end - 1] != '-') != after_is_word:
        return end
    if after_is_word:
        dash = text.rfind('-', start, end - 1)
        return dash + 1 if dash != -1 else -1
    k = end - 1
    while k > start and text[k - 1] == '-':
        k -= 1
    return k if k > start else -1


def _iter_jwt_spans(text: str):
    """Yield `(start, end)` spans matching `JWT` in linear time."""
    if 'eyJ' not in text:
        return
    n = len(text)
    search = 0
    while search < n:
        eyj = text.find('eyJ', search)
        if eyj == -1:
            return
        if eyj > 0 and _WORD_CHAR.match(text, eyj - 1) is not None:
            search = eyj + 3
            continue
        b1 = _JWT_PART.match(text, eyj + 3).end()
        if b1 - eyj < 15 or b1 == n or text[b1] != '.':
            search = b1
            continue
        a2 = b1 + 1
        b2 = _JWT_PART.match(text, a2).end()
        if b2 == a2 or b2 == n or text[b2] != '.':
            search = b2
            continue
        a3 = b2 + 1
        b3 = _JWT_PART.match(text, a3).end()
        if b3 == a3:
            search = b3
            continue
        end = _jwt_seg3_end(text, a3, b3)
        if end == -1:
            search = a2 if (b3 < n and text[b3] == '.') else b3
            continue
        yield eyj, end
        search = b3


def _redact_jwt(text: str) -> str:
    """Linear-time equivalent of `JWT.sub('[REDACTED JWT]', text)`."""
    if 'eyJ' not in text:
        return text
    out = []
    pos = 0
    for start, end in _iter_jwt_spans(text):
        out.append(text[pos:start])
        out.append('[REDACTED JWT]')
        pos = end
    if pos == 0:
        return text
    out.append(text[pos:])
    return ''.join(out)


def _has_jwt(text: str) -> bool:
    """Linear-time equivalent of `bool(JWT.search(text))`."""
    return next(_iter_jwt_spans(text), None) is not None


def _redact_userinfo(text: str) -> str:
    """Linear-time equivalent of `USERINFO.sub(r'\\1[REDACTED USERINFO]@', text)`."""
    if '://' not in text:
        return text
    out = []
    pos = 0
    n = len(text)
    search = 0
    while search < n:
        sep = text.find('://', search)
        if sep == -1:
            break
        i = sep - 1
        scheme_start = -1
        while i >= pos and text[i] in _SCHEME_CONT:
            if text[i] in _SCHEME_START:
                scheme_start = i
            i -= 1
        if scheme_start == -1:
            search = sep + 3
            continue
        after = sep + 3
        stop = _USERINFO_STOP.search(text, after)
        seg_end = stop.start() if stop else n
        seg = text[after:seg_end]
        if '@' not in seg or ':' not in seg:
            search = sep + 3
            continue
        parts = seg.split('@')
        matched_end = -1
        offset = seg_end
        for k in range(len(parts) - 2, -1, -1):
            offset -= len(parts[k + 1]) + 1
            part = parts[k]
            if len(part) >= 2:
                colon = part.rfind(':', 0, len(part) - 1)
                if colon != -1 and (k > 0 or colon >= 1):
                    matched_end = offset + 1
                    break
        if matched_end == -1:
            search = sep + 3
            continue
        out.append(text[pos:after])
        out.append('[REDACTED USERINFO]@')
        pos = matched_end
        search = matched_end
    if pos == 0:
        return text
    out.append(text[pos:])
    return ''.join(out)


def _is_sensitive_json_key(key: str) -> bool:
    """Linear-time check for sensitive JSON object keys (exact or secret-suffixed)."""
    low = key.lower()
    if low in _SENSITIVE_JSON_EXACT:
        return True
    for suffix in _SENSITIVE_JSON_SUFFIXES:
        if low.endswith(suffix):
            prefix_len = len(low) - len(suffix)
            if prefix_len == 0:
                return True
            if low[prefix_len - 1] in '_-' and all(ch in _KEY_CHAR for ch in low[:prefix_len]):
                return True
    return False


def _split_lines(text: str):
    """Yield `(body, eol)` pairs using `_LINE_BREAK` (one line-break definition for plain text)."""
    pos = 0
    for match in _LINE_BREAK.finditer(text):
        yield text[pos:match.start()], match.group(0)
        pos = match.end()
    if pos < len(text):
        yield text[pos:], ''


def _split_ascii_lines(text: str):
    """Yield `(body, eol)` pairs split only on ASCII line breaks (`\\r\\n`, `\\n`, `\\r`)."""
    pos = 0
    for match in _ASCII_LINE_BREAK.finditer(text):
        yield text[pos:match.start()], match.group(0)
        pos = match.end()
    if pos < len(text):
        yield text[pos:], ''


def _reject_json_constant(_value: str):
    raise ValueError('non-standard JSON constant')


class _DuplicateJsonPairs:
    """Marker preserving all `(key, value)` pairs when a JSON object has duplicate keys."""
    __slots__ = ('pairs',)

    def __init__(self, pairs: list[tuple[str, object]]):
        self.pairs = pairs


def _object_pairs_hook(pairs: list[tuple[str, object]]) -> dict[str, object] | _DuplicateJsonPairs:
    out: dict[str, object] = {}
    for k, v in pairs:
        if k in out:
            return _DuplicateJsonPairs(pairs)
        out[k] = v
    return out


def _scan_quoted_end(text: str, start: int, quote: str) -> int:
    """Return index just past the closing `quote` starting at `start`, or `len(text)` if unterminated."""
    i = start + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '\\':
            i += 2
            continue
        if ch == quote:
            return i + 1
        i += 1
    return n


def _scan_container_end(text: str, start: int) -> int:
    """Return index just past the balanced `[...]` or `{...}` starting at `start`, or `len(text)`."""
    open_ch = text[start]
    close_ch = ']' if open_ch == '[' else '}'
    depth = 0
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in ('"', "'"):
            i = _scan_quoted_end(text, i, ch)
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _redact_inline_secrets(text: str, *, multiline_only: bool = False) -> str:
    """Scan every secret-named assignment without global quote state (linear time)."""
    out = []
    pos = 0
    n = len(text)
    search = 0
    while search < n:
        match = _SECRET_SUFFIX_RE.search(text, search)
        if match is None:
            break
        suffix_start = match.start()
        if suffix_start > 0 and text[suffix_start - 1].isalnum():
            search = match.end()
            continue
        key_start = suffix_start
        while key_start > 0 and text[key_start - 1] in _KEY_CHAR:
            key_start -= 1
        if key_start < suffix_start and text[suffix_start - 1] not in '_-':
            search = match.end()
            continue
        # Check for an unescaped opening quote directly before the key name.
        open_q = ''
        if key_start > 0 and text[key_start - 1] in ('"', "'"):
            if key_start < 2 or text[key_start - 2] != '\\':
                open_q = text[key_start - 1]
        close_q = match.group('kq')
        val_start = match.end()
        if val_start >= n:
            break
        if open_q and close_q != open_q:
            # Ambiguous quote boundary (e.g. `"X-API-Key: " X-API-Key: "secret"`):
            # if more non-delimiter content follows on this line, fail closed to EOL.
            if multiline_only:
                search = val_start
                continue
            eol_m = _LINE_BREAK.search(text, val_start)
            line_end = eol_m.start() if eol_m else n
            if text[val_start] == open_q:
                rest = text[val_start + 1:line_end].strip()
                if not rest or rest in (',', '}', ']', '},', '],'):
                    search = val_start + 1
                    continue
            out.append(text[pos:val_start])
            out.append('[REDACTED]')
            pos = line_end
            search = line_end
            continue
        ch = text[val_start]
        if ch in ('"', "'"):
            val_end = _scan_quoted_end(text, val_start, ch)
            has_break = _LINE_BREAK.search(text, val_start, val_end) is not None
            unterminated = val_end == n and (val_end - val_start == 1 or text[val_end - 1] != ch)
            if multiline_only:
                if not (has_break or unterminated):
                    search = val_end
                    continue
                if unterminated:
                    # Keep a trailing ASCII EOL intact so plain chunks never fuse into a following JSONL line.
                    if val_end >= val_start + 2 and text.endswith('\r\n', val_start + 1, val_end):
                        val_end -= 2
                    elif val_end >= val_start + 1 and text[val_end - 1] in '\n\r':
                        val_end -= 1
                inner = text[val_start + 1:val_end if unterminated else val_end - 1]
                if not unterminated and (
                    _SECRET_SUFFIX_RE.search(inner)
                    or (val_end < n and text[val_end] not in _BARE_STOP)
                ):
                    # Do not swallow across lines into a following secret key or opening quote; redact to EOL.
                    eol_m = _LINE_BREAK.search(text, val_start)
                    line_end = eol_m.start() if eol_m else n
                    out.append(text[pos:val_start])
                    out.append(ch + '[REDACTED]' + ch)
                    pos = line_end
                    search = line_end
                    continue
                out.append(text[pos:val_start])
                out.append(ch + '[REDACTED]' + ch)
                pos = val_end
                search = val_end
                continue
            if not (has_break or unterminated):
                # Consume adjacent or `+`-concatenated quoted literals (e.g. `"first" + "second"`),
                # but never swallow an adjacent quoted sibling key name followed by `:` or `=`.
                while val_end < n:
                    cont = _QUOTED_CONT.match(text, val_end)
                    if cont is None or cont.end() >= n:
                        break
                    next_q = text[cont.end()]
                    next_end = _scan_quoted_end(text, cont.end(), next_q)
                    if _LINE_BREAK.search(text, cont.end(), next_end) is not None:
                        break
                    if _KEY_SEP_AHEAD.match(text, next_end) is not None:
                        break
                    val_end = next_end
                # If a stray earlier quote made this span swallow another secret key, fail closed to EOL.
                inner = text[val_start + 1:val_end - 1]
                if _SECRET_SUFFIX_RE.search(inner):
                    eol_m = _LINE_BREAK.search(text, val_start)
                    line_end = eol_m.start() if eol_m else n
                    out.append(text[pos:val_start])
                    out.append('[REDACTED]')
                    pos = line_end
                    search = line_end
                    continue
            out.append(text[pos:val_start])
            out.append(ch + '[REDACTED]' + ch)
            pos = val_end
            search = val_end
            continue
        if multiline_only:
            search = val_start
            continue
        if text.startswith('[REDACTED]', val_start):
            red_end = val_start + len('[REDACTED]')
            if red_end == n or text[red_end] in _BARE_STOP:
                search = red_end
                continue
        if ch in ('[', '{'):
            val_end = _scan_container_end(text, val_start)
            while val_end < n and text[val_end] not in _BARE_STOP:
                val_end += 1
            out.append(text[pos:val_start])
            out.append('[REDACTED]')
            pos = val_end
            search = val_end
            continue
        val_end = val_start
        while val_end < n and text[val_end] not in _BARE_STOP:
            val_end += 1
        if val_end == val_start:
            search = val_start + 1
            continue
        out.append(text[pos:val_start])
        out.append('[REDACTED]')
        pos = val_end
        search = val_end
    if pos == 0:
        return text
    out.append(text[pos:])
    return ''.join(out)


def _scrub_json_tracked(value, *, _depth: int = 0) -> tuple[object, bool]:
    if _depth > _MAX_JSON_DEPTH:
        raise RecursionError('json depth limit')
    if isinstance(value, _DuplicateJsonPairs):
        out = {}
        for k, v in value.pairs:
            ks = str(k)
            clean_k, _ = _sanitize_text(ks, _json_depth=_depth + 1)
            if _is_sensitive_json_key(ks):
                out[clean_k] = '[REDACTED]'
            else:
                clean_v, _ = _scrub_json_tracked(v, _depth=_depth + 1)
                out[clean_k] = clean_v
        return out, True
    if isinstance(value, dict):
        out = {}
        changed = False
        for k, v in value.items():
            ks = str(k)
            clean_k, k_changed = _sanitize_text(ks, _json_depth=_depth + 1)
            if k_changed:
                changed = True
            if _is_sensitive_json_key(ks):
                if v != '[REDACTED]':
                    changed = True
                out[clean_k] = '[REDACTED]'
            else:
                clean_v, v_changed = _scrub_json_tracked(v, _depth=_depth + 1)
                if v_changed:
                    changed = True
                out[clean_k] = clean_v
        return out, changed
    if isinstance(value, (list, tuple)):
        out_list = []
        changed = False
        for item in value:
            clean_item, item_changed = _scrub_json_tracked(item, _depth=_depth + 1)
            if item_changed:
                changed = True
            out_list.append(clean_item)
        return out_list, changed
    if isinstance(value, str):
        clean, c = _sanitize_text(value, _json_depth=_depth + 1)
        return clean, bool(c)
    return value, False


def _try_scrub_json(text: str, *, _json_depth: int = 0) -> tuple[str, bool] | None:
    """If `text` is a valid JSON object/array, scrub it structurally; else return `None`."""
    if _json_depth >= _MAX_JSON_DEPTH:
        return None
    stripped = text.strip()
    if len(stripped) < 2 or stripped[0] not in '{[' or stripped[-1] not in '}]':
        return None
    try:
        parsed = json.loads(
            stripped,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_object_pairs_hook,
        )
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, (dict, list, _DuplicateJsonPairs)):
        return None
    try:
        scrubbed, changed = _scrub_json_tracked(parsed, _depth=_json_depth + 1)
    except RecursionError:
        return None
    if not changed:
        return text, False
    return json.dumps(scrubbed, ensure_ascii=False), True


def _sanitize_plain_chunk(text: str) -> str:
    for expr, repl in ((TOKEN, '[REDACTED TOKEN]'), (TELEGRAM, '[REDACTED TOKEN]')):
        text = expr.sub(repl, text)
    text = _redact_jwt(text)
    for expr, repl in ((PAIR, '[REDACTED PAIRING URL]'),
                       (WHATSAPP, '[REDACTED WHATSAPP IDENTITY]')):
        text = expr.sub(repl, text)
    text = _redact_userinfo(text)
    for expr, repl in ((QUERY_SECRET, r'\1[REDACTED]'),
                       (HEADER_SECRET, 'Authorization: [REDACTED]'),
                       (HASHED_SECRET, '[REDACTED PASSWORD HASH]')):
        text = expr.sub(repl, text)
    text = _redact_inline_secrets(text, multiline_only=True)
    lines = []
    for body, eol in _split_lines(text):
        line = body + eol
        redacted_whole_line = False
        if SECRET_ASSIGN.match(body) and not body.lstrip().startswith('#'):
            prefix = re.split(r'[:=]', body, maxsplit=1)[0]
            line = prefix + '= [REDACTED ASSIGNMENT]' + (eol or '\n')
            redacted_whole_line = True
        # Common npm, Git credential and service Environment assignments; preserve paths,
        # but remove literal values. Code with such assignments is marked redacted evidence.
        if _AUTH_CONFIG.search(line):
            line = '[REDACTED AUTH CONFIG LINE]' + (eol or '\n')
            redacted_whole_line = True
        if _ENV_ASSIGN.search(line):
            line = 'Environment=[REDACTED CREDENTIAL ASSIGNMENT]' + (eol or '\n')
            redacted_whole_line = True
        if not redacted_whole_line:
            # Inline JSON secret fields and mixed-text secret assignments (every sibling checked).
            body = _INLINE_JSON_SECRET.sub(r'\1"[REDACTED]"', body)
            body = _redact_inline_secrets(body)
            line = body + eol
        lines.append(line)
    return ''.join(lines)


def _sanitize_text(text: str, *, _json_depth: int = 0) -> tuple[str, int]:
    original = text
    text = _strip_ansi(text).replace('\x00', '[NUL]')
    text = PEM.sub('[REDACTED PRIVATE KEY BLOCK]', text)
    json_result = _try_scrub_json(text, _json_depth=_json_depth)
    if json_result is not None:
        clean_json, json_changed = json_result
        return clean_json, int(json_changed or clean_json != original)
    out = []
    plain_buf: list[str] = []
    for ascii_body, ascii_eol in _split_ascii_lines(text):
        line_json = _try_scrub_json(ascii_body, _json_depth=_json_depth)
        if line_json is not None:
            if plain_buf:
                out.append(_sanitize_plain_chunk(''.join(plain_buf)))
                plain_buf.clear()
            out.append(line_json[0] + ascii_eol)
        else:
            plain_buf.append(ascii_body + ascii_eol)
    if plain_buf:
        out.append(_sanitize_plain_chunk(''.join(plain_buf)))
    clean = ''.join(out)
    return clean, int(clean != original)


def sanitize(text: str) -> tuple[str, int]:
    """Best-effort defense-in-depth. Credential files are excluded before this runs."""
    return _sanitize_text(text)


# ---------- refusing input: credential literals only ----------
# sanitize() redacts output broadly, which is right for logs and wrong for refusing what someone wrote:
# `request_token = uuid.uuid5(...)` or `token=json.loads(out)["token"]` hold no secret. The detector below
# finds values that are themselves credentials: known token shapes, and secret-named settings given a
# complete literal (never a call, a subscript, $VAR or $(...)).

_TELEGRAM_STRICT = re.compile(r'(?<![A-Za-z0-9_:])(?:bot)?\d{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])')
_SECRET_NAME = r'[A-Za-z0-9_.-]*(?:TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY)'
# A match never starts after a name character, a dot or a dash (linear time on long runs), and the separator
# stays on its line, so `if password:` followed by code on the next line is not an assignment.
_LITERAL_ASSIGN = re.compile(r"""(?ix)(?<![A-Za-z0-9_.-])["']?(?P<name>""" + _SECRET_NAME + r""")["']?[\ \t]*(?:=|:)[\ \t]*
    (?: "(?P<dq>[^"\s\\]{6,})"(?![\w(\[.]) | '(?P<sq>[^'\s\\]{6,})'(?![\w(\[.])
      | (?P<bare>[A-Za-z0-9_+/=!@#%^*~-]{6,})(?=[\ \t]|$|[;&|,)]) )""", re.M)
#: Values that are references or placeholders, never a credential themselves.
_REFERENCE = re.compile(r'(?i)\$\{|\$\(|\{\{|^\$|^\+|\w\(.*\)|^<.*>$|'
                        r'^(?:none|null|nil|true|false|undefined|changeme|redacted|x{6,}|\*{3,}.*)$')
#: A plain word or identifier (a variable, a type, an option) is code, not a value.
_IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z_-]*\Z')
_LITERAL_HEADER = re.compile(r"""(?i)(?<![A-Za-z0-9_-])(?:(?:Proxy-)?Authorization[\ \t]*:[\ \t]*(?:Bearer|Basic|token|Bot|Digest|Key)[\ \t]+|"""
                             r"""(?:X-API-Key|X-Auth-Token|Api-Key|PRIVATE-TOKEN|X-Access-Token)[\ \t]*:[\ \t]*)(?![$<{])[^\s"'$]{8,}""")
_LITERAL_QUERY = re.compile(r"""(?i)[?&](?:api_?key|apikey|access_token|refresh_token|client_secret|token|password|secret|"""
                            r"""sig|signature|x-amz-signature|x-goog-signature)=(?![$<{])[^\s&#"'$]{8,}""")
_USERINFO_LITERAL = re.compile(r"""(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*://[^\s/"'<>:@]+:(?![$<{])[^\s/@"'<>]+@""")


def credential_literals(text: str) -> list[str]:
    """The kinds of credential written literally in `text` (empty when there is none). For refusing input
    that would be stored, published or run; output is redacted with sanitize() instead. A value read
    inside a command ($VAR, ${VAR}, $(…)) or a call, attribute or subscript is never one."""
    found = []
    for expr, kind in ((PEM, 'a private key'), (TOKEN, 'an API token'), (_TELEGRAM_STRICT, 'a Telegram bot token')):
        if expr.search(text):
            found.append(kind)
    if _has_jwt(text):
        found.append('a JWT')
    for expr, kind in ((PAIR, 'an Orca pairing link'), (HASHED_SECRET, 'a password hash'),
                       (_USERINFO_LITERAL, 'a URL with a password'), (_LITERAL_HEADER, 'an authorization header'),
                       (_LITERAL_QUERY, 'a token in a URL')):
        if expr.search(text):
            found.append(kind)
    for m in _LITERAL_ASSIGN.finditer(text):
        value = m.group('dq') or m.group('sq') or m.group('bare')
        if _REFERENCE.search(value) or _IDENTIFIER.match(value):
            continue                     # a reference, a placeholder, or a word in code (password=password)
        # A bare value counts when it looks like a key (letters and digits) or, for a password, any symbol.
        password = re.search(r'(?i)PASS|SECRET', m.group('name'))
        if m.group('bare') and not (re.search(r'\d', value) and re.search(r'[A-Za-z]', value)) \
                and not (password and re.search(r'[^A-Za-z]', value)):
            continue
        if m.group('bare') and len(value) < 8 and not password:
            continue
        found.append('a secret-named setting with a literal value')
        break
    return found


def scrub_json(value):
    if isinstance(value, dict):
        return {
            sanitize(str(k))[0]: ('[REDACTED]' if _is_sensitive_json_key(str(k)) else scrub_json(v))
            for k, v in value.items()
        }
    # net_probes rows are tuples, and a container this misses is a value nobody
    # scrubs. JSON renders both as arrays, so returning a list is lossless.
    if isinstance(value, (list, tuple)): return [scrub_json(x) for x in value]
    if isinstance(value, str): return sanitize(value)[0]
    return value
