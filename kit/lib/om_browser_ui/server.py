"""The private UI's server: Unix sockets that only uid 0 may connect to, pages for the owner,
a JSON API acting through the controller's facade, and WebSockets for the desktop, status events and presence.

Every request, before anything else:
1. the peer is uid 0 (tailscaled on ui.sock, the TLS terminator on ui-tls.sock); any other is closed unread. On
   ui-tls.sock a strict PROXY v2 preface supplies the source and SNI authority; forwarded identity headers are refused;
2. the client address (Serve's X-Forwarded-For, or the PROXY source) is one address and none the UI knows is the kit's:
   loopback, the recorded addresses (settings self_addresses and refused_peers) and the ones read for them at start
   and every REFRESH_SECONDS are refused outright;
3. the login equals the configured owner (Serve's Tailscale-User-Login, or the PROXY source's tailscale whois login);
4. Host (or Serve's X-Forwarded-Host) is the configured origin's host. On the proxy transport it also matches the
   authority, which selects one of settings.origins(); Serve always selects settings['origin'];
5. last, the node behind that address is the owner's and not one of the kit's machines: Serve names the owner for a
   connection from any of the owner's untagged nodes, and an agent on dev reaches the kit's (an SSH key to ce-edge),
   so it would otherwise be the owner (FINALB-4, VIEWER2-2). A current, successful `tailscale whois` of the address
   decides, for every request that got this far (cached WHOIS_SECONDS, reused from check 3 on proxy): it is refused
   when whois fails, the node is tagged, belongs to another user, or is one of KIT_MACHINES by host name or DNS label.
Then, by kind: pages create or reuse a session cookie for permitted document navigation. Every /api/ call needs
that session and its CSRF token
in X-OM-CSRF; sessions are bound to their origin, and every state-changing call and every WebSocket needs that Origin;
downloads need the session and a same-origin (or typed) navigation. A refusal is 403 with no detail.

Password Manager values cross only these answers, each a POST answered no-store: a reveal or a copy (/api/pm/reveal,
/api/pm/value), an account's current TOTP code (/api/pm/code: the code, never its seed) and a Default proposal's card
(/api/pm/proposal: its old and new passwords, R13). They are never in a
log line, a URL, an error answer or the events stream; facade data is scrubbed of value-shaped keys first. A value
or a note the page sends travels in a POST body only; a CSV import is the body of /api/pm/import, streamed to the
controller, which holds it in memory only. The viewer's Password Manager panel saves the CE extension's offers and
fills a tab's login form through the controller (/api/pm/offers*, /api/fill*): those answers carry metadata only, and
a fill's value goes from the vault into the page through the engine, never through this server. The certificate
exceptions (/api/pm/cert/*: the tabs that show a certificate warning, Accept this certificate, Revoke) carry hosts,
leaf digests and account metadata only.

Compression requires an explicit positive preference. Versioned JS and CSS have precompressed variants. The fixed
Password Manager tree and board-only reads compress eligible display data without reflecting request input.
The compact Workboard document also checks its display data and isolates its session fields with full flushes.
"""
from __future__ import annotations

import asyncio
import base64
import collections
import errno
import functools
import gzip
import hashlib
import hmac
import html
import inspect
import json
import logging
import math
import os
import pathlib
import re
import socket
import stat
import struct
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import zlib

import om_core
import om_evidence
import om_pm_api
import om_ws
import om_browser_instances as instances
from om_browser_ctl.files import upload_visible
from om_browser_ctl.phone import FOLD
from om_browser_ctl.phone_view import api_phone
from om_browser_ctl.phone_stream import ws_phone
from om_core import HOME, SLUG

from . import previews, rfb, web
from . import settings as ui_settings
from .settings import HOST, KIT_MACHINES, KIT_PEERS, LOOPBACK, Source, address, names, origin_host, origins, peer_addresses, peer_ips

log = logging.getLogger('om_browser_ui')

UI_ROOT = pathlib.Path(__file__).resolve().parents[2] / 'browser' / 'ui'
DOWNLOADS = HOME / 'Downloads' / 'om-browser'
#: The only peer uid served: tailscaled. Tests point it at themselves.
PEER_UID = 0
PAGES: dict[str, str] = {}
WORKBOARD_SECTIONS = ()
FOLD_VIEWER_PATHS = ('/phone', '/phone/device')
PHONE_ROUTES = (*FOLD_VIEWER_PATHS, '/phone/dev-phone')
FOLD_VIEWER_META = '<meta name="om-self-viewer" content="' + ' '.join(FOLD_VIEWER_PATHS) + '">'
SELF_VIEWER_NOTICE = b"You're viewing this from the device itself; open it from your computer."
DASHBOARD_PAGE = 'renovation/dashboard.html'
MAIN_ROUTES = {
    '/': DASHBOARD_PAGE,
}
MAIN_LEGACY_REDIRECTS = {}
#: The renovation template serves a page fragment with the shared design files and external adapter scripts.
RENOVATION_TEMPLATE = 'renovation/site.html'
# D83 (#788): retire /work/agents and /om/agents when the last om.html page moves;
# /agents, /agents/<encoded-id>, and /api/om?view=agents are the sole live routes (no fallback aliases).
AGENTS_ROUTE = '/agents'
AGENTS_PAGE = 'renovation/agents.html'
# The HTTP reader accepts a request target of at most 4096 ASCII bytes.
MAX_AGENT_SEGMENT = 4096 - len(AGENTS_ROUTE + '/')
AGENT_PATH_ID = re.compile(r'[^\x00-\x1f\x7f\ud800-\udfff\\]{1,512}\Z')
_BAD_PERCENT = re.compile(r'%(?![0-9A-Fa-f]{2})')


def is_agents_path(path):
    """True for a single valid /agents/<encoded-id> segment (#788), decoding back to the exact board id."""
    if not path.startswith(AGENTS_ROUTE + '/'):
        return False
    segment = path[len(AGENTS_ROUTE) + 1:]
    if not segment or '/' in segment or len(segment) > MAX_AGENT_SEGMENT or _BAD_PERCENT.search(segment):
        return False
    try:
        decoded = urllib.parse.unquote(segment, errors='strict')
    except UnicodeDecodeError:
        return False
    return (decoded not in ('.', '..') and decoded == decoded.strip()
            and bool(AGENT_PATH_ID.fullmatch(decoded))
            and len(urllib.parse.quote(decoded, safe="!'()*")) <= MAX_AGENT_SEGMENT)


PREVIEWS_PAGE = 'renovation/previews.html'
USAGE_PAGE = 'renovation/usage.html'
SYSTEM_ROUTES = {
    '/system': 'renovation/system.html',
    **{f'/system/{node}': 'renovation/system.html' for node in (*KIT_MACHINES, *om_core.WORKSTATIONS, 'phone')},
    '/system/machine': 'renovation/machine.html',
}
RELEASES_PAGE = 'renovation/releases.html'
STEPS_PAGE = 'renovation/steps.html'
STEP_DETAIL_PAGE = 'renovation/step-detail.html'
STEP_ID_PATH = re.compile(r'/steps/([a-z0-9][a-z0-9._-]{0,63})\Z')
CARD_SLUG_PATH = re.compile(r'/steps/(card-[0-9a-f]{64})\Z')
CARD_NAMES_PATH = re.compile(r'/steps/card-([0-9a-f]{64})/names\Z')
RELEASE_VERSION_VALUE = re.compile(
    r'v?[0-9]{1,4}(?:\.[0-9]{1,4}){2}(?:-[0-9A-Za-z.-]{1,32})?(?:\+[0-9A-Za-z.-]{1,32})?\Z'
)
RELEASES_PREFIX = '/releases/'
FILES_EVIDENCE_PREFIX = '/files/evidence/'
MAX_EVIDENCE_PATH = 2048
EVIDENCE_READ_LIMIT = 512
EVIDENCE_READ_FILE_LIMIT = 256 * 1024
_EVIDENCE_SEG_BAD = re.compile(r'[/\\\x00-\x1f\x7f-\x9f\ud800-\udfff]')
_EVIDENCE_POST_VOLATILE_KEYS = frozenset({'age', 'href'})
PASSWORDS_PAGE = 'renovation/passwords.html'
FILES_PAGE = 'renovation/files.html'
BROWSER_PAGE = 'renovation/browser.html'
PHONE_PAGE = 'renovation/phone.html'
PASSWORDS_ROUTES = frozenset({
    '/passwords', '/passwords/sign-ins', '/passwords/to-save', '/passwords/vault',
    '/passwords/certificates', '/passwords/default',
})
RENOVATION_ROUTES = {
    '/renovation/kit': 'renovation/kit-date.html',
    AGENTS_ROUTE: AGENTS_PAGE,
    '/previews': PREVIEWS_PAGE,
    '/usage': USAGE_PAGE,
    '/releases': RELEASES_PAGE,
    '/steps': STEPS_PAGE,
    **SYSTEM_ROUTES,
    '/browser': BROWSER_PAGE,
    **dict.fromkeys(PHONE_ROUTES, PHONE_PAGE),
    '/files': FILES_PAGE,
    **dict.fromkeys(sorted(PASSWORDS_ROUTES), PASSWORDS_PAGE),
}
RENOVATION_ADAPTERS = {
    BROWSER_PAGE: 'om-browser.js',
    FILES_PAGE: 'om-files.js',
    PASSWORDS_PAGE: 'om-passwords.js',
    PHONE_PAGE: 'om-phone.js',
}
NOT_FOUND_PAGE = 'renovation/not-found.html'
SECONDARY_TEMPLATE_PAGES = {BROWSER_PAGE, FILES_PAGE, PASSWORDS_PAGE, NOT_FOUND_PAGE, PHONE_PAGE}


def parse_release_version_path(path: str) -> str | None:
    """Parse and strictly validate a /releases/<version> route, including percent-encoded '+' build metadata (#854)."""
    if not isinstance(path, str) or not path.startswith(RELEASES_PREFIX):
        return None
    seg = path[len(RELEASES_PREFIX):]
    if not seg or '/' in seg or len(seg) > 128 or _BAD_PERCENT.search(seg):
        return None
    try:
        decoded = urllib.parse.unquote(seg, errors='strict')
    except UnicodeDecodeError:
        return None
    if not RELEASE_VERSION_VALUE.fullmatch(decoded) or '..' in decoded:
        return None
    return decoded


def is_release_version_path(path: str) -> bool:
    """True for a single validated /releases/<version> route (#854)."""
    return parse_release_version_path(path) is not None


def _safe_access_log_path(path: str) -> str:
    """Return a fixed/safe route label for access logs so raw evidence paths are never logged (#854)."""
    if path.endswith('/files/evidence') or FILES_EVIDENCE_PREFIX in path:
        return '/files/evidence/<path>'
    return path[:200]


def _evidence_path_hash(rel_parts: tuple[str, ...]) -> str:
    """Stable opaque 64-hex key for a validated ~/evidence relative path tuple."""
    return hashlib.sha256(
        json.dumps(['evidence-path-v1', list(rel_parts)], separators=(',', ':')).encode('utf-8')
    ).hexdigest()


def _evidence_post_revision(post: dict, rel_parts: tuple[str, ...]) -> str | None:
    """Hash the complete stable JSON fields or decline a receipt for an unidentified post."""
    fields = {key: value for key, value in post.items() if key not in _EVIDENCE_POST_VOLATILE_KEYS}
    if not any(value is not None and (not isinstance(value, str) or value.strip()) for value in fields.values()):
        return None
    try:
        canonical = json.dumps(
            ['evidence-post-v3', list(rel_parts), fields], separators=(',', ':'), sort_keys=True, allow_nan=False,
        )
    except (TypeError, ValueError, RecursionError):
        return None
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _iter_board_posts(display: dict):
    """Yield post dicts from documented board inbox / needs_you locations."""
    inbox = display.get('inbox')
    if isinstance(inbox, dict) and isinstance(inbox.get('posts'), list):
        for post in inbox['posts']:
            if isinstance(post, dict):
                yield post
    build_list = display.get('build')
    if isinstance(build_list, list) and build_list and isinstance(build_list[0], dict):
        needs = build_list[0].get('needs_you')
        if isinstance(needs, dict) and isinstance(needs.get('posts'), list):
            for post in needs['posts']:
                if isinstance(post, dict):
                    yield post


def _extract_board_post_revs(display: dict) -> dict[str, str]:
    """Map evidence path_hash -> post_rev for validated /files/evidence/ posts in a board snapshot."""
    found: dict[str, str] = {}
    for post in _iter_board_posts(display):
        href = post.get('href')
        if not isinstance(href, str):
            continue
        parsed = parse_files_evidence_path(href.split('?', 1)[0].split('#', 1)[0])
        if parsed is None:
            continue
        revision = _evidence_post_revision(post, parsed)
        if revision is not None:
            found.setdefault(_evidence_path_hash(parsed), revision)
    return found


def parse_files_evidence_path(path: str) -> tuple[str, ...] | None:
    """Parse and strictly validate /files/evidence/<path>, rejecting encoded traversal and control chars (#854)."""
    if not isinstance(path, str) or not path.startswith(FILES_EVIDENCE_PREFIX) or len(path) > MAX_EVIDENCE_PATH:
        return None
    rest = path[len(FILES_EVIDENCE_PREFIX):]
    if not rest:
        return None
    raw_segments = rest.split('/')
    parts = []
    for seg in raw_segments:
        if not seg or _BAD_PERCENT.search(seg):
            return None
        try:
            decoded = urllib.parse.unquote(seg, errors='strict')
        except UnicodeDecodeError:
            return None
        if (not decoded or decoded in ('.', '..') or _EVIDENCE_SEG_BAD.search(decoded)
                or len(decoded.encode('utf-8')) > 255):
            return None
        parts.append(decoded)
    return tuple(parts)


def parse_evidence_query_path(raw: str) -> tuple[str, ...] | None:
    """Validate a relative path under ~/evidence for /api/evidence/file?path=... (#854)."""
    if (not isinstance(raw, str) or not raw or len(raw) > MAX_EVIDENCE_PATH
            or raw.startswith('/') or raw.endswith('/') or '\\' in raw):
        return None
    parts = []
    for seg in raw.split('/'):
        if (not seg or seg in ('.', '..') or _EVIDENCE_SEG_BAD.search(seg)
                or len(seg.encode('utf-8')) > 255):
            return None
        parts.append(seg)
    return tuple(parts)


_DRAIN_LIST_CSS = (
    'body{margin:0;padding:24px;background:#0b0c10;color:#e6e8ec;font:14px/1.55 system-ui,-apple-system,sans-serif}'
    'main{max-width:760px;margin:0 auto}h1{font-size:18px;margin:0 0 8px}'
    'p{color:#9aa3b2;margin:0 0 16px;font-size:12px;word-break:break-all}'
    'ol{padding-left:22px;margin:0}li{padding:4px 0;border-bottom:1px solid #1b1f2a}'
)
_DRAIN_LIST_STYLE_HASH = "'sha256-" + base64.b64encode(hashlib.sha256(_DRAIN_LIST_CSS.encode('utf-8')).digest()).decode('ascii') + "'"


def render_drain_list_html(data: dict) -> str:
    """Render the complete sealed DRAINED session list as one owner-only dark HTML page (#1302)."""
    import html as _html
    names = data.get('names') or []
    count = int(data.get('count', len(names)))
    digest = str(data.get('digest') or '')
    items = '\n'.join(f'<li>{_html.escape(str(name))}</li>' for name in names)
    idle = ''.join(f'<li>{_html.escape(name)}</li>' for name in data.get('inactive_seats', []))
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>All {count} sessions — OS</title>'
        f'<style>{_DRAIN_LIST_CSS}</style></head>'
        f'<body><main><h1>All {count} sessions covered by DRAINED</h1>'
        '<p>Note: a terminal opened in the last moment before the stop may also end.</p>'
        f'<p>Sealed digest: {_html.escape(digest)}</p><ol>{items}</ol>'
        + (f'<h2>Seats with no running agent</h2><ul>{idle}</ul>' if idle else '')
        + '</main></body></html>'
    )


def releases_steps_page(path: str) -> str | None:
    if path == '/releases' or is_release_version_path(path):
        return RELEASES_PAGE
    if path == '/steps' or CARD_SLUG_PATH.fullmatch(path):
        return STEPS_PAGE
    if STEP_ID_PATH.fullmatch(path):
        return STEP_DETAIL_PAGE
    return None



STATIC_TYPES = {'.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8',
                '.svg': 'image/svg+xml', '.txt': 'text/plain; charset=utf-8', '.png': 'image/png',
                '.woff2': 'font/woff2'}
OM_BOARD_TARGETS = frozenset({'/api/om?view=board', '/api/om?view=board&fresh=1', '/api/om?view=now'})
OM_TAB_TARGETS = {f'/api/om?view={tab}': tab for tab in ('agents', 'usage')}
OM_PROJECTION_PATH = pathlib.Path('/run/om-admin/om/om.json')
OM_COMMS_PATH = pathlib.Path('/run/om-admin/om/comms.ndjson')
OM_ROSTER_PATH = pathlib.Path('/run/om-admin/om/roster.json')
OM_LINK_LATENCY_SOCKET = pathlib.Path('/run/om-admin/om/link-latency.sock')
OM_COMMS_KEEPALIVE_S = 25.0
OM_REFRESH_REQUEST_PATH = pathlib.Path('/run/om-admin/om-refresh/refresh.req')
OM_PRIVATE_KEYS = frozenset({'csrf', 'session_cookie', 'telegram_nonce', 'callback_data'})
TELEGRAM_LINK = re.compile(r'(?i)(?:\b(?:t|telegram)\.me/|\btg://)')
PUBLIC_BOT_LINK = re.compile(r'https://t\.me/[A-Za-z0-9_]{2,29}(?i:bot)\Z')
#: Keys whose values are never sent to a page from facade data: values, codes, tokens. Matched exactly: the
#: upper-case field names (PASSWORD, TOTP_SEED) are keys of version maps, never of values.
SECRET_KEYS = frozenset({'value', 'value_b64', 'values', 'secret', 'password', 'otp', 'token', 'cookie',
                         'totp_seed', 'input', 'reply', 'note_b64', 'old_b64', 'new_b64', 'csv_b64', 'seed', 'nonce',
                         'binding'})
WORD = re.compile(r'[a-z][a-z0-9_]{0,47}\Z')
REQUEST_ID = re.compile(r'[A-Za-z0-9_.:-]{1,128}\Z')
#: An offer or account id, a tab (a CDP target id) or a document (a loader id) the panel sends back.
TOKEN = re.compile(r'[A-Za-z0-9_.:-]{1,128}\Z')
FIELDS_REVEALED = ('PASSWORD', 'TOTP_SEED')
#: The Passwords page's ids (om_pm_store's forms) and the values its Copy and Reveal read (om_browser_ctl.facade).
ACCOUNT_ID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z')
ENTRY_ID = re.compile(r'e[0-9a-f]{16}\Z')
PROPOSAL_ID = re.compile(r'p[0-9a-f]{16}\Z')
SHA256 = re.compile(r'[0-9a-f]{64}\Z')

def renovation_detail_page(path):
    if path.startswith('/passwords/accounts/') and ACCOUNT_ID.fullmatch(path.removeprefix('/passwords/accounts/')):
        return PASSWORDS_PAGE
    if path == '/files/evidence' or parse_files_evidence_path(path) is not None:
        return FILES_PAGE
    return None

EVIDENCE_ID = re.compile(r'[0-9a-f]{32}\Z')
EVIDENCE_LIMIT = re.compile(r'[0-9]{1,5}\Z')
EVIDENCE_DEFAULT_LIMIT = 400
EVIDENCE_MAX_LIMIT = 2000
EVIDENCE_HANDLE_LIMIT = 4096
EVIDENCE_ERROR_STATUS = {
    'binary': 409,
    'too_large': 413,
    'not_allowed': 404,
    'not_regular': 409,
}

#: A certificate exception's host (a lowercase name or an address literal, no port): the broker checks the rest.
CERT_HOST = re.compile(r'[0-9a-z.:-]{1,253}\Z')
VALUE_FIELDS = ('PASSWORD', 'NOTE', 'TOTP_SEED')
MAX_QUERY = 200
MAX_BULK = 100
MAX_FILENAME = 200
MAX_AUTH_INPUT = 256
#: The viewer's startup error report (#334): a fixed schema, a short message, the page's own path, rate-limited.
CLOCK = time.monotonic
CLIENT_ERROR_FIELDS = frozenset({'message', 'file', 'line', 'column'})
CLIENT_ERROR_MESSAGE = 300
CLIENT_ERROR_FILE = re.compile(r'/[A-Za-z0-9._~/-]{0,199}\Z')        # a same-origin path: no scheme, query or fragment
CLIENT_ERROR_WINDOW = 60.0
CLIENT_ERROR_PER_SESSION = 5
CLIENT_ERROR_TOTAL = 30
# A query or fragment anywhere in the message (an absolute or relative URL, or a bare ?a=b): '?' or '#' and what
# follows it up to the next space. A '?' that ends a word stays.
_QUERY = re.compile(r'[?#]\S+')
_CONTROL = re.compile(r'[\x00-\x1f\x7f-\x9f]+')
EVENTS_LIMIT = 64
#: How often the UI reads again which addresses this machine and the kit's other machines have.
REFRESH_SECONDS = 60
#: How long a tailscale whois answer about one address stands, how long a failed one is refused before whois is asked
#: again, how long whois may take, and how many addresses' answers are kept.
WHOIS_SECONDS, WHOIS_FAILED_SECONDS, WHOIS_TIMEOUT, WHOIS_CACHE = 30, 5, 5, 256
#: The TLS terminator's connection preface, including the fixed 16-byte header and all address/TLV bytes.
PROXY_SIGNATURE = b'\r\n\r\n\0\r\nQUIT\n'
PROXY_LIMIT, PROXY_TIMEOUT = 512, 5
# These timeouts cover HTTP heads on the proxy transport. Viewer sessions govern upgraded sockets.
FIRST_HEAD_TIMEOUT, KEEPALIVE_HEAD_TIMEOUT = 10, 60


# ---------- who connects ----------

class ProxyError(ValueError):
    """A refused PROXY preface: a fixed cause and, when already read, the source address. Never header values."""

    def __init__(self, cause, client=None):
        super().__init__(cause)
        self.cause, self.client = cause, client


async def read_proxy(reader):
    """The terminator's PROXY v2 source and authority, read exactly within one deadline. Bytes buffered after the
    preface stay in the reader for HTTP. Only TCP4/TCP6 PROXY and exactly one authority TLV are accepted (C3)."""
    try:
        return await asyncio.wait_for(_read_proxy(reader), PROXY_TIMEOUT)
    except asyncio.TimeoutError:
        raise ProxyError('timeout') from None
    except (asyncio.IncompleteReadError, ConnectionError, OSError):
        raise ProxyError('truncated') from None


async def _read_proxy(reader):
    head = await reader.readexactly(16)
    if head[:12] != PROXY_SIGNATURE:
        raise ProxyError('bad signature')
    if head[12] >> 4 != 2:
        raise ProxyError('bad version')
    if head[12] != 0x21:
        raise ProxyError('bad command')
    if head[13] not in (0x11, 0x21):
        raise ProxyError('bad family')
    length = int.from_bytes(head[14:16], 'big')
    if 16 + length > PROXY_LIMIT:
        raise ProxyError('oversize')
    family, size, ip_size = (socket.AF_INET, 12, 4) if head[13] == 0x11 else (socket.AF_INET6, 36, 16)
    if length < size:
        raise ProxyError('truncated')
    data = await reader.readexactly(length)
    client = address(socket.inet_ntop(family, data[:ip_size]))
    authority = None
    offset = size
    while offset < length:
        if length - offset < 3:
            raise ProxyError('truncated', client)
        kind, count = data[offset], int.from_bytes(data[offset + 1:offset + 3], 'big')
        offset += 3
        if count > length - offset:
            raise ProxyError('truncated', client)
        if kind != 0x02:
            raise ProxyError('unexpected TLV', client)
        if authority is not None:
            raise ProxyError('duplicate authority', client)
        try:
            authority = data[offset:offset + count].decode('ascii')
        except UnicodeDecodeError:
            raise ProxyError('invalid authority', client) from None
        if not 1 <= count <= 253 or not HOST.fullmatch(authority):
            raise ProxyError('invalid authority', client)
        offset += count
    if authority is None:
        raise ProxyError('missing authority', client)
    return client, authority


def tailscale_addresses(peers=()) -> dict:
    """{address: whose}, read when the UI starts: this machine's own tailnet addresses (tailscale status --json,
    Self.TailscaleIPs) and loopback, and those of the kit's other machines named in `peers`, found by host name. A
    machine that is not on the tailnet is logged and adds nothing. tailscaled answers its local socket for status
    without root; ValueError when it cannot say."""
    p = subprocess.run(['tailscale', 'status', '--json'], stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
                       env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
    if p.returncode != 0:
        raise ValueError('tailscale status --json exited ' + str(p.returncode))
    status = json.loads(p.stdout)
    ips = (status.get('Self') or {}).get('TailscaleIPs') or []
    found = {str(ip): 'this machine' for ip in (address(v) for v in ips) if ip is not None}
    if not found:
        raise ValueError('tailscale status --json names no address of this machine')
    found.update({a: 'this machine' for a in LOOPBACK})
    for name in peers:
        addresses = peer_ips(status, name)
        if not addresses:
            log.info('ui: %s is not on the tailnet; no address of it is refused', name)
        found.update({a: name for a in addresses if a not in found})
    return found


async def current_self_address(client) -> bool:
    """Only the addresses tailscaled reports for Self now can prove this controller."""
    try:
        current = await asyncio.to_thread(tailscale_addresses)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return current.get(str(client)) == 'this machine'


def tailscale_whois(client: str) -> dict:
    """The node tailscaled says has the address `client` now, from `tailscale whois --json`: {'name' (its DNS name),
    'hostname' (Hostinfo.Hostname), 'tags', 'login' (its user's login)}. tailscaled's socket answers this without root.
    ValueError for an address no node has ("peer not found") or any other failure: the caller refuses then."""
    p = subprocess.run(['tailscale', 'whois', '--json', client], stdin=subprocess.DEVNULL, capture_output=True,
                       timeout=WHOIS_TIMEOUT, env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
    if p.returncode != 0:
        raise ValueError('tailscale whois exited ' + str(p.returncode))
    doc = json.loads(p.stdout)
    node = doc.get('Node') if isinstance(doc, dict) else None
    if not isinstance(node, dict) or not isinstance(node.get('Name'), str) or not node['Name']:
        raise ValueError('tailscale whois named no node')
    tags = [] if node.get('Tags') is None else node['Tags']
    if not isinstance(tags, list):
        raise ValueError('tailscale whois gave tags that are not a list')
    identity = {'name': node['Name'], 'hostname': str((node.get('Hostinfo') or {}).get('Hostname') or ''),
                'tags': [str(t) for t in tags], 'login': str((doc.get('UserProfile') or {}).get('LoginName') or '')}
    # Addresses belongs to the node itself. AllowedIPs can include routes to other devices.
    if isinstance(node.get('Addresses'), list):
        addresses = set()
        for entry in node['Addresses']:
            if isinstance(entry, str):
                literal, _, prefix = entry.partition('/')
                ip = address(literal)
                if ip is not None and prefix == ('128' if ':' in literal else '32'):
                    addresses.add(str(ip))
        identity['addresses'] = addresses
    return identity


def kit_machine(node) -> str | None:
    """Which of KIT_MACHINES a whois node is, by its exact host name or the first label of its DNS name."""
    label, hostname = node['name'].split('.')[0].lower(), node['hostname'].lower()
    return next((name for name in KIT_MACHINES if hostname == name or label == name), None)


def _gateway_host():
    return om_core.EDGE_HOST if (om_core._DEPLOY['gateway']['enabled'] and om_core.EDGE_HOST) else ''


def client_class(machine, *, owner=False):
    if machine in ('this machine', om_core.DEV_HOST):
        return 'dev'
    edge = _gateway_host()
    if edge and machine == edge:
        return 'edge'
    return 'tailnet-owner' if owner else 'other'


def whois_client_class(node, owner_login):
    if node is None:
        return 'other'
    return client_class(kit_machine(node), owner=node['login'] == owner_login and not node['tags'])


def forbidden(request, reason, *, close=False):
    request.refusal_reason = reason
    return web.HTTPError(403, close=close)


def forwarded_client(request):
    """The client address Tailscale Serve wrote, or None. Serve's proxy (Go's httputil.ReverseProxy with Rewrite)
    deletes any X-Forwarded-For a client sent and then sets exactly one value, the connection's source address
    (tailscale v1.104.1 ipn/ipnlocal/serve.go, addProxyForwardedHeaders), and only tailscaled (uid 0) reaches this
    socket. So one plain address is Serve's; a list, an empty value or anything else is not, and is refused."""
    value = request.header('x-forwarded-for')
    if value is None or ',' in value:
        return None
    return address(value.strip())


# ---------- static files ----------

@functools.lru_cache(maxsize=4)
def globe_png(size: int, ground=None) -> bytes:
    """The site icon as a PNG, drawn from static/icon.svg's geometry: the repository holds no binary files.

    In the SVG's 16-unit box: a circle (8, 8) r 5.5, the line y 8 from x 2.5 to 13.5, and the meridian
    M8 2.5 c2 2 2 9 0 11 c-2-2-2-9 0-11, all stroked 1.5 wide in the theme's red. A ground fills the square and
    insets the globe by 14% (a home-screen icon); without one the PNG is transparent. Three by three samples per
    pixel give the edges their coverage."""
    red, sub = (0xe5, 0x39, 0x35), 3
    pad = round(size * 0.14) if ground else 0
    unit = (size - 2 * pad) / 16
    points = []                                           # the strokes as points every 0.05 units
    for i in range(700):
        a = 2 * math.pi * i / 700
        points.append((8 + 5.5 * math.cos(a), 8 + 5.5 * math.sin(a)))
    points += [(2.5 + 11 * i / 220, 8.0) for i in range(221)]
    for i in range(241):                                  # x = 8 ± 6t(1-t) on the cubic's y
        t = i / 240
        y = 2.5 * (1 - t) ** 3 + 13.5 * t * (1 - t) ** 2 + 34.5 * t * t * (1 - t) + 13.5 * t ** 3
        points += [(8 + 6 * t * (1 - t), y), (8 - 6 * t * (1 - t), y)]
    n = size * sub
    hit = bytearray(n * n)
    radius = 0.75 * unit * sub
    reach = int(radius) + 1
    for x, y in points:
        cx, cy = (pad + x * unit) * sub, (pad + y * unit) * sub
        for gy in range(max(0, int(cy) - reach), min(n, int(cy) + reach + 1)):
            dy = gy + 0.5 - cy
            span = radius * radius - dy * dy
            if span < 0:
                continue
            half = math.sqrt(span)
            lo, hi = max(0, math.ceil(cx - half - 0.5)), min(n - 1, math.floor(cx + half - 0.5))
            if lo <= hi:
                hit[gy * n + lo:gy * n + hi + 1] = b'\1' * (hi - lo + 1)
    rows = bytearray()
    for py in range(size):
        rows.append(0)
        for px in range(size):
            cover = sum(hit[(py * sub + j) * n + px * sub:(py * sub + j) * n + px * sub + sub].count(1) for j in range(sub))
            alpha = cover / (sub * sub)
            if ground:
                rows += bytes(round(g + (r - g) * alpha) for r, g in zip(red, ground))
            else:
                rows += bytes((*red, round(255 * alpha)))
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    head = struct.pack('>IIBBBBB', size, size, 8, 2 if ground else 6, 0, 0, 0)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', head) + chunk(b'IDAT', zlib.compress(bytes(rows), 9)) + chunk(b'IEND', b'')


class Assets:
    """The page templates and static files, read once at start. Static URLs carry a digest of the whole set,
    so a release that changes any file changes every URL and nothing stale is used from a cache."""

    def __init__(self, root=None):
        root = pathlib.Path(root or UI_ROOT)
        self.files = {}
        self.gzipped = {}
        digest = hashlib.sha256()
        for base, prefix in ((root / 'static', 'app/'), (root / 'vendor' / 'novnc', 'novnc/')):
            for path in sorted(base.rglob('*')):
                if not path.is_file() or path.is_symlink() or path.suffix not in STATIC_TYPES:
                    continue
                rel = prefix + path.relative_to(base).as_posix()
                data = path.read_bytes()
                digest.update(rel.encode() + b'\0' + hashlib.sha256(data).digest())
                self.files[rel] = (data, STATIC_TYPES[path.suffix])
                if path.suffix in ('.js', '.css'):
                    compressed = gzip.compress(data, compresslevel=6, mtime=0)
                    if len(compressed) < len(data):
                        self.gzipped[rel] = compressed
        # The touch icon is drawn, not shipped (globe_png); it joins the digest so a new drawing is a new URL.
        touch = globe_png(180, (0x10, 0x0c, 0x0c))
        self.files['app/icon-180.png'] = (touch, 'image/png')
        digest.update(b'app/icon-180.png\0' + hashlib.sha256(touch).digest())
        self.digest = digest.hexdigest()[:16]
        self.prefix = '/static/' + self.digest + '/'
        self.pages = {name: (root / 'pages' / name).read_text(encoding='utf-8')
                      for name in (*PAGES.values(), *MAIN_ROUTES.values())}
        # The new template and its fragments live in their own folder, so the old pages' own guard still sees only the old pages.
        for name in (RENOVATION_TEMPLATE, *dict.fromkeys(RENOVATION_ROUTES.values()),
                     NOT_FOUND_PAGE, STEP_DETAIL_PAGE):
            self.pages[name] = (root / 'pages' / name).read_text(encoding='utf-8')
        # The site icon (#526, j3w1): the Browser segment's globe in the theme's red, on every page.
        # The tab icons are inline data, so a page makes no extra request for them; the touch icon is a file.
        # The PNGs are drawn from the SVG's geometry (globe_png); the touch icon is served, never inlined.
        def inline(data, kind):
            return 'data:' + kind + ';base64,' + base64.b64encode(data).decode('ascii')
        self.icons = (f'<link rel="icon" href="{inline(self.files["app/icon.svg"][0], "image/svg+xml")}" type="image/svg+xml">'
                      f'<link rel="icon" href="{inline(globe_png(32), "image/png")}" sizes="32x32" type="image/png">'
                      f'<link rel="apple-touch-icon" href="{self.prefix}app/icon-180.png">')

    def page(self, name, csrf, login, *, instance=instances.MAIN, missing='', path=None):
        text = self.pages[name]
        if (name in (DASHBOARD_PAGE, NOT_FOUND_PAGE, STEP_DETAIL_PAGE)
                or name in RENOVATION_ROUTES.values()):
            # An svg element ignores the hidden attribute, so the sprite would take a 300 x 150 box above the page: display="none"
            # is a presentation attribute (no inline style), and <use> still reads its symbols.
            sprite = self.files['app/om-icons.svg'][0].decode('utf-8').replace(
                '<svg hidden="" aria-hidden="true">', '<svg hidden="" aria-hidden="true" display="none">', 1)
            text = self.pages[RENOVATION_TEMPLATE].replace('{{sprite}}', sprite.strip()).replace('{{content}}', text.strip())
            deployment = html.escape(json.dumps({
                'dev': om_core.DEV_HOST, 'edge': _gateway_host(), 'workstations': om_core.WORKSTATIONS,
                'viewer': om_core.VIEWER_NAME, 'preview': om_core._DEPLOY['preview']['address'],
                'reservedLabels': om_core.RETIRED_VIEWER_LABELS,
                'lanExample': om_core.DEV_LAN.rpartition('.')[0] + '.57',
                'owner': om_core._DEPLOY['owner_name'],
                'githubUser': om_core.GITHUB_USER,
                'timeZone': om_core.TIME_ZONE,
            }), quote=True)
            text = text.replace('</head>', f'<meta name="om-deployment" content="{deployment}">\n</head>', 1)
            if adapter := RENOVATION_ADAPTERS.get(name):
                script = f'<script type="module" src="{{{{static}}}}app/{adapter}"></script>'
                text = text.replace('</body>', script + '\n</body>', 1)
            if name in SECONDARY_TEMPLATE_PAGES:
                text = re.sub(r'<link rel="icon" href="[^"]+">', lambda _: self.icons, text, count=1)
                links = {'Work': '/', 'Browser': '/browser', 'Phone': '/phone'}
                place = 'phone' if name == PHONE_PAGE else 'browser'
                routes = html.escape(json.dumps(links), quote=True)
                attrs = f'data-om-place="{place}" data-om-routes="{routes}"'
                text = text.replace('<div class="page">', f'<div class="page" {attrs}>', 1)
                if name != BROWSER_PAGE:
                    skip = '<a class="btn secondary-skip" href="#main" data-page-skip>Skip to the content</a>'
                    text = text.replace(f'{attrs}>', f'{attrs}>\n{skip}', 1)
                text = text.replace('</head>', '<link rel="stylesheet" href="{{static}}app/om-secondary.css">\n</head>', 1)
            if name == BROWSER_PAGE:
                text = text.replace('<title>OS</title>', '<title>{{title}}</title>')
                text = text.replace('</head>', '<meta name="om-desktop-name" content="{{desktop-name}}">\n'
                                    '<link rel="stylesheet" href="{{static}}app/om-browser.css">\n</head>', 1)
            elif name == PHONE_PAGE:
                text = text.replace('<title>OS</title>', '<title>OS · Phone</title>')
                text = text.replace('viewport-fit=cover', 'viewport-fit=cover, interactive-widget=resizes-content')
                text = text.replace('</head>', '<link rel="stylesheet" href="{{static}}app/om-phone.css">\n</head>', 1)
        if name == DASHBOARD_PAGE:
            text = re.sub(r'<link rel="icon" href="data:image/svg\+xml,[^"]+">', lambda _: self.icons, text, count=1)
            sheet = '<link rel="stylesheet" href="{{static}}app/om-dashboard.css">'
            script = '<script type="module" src="{{static}}app/om-dashboard.js"></script>'
            text = text.replace('</head>', sheet + '\n</head>', 1).replace('</body>', script + '\n</body>', 1)
        elif name == AGENTS_PAGE:
            text = text.replace(
                '</head>',
                '<link rel="stylesheet" href="{{static}}app/om-agents.css">\n</head>',
                1,
            ).replace(
                '</body>',
                '<script src="{{static}}app/om-agent-map.js"></script>\n'
                '<script type="module" src="{{static}}app/om-page-agents.js"></script>\n</body>',
                1,
            )
        elif name == PREVIEWS_PAGE:
            text = text.replace('</head>', '<link rel="stylesheet" href="{{static}}app/om-previews.css">\n</head>', 1)
            text = text.replace('</body>', '<script type="module" src="{{static}}app/om-previews.js"></script>\n</body>', 1)
        elif name == USAGE_PAGE:
            sheet = '<link rel="stylesheet" href="{{static}}app/om-usage.css">'
            script = '<script type="module" src="{{static}}app/om-page-usage.js"></script>'
            text = text.replace('</head>', sheet + '\n</head>', 1).replace('</body>', script + '\n</body>', 1)
        elif name in SYSTEM_ROUTES.values():
            script = '<script type="module" src="{{static}}app/om-system.js"></script>'
            text = text.replace('</body>', script + '\n</body>', 1)
        elif name == RELEASES_PAGE:
            sheet = '<link rel="stylesheet" href="{{static}}app/om-releases.css">'
            script = '<script type="module" src="{{static}}app/om-page-releases.js"></script>'
            text = text.replace('</head>', sheet + '\n</head>', 1).replace('</body>', script + '\n</body>', 1)
        elif name in (STEPS_PAGE, STEP_DETAIL_PAGE):
            sheet = '<link rel="stylesheet" href="{{static}}app/om-steps.css">'
            script = '<script type="module" src="{{static}}app/om-page-steps.js"></script>'
            text = text.replace('</head>', sheet + '\n</head>', 1).replace('</body>', script + '\n</body>', 1)
        text = text.replace('<link rel="icon" href="data:,">', self.icons)
        for key, value in (('static', self.prefix), ('csrf', csrf), ('login', login), ('title', instance.title),
                           ('desktop-name', instance.title), ('dev-host', om_core.DEV_HOST)):
            text = text.replace('{{' + key + '}}', html.escape(value, quote=True))
        if name == NOT_FOUND_PAGE:
            shown = missing if len(missing) <= 120 else missing[:119] + '…'
            text = text.replace('<title>OS</title>', '<title>OS · Not found</title>')
            text = text.replace('{{browser-home}}', '/browser')
            text = text.replace('{{browser-back}}', 'Back to Browser')
            text = text.replace('{{path}}', html.escape(shown, quote=True))
        return text.encode('utf-8')

    def static(self, path):
        if not path.startswith(self.prefix):
            return None
        return self.files.get(path[len(self.prefix):])


# ---------- scrubbing ----------

def scrub(value, depth=0, drop=SECRET_KEYS):
    """Facade data for a page: value-shaped keys dropped, a 'code' kept only when it is an error word, strings
    and lists bounded. Applied to everything the facade returns except a value or a proposal's card values."""
    if depth > 12:
        return None
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            key = str(key)
            if key in drop:
                continue
            if key == 'code' and not (isinstance(item, str) and WORD.match(item)):
                continue
            out[key[:80]] = scrub(item, depth + 1, drop)
        return out
    if isinstance(value, (list, tuple)):
        return [scrub(v, depth + 1, drop) for v in list(value)[:5000]]
    if isinstance(value, str):
        return value[:2000]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:200]


#: Password Manager answers also lose any `note`: a note is a value (R5), read only by /api/pm/value. (Elsewhere a
#: `note` is CE's own text, such as a save offer's state, and stays.)
PM_SECRET_KEYS = SECRET_KEYS | {'note'}


def pm_scrub(value):
    return scrub(value, drop=PM_SECRET_KEYS)


def pm_view_fields(doc, *names):
    if not isinstance(doc, dict):
        return None
    return {key: doc[key] for key in names if key in doc and type(doc[key]) in (str, int, bool, type(None))}


def pm_view_items(values, kind):
    return (value for value in values[:5000] if isinstance(value, kind)) if isinstance(values, list) else ()


def pm_account_views(values):
    """Give list and search the same account shape for the page's refresh comparison."""
    accounts = []
    for account in pm_view_items(values, dict):
        row = pm_view_fields(account, 'id', 'path', 'label', 'service', 'username', 'site', 'login_url', 'auth',
                             'idp_account', 'has_note', 'default', 'default_confirmed', 'revision')
        row.update(origins=list(pm_view_items(account.get('origins'), str)),
                   totp=pm_view_fields(account.get('totp'), 'has_seed', 'auto'),
                   versions=pm_view_fields(account.get('versions'), 'TOTP_SEED'),
                   last_use=pm_view_fields(account.get('last_use'), 'at', 'principal'))
        sync = account.get('sync')
        row['sync'] = ({**pm_view_fields(sync, 'marked', 'state', 'seed'),
                        'last': pm_view_fields(sync.get('last'), 'outcome', 'at', 'pending')}
                       if isinstance(sync, dict) else None)
        row['history'] = [
            {**pm_view_fields(entry, 'id', 'source', 'added_at'),
             'last_login': pm_view_fields(entry.get('last_login'), 'at', 'outcome'),
             **({'login_retry': pm_view_fields(entry.get('login_retry'), 'failed_at', 'id', 'state')}
                if isinstance(entry.get('login_retry'), dict) else {})}
            for entry in pm_view_items(account.get('history'), dict)]
        row['cert_exceptions'] = [
            {**pm_view_fields(cert, 'host', 'sha256', 'error', 'accepted_at'),
             'accepted_by': pm_view_fields(cert.get('accepted_by'), 'principal', 'on_behalf', 'label')}
            for cert in pm_view_items(account.get('cert_exceptions'), dict)]
        accounts.append({key: value for key, value in row.items() if key in account})
    return accounts


def pm_tree_view(tree):
    """Project pm.tree's metadata for the Passwords page and Browser drawer."""
    result = {
        **pm_view_fields(tree, 'fetched_at', 'dev_retry_unavailable'),
        'accounts': pm_account_views(tree.get('accounts')),
        'source': pm_view_fields(tree.get('source'), 'generation'),
        'backup': pm_view_fields(tree.get('backup'), 'pending_changes', 'backup_warning'),
        'partial_reasons': [pm_view_fields(reason, 'reason', 'path')
                            for reason in pm_view_items(tree.get('partial_reasons'), dict)],
        'proposals': [{**pm_view_fields(p, 'id', 'state'), 'account': pm_view_fields(p.get('account'), 'label')}
                      for p in pm_view_items(tree.get('proposals'), dict)],
        'unresolved_writes': [
            {**pm_view_fields(write, 'status', 'action', 'field', 'time', 'step'),
             'accounts': list(pm_view_items(write.get('accounts'), str))}
            for write in pm_view_items(tree.get('unresolved_writes'), dict)],
    }
    if 'dev_login_failures' in tree:
        result['dev_login_failures'] = [
            {**pm_view_fields(account, 'id', 'label'), 'history': [
                {**pm_view_fields(entry, 'id'),
                 'last_login': pm_view_fields(entry.get('last_login'), 'at', 'outcome'),
                 **({'login_retry': pm_view_fields(entry['login_retry'], 'failed_at', 'id', 'state')}
                    if isinstance(entry.get('login_retry'), dict) else {})}
                for entry in pm_view_items(account.get('history'), dict)]}
            for account in pm_view_items(tree.get('dev_login_failures'), dict)]
    return pm_scrub(result)


def pm_search_view(found):
    if not isinstance(found, dict):
        return {}
    return pm_scrub({'accounts': pm_account_views(found.get('accounts')), 'matched': found.get('matched', {})})


def encoding_quality(value, encoding):
    """A coding needs an explicit positive preference."""
    accepted = 0
    for part in value.lower().split(','):
        coding, sep, weight = part.strip().partition(';')
        if coding.rstrip() != encoding:
            continue
        if sep:
            quality = re.fullmatch(r'q=(0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)', weight.strip())
            if quality is None or float(quality[1]) == 0:
                return 0
            accepted = max(accepted, float(quality[1]))
        else:
            accepted = 1
    return accepted


def accepts_gzip(value):
    return encoding_quality(value, 'gzip') > 0


def om_display_gzip_safe(display, rendered):
    """Check display fields before escaping as well as the rendered content."""
    from om_redact import credential_literals

    pending = [display]
    strings = []
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if any(key.casefold() in SECRET_KEYS or key.casefold() in OM_PRIVATE_KEYS for key in value):
                return False
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str):
            url_text = html.unescape(urllib.parse.unquote(value))
            if TELEGRAM_LINK.search(url_text) and not PUBLIC_BOT_LINK.fullmatch(value):
                return False
            strings.append(value)
            if url_text != value:
                strings.append(url_text)
    return not credential_literals('\n'.join(strings)) and not credential_literals(rendered.decode('utf-8'))


def error_code(error) -> str:
    """The code a page may see for a facade error: a known word, never the error's text."""
    code = getattr(error, 'code', None)
    return code if isinstance(code, str) and WORD.match(code) else 'failed'


class FacadeFailed(Exception):
    """A facade call raised: answered as {ok: false, code[, message]} with `status`."""

    def __init__(self, code, status, message=None):
        super().__init__(code)
        self.code = code
        self.status = status
        self.message = message


def where(error) -> str:
    """file:line where an error was raised, for a log line that must not carry the error's text."""
    tb = error.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    return (os.path.basename(tb.tb_frame.f_code.co_filename) + ':' + str(tb.tb_lineno)) if tb else '?'


# ---------- names ----------

def upload_name(raw: str) -> str:
    """A safe file name from what the viewer's device called the file: one path component, no control,
    format or bidirectional characters, no leading dot, at most MAX_FILENAME UTF-8 bytes."""
    name = unicodedata.normalize('NFC', raw)
    name = name.replace('\\', '/').rsplit('/', 1)[-1]
    name = ''.join('_' if unicodedata.category(c) in ('Cc', 'Cf', 'Cs', 'Co', 'Cn', 'Zl', 'Zp') else c for c in name)
    name = name.strip().lstrip('.').strip()
    while len(name.encode('utf-8')) > MAX_FILENAME:
        stem, dot, ext = name.rpartition('.')
        name = (stem[:-1] + dot + ext) if dot and stem and len(ext) <= 16 else name[:-1]
    return name or 'upload'


def plain_name(name: str) -> bool:
    """A name that can only mean one file directly in the downloads folder."""
    return (bool(name) and name not in ('.', '..') and '/' not in name and '\\' not in name and '\0' not in name
            and len(name.encode('utf-8')) <= 255 and not any(unicodedata.category(c) == 'Cc' for c in name))


# ---------- the application ----------

async def release_viewer_workers(workers, release):
    """Finish releasing a viewer's facade state even if its socket expires during cleanup."""
    for worker in workers:
        worker.cancel()

    async def cleanup():
        await asyncio.gather(*workers, return_exceptions=True)
        await release()

    task = asyncio.create_task(cleanup())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


class ViewerSocket(om_ws.AsyncConnection):
    """Bind application traffic to the session admitted by the HTTP upgrade."""

    def __init__(self, reader, writer, max_message, sessions, session):
        super().__init__(reader, writer, client=False, max_message=max_message)
        self.sessions = sessions
        self.session = session

    def admit(self, activity=False):
        reason = (self.sessions.touch_socket(self.session) if activity else
                  self.sessions.socket_end_reason(self.session))
        if reason is not None:
            raise ConnectionError('viewer session ended')

    async def send(self, message, *, fragment=None):
        self.admit()
        await super().send(message, fragment=fragment)

    async def close(self, code=om_ws.NORMAL, reason='', timeout=2.0):
        # The route owns the named close after expiry, including during handler cleanup.
        if self.sessions.socket_end_reason(self.session) is None:
            await super().close(code, reason, timeout)

    async def close_session(self, reason):
        if self.closed or self.state.close_sent:
            # Cancelling the handler can interrupt the existing handshake or its bounded writer flush.
            self._abort()
        else:
            await super().close(om_ws.POLICY, reason)


class App:
    def __init__(self, facade, settings, *, assets=None, downloads=None, connect_vnc=None, local_addresses=None,
                 whois=None, transport='serve', instance=None, session_state=None, system_view=None,
                 evidence_read_state=None):
        if transport not in ('serve', 'proxy'):
            raise ValueError('unknown UI transport')
        self.transport = transport
        self.facade = facade
        # The client-error reports' times: per session (a dict pruned on every report) and for all sessions.
        self.client_errors: dict = {}
        self.client_errors_all = collections.deque()
        self.client_errors_dropped = None
        config = getattr(getattr(facade, 'ctl', None), 'config', None)
        bound = getattr(config, 'instance', None)
        self.instance = instances.resolve(instance if instance is not None else
                                          bound if isinstance(bound, instances.Instance) else instances.MAIN)
        self.system_view = system_view
        self.settings = Source.of(settings if settings is not None else ui_settings.path_for(self.instance), self.instance)
        self.assets = assets or Assets()
        self.downloads = pathlib.Path(downloads or DOWNLOADS)
        self.cookie_name = web.COOKIE
        self.sessions = web.Sessions(cookie_name=self.cookie_name, state=session_state)
        # One (uncompressed SHA-256, gzip ETag) pair per resident display view.
        self._om_gzip_validators = dict.fromkeys(('board', 'now', *OM_TAB_TARGETS.values()))
        self._evidence_key = os.urandom(32)
        self._evidence_handles: collections.OrderedDict[str, str] = collections.OrderedDict()
        self._evidence_open_proofs: collections.OrderedDict[str, tuple[str, str, str, int]] = collections.OrderedDict()
        self._evidence_last_obs_ns = 0
        config_state = getattr(config, 'state', None)
        if evidence_read_state is not None:
            self._evidence_read_state: pathlib.Path | None = pathlib.Path(evidence_read_state)
        elif session_state is not None:
            self._evidence_read_state = pathlib.Path(session_state).parent / 'evidence-read-receipts.json'
        elif isinstance(config_state, (str, os.PathLike)):
            self._evidence_read_state = pathlib.Path(config_state) / 'evidence-read-receipts.json'
        else:
            self._evidence_read_state = None
        self._evidence_read_receipts: collections.OrderedDict[str, dict] = collections.OrderedDict()
        self._evidence_read_stat: tuple[int, int, int] | None = None
        self._load_evidence_receipts()
        self._status_lock = asyncio.Lock()
        self.connect_vnc = connect_vnc or rfb.open_vnc
        self.warned = None
        #: Reads the addresses refused as clients when the UI starts: this machine's own and those of the kit's other
        #: machines the settings name (tailscale_addresses); tests give their own (a list, or {address: whose}).
        self.local_addresses = local_addresses or (lambda: tailscale_addresses(self.peer_names()))
        self.started_addresses = {}
        self.read_failed = None
        self.refused_from = set()
        #: Names the node behind a client address (tailscale_whois); tests give their own.
        self.whois = whois or tailscale_whois
        self.whois_answers = {}             # address -> (monotonic time whois was asked, node or None)
        self.whois_pending = {}             # address -> the whois being asked now

    async def whois_node(self, client: str):
        """The node behind `client` from a whois asked at most WHOIS_SECONDS ago, or None when whois failed or took
        longer than WHOIS_TIMEOUT (remembered for WHOIS_FAILED_SECONDS): the caller refuses then. One whois per address
        at a time: requests that come meanwhile wait for its answer."""
        asked, node = self.whois_answers.get(client, (None, None))
        if asked is not None and time.monotonic() - asked < (WHOIS_SECONDS if node else WHOIS_FAILED_SECONDS):
            return node
        pending = self.whois_pending.get(client)
        if pending is None:
            pending = self.whois_pending[client] = asyncio.ensure_future(self.ask_whois(client))
            pending.add_done_callback(lambda done: self.whois_pending.pop(client, None)
                                      if self.whois_pending.get(client) is done else None)
        return await asyncio.shield(pending)

    async def ask_whois(self, client: str):
        now = time.monotonic()
        try:
            node = await asyncio.wait_for(asyncio.to_thread(self.whois, client), WHOIS_TIMEOUT)
        except Exception as e:
            node = None
            if 'whois:' + client not in self.refused_from and len(self.refused_from) < 64:
                self.refused_from.add('whois:' + client)
                log.warning('ui: tailscale whois could not name the node of %s (%s): its requests are refused', client,
                            type(e).__name__)
        if len(self.whois_answers) >= WHOIS_CACHE:
            self.whois_answers.clear()
        self.whois_answers[client] = (now, node)
        return node

    def peer_names(self) -> list:
        settings = self.settings.current()
        return sorted(set((settings or {}).get('refused_peers') or {}) | set(KIT_PEERS))

    async def refresh_addresses(self):
        """Add the addresses this machine and the kit's other machines have now (read at start, then every
        REFRESH_SECONDS: ce-edge may join the tailnet later, and a read at boot may come before tailscaled answers) to
        those already refused. Nothing is ever taken away, and a failed read keeps them and the recorded ones."""
        try:
            found = await asyncio.to_thread(self.local_addresses)
            pairs = found.items() if isinstance(found, dict) else ((v, 'this machine') for v in found)
            new = {str(ip): whose for ip, whose in ((address(v), w) for v, w in pairs)
                   if ip is not None and str(ip) not in self.started_addresses}
            self.started_addresses.update(new)
            if new or self.read_failed is None:
                log.info('ui: %d addresses of this machine and the kit\'s other machines are refused as clients',
                         len(self.started_addresses))
            self.read_failed = False
        except Exception as e:
            if not self.read_failed:
                log.warning('ui: the addresses of this machine and the kit\'s other machines could not be read (%s); '
                            'the ones already known apply', type(e).__name__)
            self.read_failed = True

    async def keep_refreshing(self):
        while True:
            await asyncio.sleep(REFRESH_SECONDS)
            await self.refresh_addresses()
            self.sessions.flush()

    # ----- connection -----

    async def connection(self, reader, writer):
        try:
            if not self.peer_allowed(writer):
                return
            proxy = None
            if self.transport == 'proxy':
                try:
                    proxy = await read_proxy(reader)
                except ProxyError as e:
                    self.proxy_refused(e.client, e.cause)
                    return
            first = True
            while True:
                try:
                    deadline = (FIRST_HEAD_TIMEOUT if first else KEEPALIVE_HEAD_TIMEOUT) if proxy is not None else None
                    async with asyncio.timeout(deadline):
                        request = await web.read_request(reader, proxy=self.transport == 'proxy')
                    first = False
                except TimeoutError:
                    # Idle keep-alive expiry is ordinary: reserve refusal logs for a missing
                    # first head and identity failures, including requests from the kit's machines.
                    if first:
                        self.proxy_refused(proxy[0], 'request head timeout')
                    return
                except web.HTTPError as e:
                    settings = None
                    if proxy is not None:
                        settings = self.settings.current()
                        if e.status == 403:
                            self.proxy_refused(proxy[0], 'forwarded header')
                            client = client_class(self.known_machine(proxy[0], settings))
                        # A malformed request still answers under the TLS name the root terminator supplied.
                        origin = self.proxy_origin(settings, proxy[1])
                        if origin:
                            settings = dict(settings, origin=origin)
                    await self.refuse(writer, e.status, close=True, settings=settings)
                    if proxy is not None and e.status == 403:
                        log.info('ui: request-head 403 client=%s reason=identity', client)
                    return
                if request is None:
                    return
                request.writer = writer
                request.proxy = proxy
                keep = await self.handle(request, reader, writer)
                if not keep:
                    return
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
            pass
        except Exception as e:                  # one broken request never ends the server; its text is never logged
            log.error('ui: internal error (%s at %s)', type(e).__name__, where(e))
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    def proxy_refused(self, client, cause):
        """One fixed cause per source, bounded like the other identity refusals; no HTTP or authority values."""
        key = 'proxy:' + str(client or 'unknown') + ':' + cause
        if key not in self.refused_from and len(self.refused_from) < 64:
            self.refused_from.add(key)
            log.warning('ui: refused a proxy connection from %s (%s)', client or 'unknown', cause)

    @staticmethod
    def proxy_origin(settings, authority):
        return next((o for o in origins(settings) if urllib.parse.urlsplit(o).hostname == authority), None)

    @staticmethod
    def peer_allowed(writer) -> bool:
        sock = writer.get_extra_info('socket')
        try:
            _pid, uid, _gid = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                                  struct.calcsize('3i')))
        except (OSError, AttributeError):
            return False
        if uid != PEER_UID:
            log.warning('ui: refused a connection from uid %d', uid)
            return False
        return True

    async def refuse(self, writer, status, *, close=False, settings=None, headers=(), head_only=False, body=None):
        if body is None:
            body = (web.REASONS.get(status, 'Error') + '\n').encode()
        await web.send(writer, status, web.security_headers(settings) + [('Content-Type', 'text/plain; charset=utf-8'),
                                                                       *headers],
                       body, close=close, head_only=head_only)

    # ----- one request -----

    async def handle(self, request, reader, writer) -> bool:
        """Answer one request; False when the connection must close afterwards."""
        settings = self.settings.current()
        status = 0
        request.client_class = 'other'
        request.refusal_reason = 'identity'
        try:
            if settings is None or not settings.get('owner_login') or not settings.get('origin') \
                    or not settings.get('self_addresses') or any(n not in settings['refused_peers'] for n in KIT_PEERS):
                client = (request.proxy[0] if request.proxy else None) if self.transport == 'proxy' else forwarded_client(request)
                request.client_class = client_class(self.known_machine(client, settings))
                reason = self.settings.error or ('no owner login, origin or self_addresses in the settings'
                                                 + (', or refused_peers does not name ' + ' and '.join(KIT_PEERS)
                                                    if KIT_PEERS else ''))
                if self.warned != reason:
                    self.warned = reason
                    log.warning('ui: not configured, refusing every request: %s', reason)
                raise web.HTTPError(403, close=True)
            try:
                login = await self.identity(request, settings)
            except web.HTTPError as e:
                # The proxy source/authority is fixed for this connection. Refused identity can
                # never succeed on its next request; do not wait for a body or keep its slot.
                if self.transport == 'proxy':
                    e.close = True
                raise
            settings = dict(settings, origin=request.origin)
            request.refusal_reason = 'site'
            status = await self.route(request, writer, settings, login)
            return status is not None and status >= 0 and await request.discard()
        except web.HTTPError as e:
            status = e.status
            if not e.close and not await request.discard():
                e.close = True
            if request.origin:
                settings = dict(settings, origin=request.origin)
            body_options = {'head_only': request.method == 'HEAD', 'body': e.body} if e.body is not None else {}
            await self.refuse(writer, e.status, close=e.close, settings=settings, headers=e.headers, **body_options)
            return not e.close
        except FacadeFailed as e:
            status = e.status
            body = {'ok': False, 'code': e.code}
            if isinstance(e.message, str) and e.message:
                body['message'] = e.message
            await self.answer(writer, settings, body, e.status)
            return await request.discard()
        finally:
            if status == 403:
                # Only fixed route names go into refusal logs. A refused target can contain arbitrary data.
                method = request.method if request.method in ('GET', 'POST', 'HEAD') else '-'
                path = request.path if request.path in REFUSAL_PATHS else '-'
                log.info('ui: %s %s 403 client=%s reason=%s', method, path, request.client_class, request.refusal_reason)
            else:
                log.info('ui: %s %s %s', request.method, _safe_access_log_path(request.path),
                         status if status is not None else '-')

    def known_machine(self, client, settings):
        if client is None:
            return None
        ip = str(client)
        settings = settings or {}
        if client.is_loopback or ip in (settings.get('self_addresses') or ()):
            return 'this machine'
        return peer_addresses(settings).get(ip) or self.started_addresses.get(ip)

    async def identity(self, request, settings) -> str:
        proxy = self.transport == 'proxy'
        node = None
        if proxy:
            if request.proxy is None:
                raise web.HTTPError(403)
            client, authority = request.proxy
            request.origin = self.proxy_origin(settings, authority)
        else:
            client = forwarded_client(request)
            request.origin = settings['origin']
        if proxy and any(k.startswith(('tailscale-', 'x-forwarded-')) for k in request.headers):
            request.client_class = client_class(self.known_machine(client, settings))
            self.proxy_refused(client, 'forwarded header')
            raise web.HTTPError(403)
        if client is None:
            raise web.HTTPError(403)
        nonce = request.header(web.VIEWER_PROBE_HEADER, '')
        probe_target = '/browser' if self.instance == instances.MAIN else '/'
        if (proxy and not client.is_loopback and request.origin is not None and request.method == 'GET'
                and request.target == probe_target and not request.has_body
                and request.header('host', '').lower() == origin_host(request.origin)
                and web.VIEWER_PROBE_NONCE.fullmatch(nonce) and await current_self_address(client)):
            request.client_class = 'dev'
            refusal = self.refused(client, 'this machine')
            refusal.headers = ((web.VIEWER_PROBE_HEADER, nonce + ':' + self.instance.name),)
            raise refusal
        whose = self.known_machine(client, settings)
        request.client_class = client_class(whose)
        if whose:
            refusal = self.refused(client, whose)
            host = request.header('host', '') if proxy else (request.header('x-forwarded-host') or request.header('host', ''))
            if (whose == 'this machine' and self.instance == instances.MAIN and request.path == '/browser'
                    and request.origin is not None and host.lower() == origin_host(request.origin)
                    and self.viewer_navigation(request, settings)):
                refusal.body = SELF_VIEWER_NOTICE
            raise refusal
        if proxy:
            node = await self.whois_node(str(client))
            request.client_class = whois_client_class(node, settings['owner_login'])
            login = node['login'] if node else None
        else:
            login = request.header('tailscale-user-login')
        if not login or login != settings['owner_login']:
            if proxy:
                self.proxy_refused(client, 'not the owner')
            raise web.HTTPError(403)
        if proxy:
            host = (request.header('host') or '').lower()
            if request.origin is None or host != origin_host(request.origin):
                self.proxy_refused(client, 'unknown authority' if request.origin is None else 'host differs from authority')
                raise web.HTTPError(403)
        else:
            host = (request.header('x-forwarded-host') or request.header('host') or '').lower()
            if host != origin_host(settings['origin']) or request.origin not in origins(settings):
                raise web.HTTPError(403)
        # Never the owner merely because the address is none of those above (VIEWER2-2): a current whois names the node.
        if not proxy:
            node = await self.whois_node(str(client))
            request.client_class = whois_client_class(node, settings['owner_login'])
        if node is None:
            raise web.HTTPError(403)
        whose = kit_machine(node)
        if whose or node['tags'] or node['login'] != login:
            refusal = self.refused(client, whose or node['name'], why='a tagged node or not the owner\'s' if not whose
                                   else None)
            if (whose == om_core.DEV_HOST and self.instance == instances.MAIN and request.path == '/browser'
                    and self.viewer_navigation(request, settings) and await current_self_address(client)):
                refusal.body = SELF_VIEWER_NOTICE
            raise refusal
        if self.instance == instances.MAIN:
            config = getattr(getattr(self.facade, 'ctl', None), 'config', None)
            fold = getattr(config, 'fold', None)
            if fold is not None:
                source = str(client)
                addresses = node.get('addresses', ())
                request.from_fold = source == fold.address or (source in addresses and fold.address in addresses)
        return login

    def refused(self, client, whose, why=None):
        """The 403 for a request from a node never served, logged once per address; all of loopback (127.0.0.0/8, ::1)
        is one, so the set stays small."""
        key = 'loopback' if client.is_loopback else str(client)
        if key not in self.refused_from and len(self.refused_from) < 64:
            self.refused_from.add(key)
            log.warning('ui: refused a request that came from %s (%s): %s', whose, key,
                        why or 'no agent on the kit\'s machines is the owner')
        return web.HTTPError(403)

    def check_origin(self, request):
        if request.header('origin') != request.origin:
            raise web.HTTPError(403)

    def session(self, request, login, *, csrf: bool):
        s = self.sessions.find(request, login, request.origin)
        if s is None:
            raise forbidden(request, 'session')
        if csrf and not web.csrf_ok(request, s):
            raise forbidden(request, 'csrf')
        site = request.header('sec-fetch-site')
        if site is not None and site not in ('same-origin', 'none'):
            raise web.HTTPError(403)
        # Do not write session state as part of admitting a CSV transfer.
        self.sessions.touch(s, used=True, defer=request.path == '/api/pm/import')
        return s

    @staticmethod
    def may_start_session(request, settings) -> bool:
        """Permit direct and same-origin navigation, top-level documents from other sites, and allowed same-site frames.

        Telegram's in-app browser can omit Sec-Fetch-User. Document and navigate metadata identify its top-level
        request independently. Images, cross-site frames and subresource requests cannot start sessions.
        Browsers without Sec-Fetch-Site keep their existing behavior.
        """
        site, dest = request.header('sec-fetch-site'), request.header('sec-fetch-dest')
        if site is None or site in ('none', 'same-origin'):
            return True
        if dest == 'document' and request.header('sec-fetch-mode') == 'navigate':
            return True
        return (site == 'same-site' and dest == 'iframe' and bool(settings.get('frame_ancestors'))
                and urllib.parse.urlsplit(request.origin).hostname not in names(settings))

    def viewer_navigation(self, request, settings):
        return (request.method in ('GET', 'HEAD') and not request.has_body and not request.wants_upgrade()
                and request.header('origin', request.origin) == request.origin
                and self.may_start_session(request, settings))

    async def route(self, request, writer, settings, login):
        path, method = request.path, request.method
        if self.instance == instances.MAIN and path in MAIN_LEGACY_REDIRECTS:
            self.only(request, 'GET', 'HEAD')
            if not self.may_start_session(request, settings):
                raise web.HTTPError(403)
            return await self.redirect(request, writer, settings, MAIN_LEGACY_REDIRECTS[path])
        if self.instance == instances.MAIN and (card_names_match := CARD_NAMES_PATH.fullmatch(path)):
            self.only(request, 'GET', 'HEAD')
            can_start = self.may_start_session(request, settings)
            if request.header('sec-fetch-site') == 'cross-site' and not can_start:
                raise web.HTTPError(403)
            if self.sessions.find(request, login, request.origin) is None and not can_start:
                raise web.HTTPError(403)
            from om_orca_maintenance import read_drain_list
            drain_data = read_drain_list(card_names_match.group(1))
            if drain_data is None:
                raise web.HTTPError(404)
            body = render_drain_list_html(drain_data).encode('utf-8')
            headers = [
                (key, value.replace("style-src 'self'", "style-src 'self' " + _DRAIN_LIST_STYLE_HASH)
                 if key == 'Content-Security-Policy' else value)
                for key, value in web.security_headers(settings)
            ] + [('Content-Type', 'text/html; charset=utf-8')]
            await web.send(writer, 200, headers, body, head_only=method == 'HEAD')
            return 200
        page = MAIN_ROUTES.get(path) if self.instance == instances.MAIN else None
        if page is None:
            page = PAGES.get(path)
        if page is None and self.instance == instances.MAIN:
            page = RENOVATION_ROUTES.get(path) or releases_steps_page(path)
            if page is None and is_agents_path(path):
                page = AGENTS_PAGE
            prefix = '/previews/'
            if page is None and path.startswith(prefix) and SLUG.fullmatch(path[len(prefix):]):
                page = PREVIEWS_PAGE
        if page is None:
            page = renovation_detail_page(path)
        if page is not None:
            self.only(request, 'GET', 'HEAD')
            if request.from_fold and path in FOLD_VIEWER_PATHS:
                raise web.HTTPError(403, body=SELF_VIEWER_NOTICE if self.viewer_navigation(request, settings) else None)
            return await self.page(request, writer, settings, login, page)
        if path.startswith('/static/'):
            self.only(request, 'GET', 'HEAD')
            found = self.assets.static(path)
            if found is None:
                raise web.HTTPError(404)
            data, kind = found
            headers = web.security_headers(settings, cache='private, max-age=31536000, immutable') + [('Content-Type', kind)]
            rel = path[len(self.assets.prefix):]
            compressed = self.assets.gzipped.get(rel)
            if compressed is not None:
                headers.append(('Vary', 'Accept-Encoding'))
                if encoding_quality(request.header('accept-encoding', ''), 'gzip'):
                    data = compressed
                    headers.append(('Content-Encoding', 'gzip'))
            await web.send(writer, 200, headers, data, head_only=method == 'HEAD')
            return 200
        if path.startswith('/ws/'):
            if method != 'GET' or not request.wants_upgrade():
                raise web.HTTPError(400)
            self.check_origin(request)
            session = self.session(request, login, csrf=False)
            request.ui_session = session
            request.viewer_socket = None
            request.phone_latency_presence = None
            session.connections += 1
            try:
                if path == '/ws/vnc':
                    handle = self.ws_vnc(request, writer, settings)
                elif path == '/ws/events':
                    handle = self.ws_events(request, writer, settings)
                elif path == '/ws/presence':
                    handle = self.ws_presence(request, writer, settings)
                elif path == '/ws/phone':
                    handle = ws_phone(self, request, writer, settings, session)
                else:
                    raise web.HTTPError(404, close=True)
                return await self.run_viewer_socket(request, handle)
            finally:
                if request.phone_latency_presence is not None:
                    hub, token = request.phone_latency_presence
                    hub.remove_presence(token)
                session.connections -= 1
        if path.startswith('/files/download/'):
            self.only(request, 'GET', 'HEAD')
            self.session(request, login, csrf=False)
            return await self.download(request, writer, settings)
        if path == '/api/om/comms/stream':
            self.only(request, 'GET')
            session = self.session(request, login, csrf=False)
            request.ui_session = session
            session.connections += 1
            try:
                return await self.api_om_comms_stream(request, writer, settings)
            finally:
                session.connections -= 1
        if path.startswith('/api/'):
            if method != 'GET':
                self.check_origin(request)
            request.ui_session = self.session(request, login, csrf=True)
            handler = API.get((method, path))
            if handler is None:
                raise web.HTTPError(404 if not any(p == path for _, p in API) else 405)
            if path == '/api/phone' and request.from_fold:
                doc = await request.json(limit=20 * 1024)
                if doc.get('phone') == FOLD and (doc.get('action') == 'frame' or
                                                (doc.get('action') == 'profile' and doc.get('profile') == 'sharp')):
                    raise web.HTTPError(403)
            return await handler(self, request, writer, settings)
        if method in ('GET', 'HEAD') and request.header('sec-fetch-dest') in (None, 'document'):
            if self.instance == instances.MAIN and self.may_start_session(request, settings):
                if path.startswith('/phone/'):
                    return await self.redirect(request, writer, settings, '/phone')
            # The owner opened a page that does not exist: the one frame says so (#526). Calls stay plain 404s.
            return await self.not_found(request, writer, settings, login)
        raise web.HTTPError(404)

    @staticmethod
    def only(request, *methods):
        if request.method not in methods:
            raise web.HTTPError(405)

    @staticmethod
    async def redirect(request, writer, settings, location):
        await web.send(writer, 303, web.security_headers(settings) + [('Location', location)],
                       head_only=request.method == 'HEAD')
        return 303

    async def page(self, request, writer, settings, login, name):
        can_start = self.may_start_session(request, settings)
        if request.header('sec-fetch-site') == 'cross-site' and not can_start:
            raise web.HTTPError(403)
        headers = web.security_headers(settings)
        headers.append(('Content-Type', 'text/html; charset=utf-8'))
        s = self.sessions.find(request, login, request.origin)
        if s is None:
            if not can_start:
                raise web.HTTPError(403)
            created = self.sessions.create(login, request.origin)
            if created is None:
                log.warning('ui: a page was refused: all %d sessions are in use '
                            '(each was seen recently or has an open viewer connection)', self.sessions.limit)
                raise forbidden(request, 'session')
            value, s = created
            headers.append(web.set_cookie(value, name=self.cookie_name))
        else:
            self.sessions.touch(s)
        body = self.assets.page(name, s.csrf, login, instance=self.instance)
        if request.from_fold and name in (DASHBOARD_PAGE, BROWSER_PAGE, PHONE_PAGE):
            head = b'</head>'
            body = body.replace(head, FOLD_VIEWER_META.encode() + head, 1)
        await web.send(writer, 200, headers, body, head_only=request.method == 'HEAD')
        return 200

    async def not_found(self, request, writer, settings, login):
        """An unknown page in the shared template, without starting a session."""
        if request.header('sec-fetch-site') == 'cross-site':
            raise web.HTTPError(404)
        headers = web.security_headers(settings) + [('Content-Type', 'text/html; charset=utf-8')]
        body = self.assets.page(NOT_FOUND_PAGE, '', login, instance=self.instance,
                                missing=request.path)
        await web.send(writer, 404, headers, body, head_only=request.method == 'HEAD')
        return 404

    async def answer(self, writer, settings, doc, status=200, *, head_only=False):
        await web.send(writer, status, web.security_headers(settings) + [('Content-Type', 'application/json')],
                       web.json_body(doc), head_only=head_only)
        return status

    async def ask(self, name, *args, status=409):
        """One facade call; a failure becomes FacadeFailed, logged by type and code only."""
        try:
            return await getattr(self.facade, name)(*args)
        except Exception as e:
            code = error_code(e)
            log.warning('ui: %s failed (%s: %s)', name, type(e).__name__, code)
            raise FacadeFailed(code, status) from None

    # ----- status and control -----

    async def status_doc(self):
        # Sample in order across HTTP/actions/events. The monotonic sample survives a UI-process
        # restart on this boot and lets the viewer reject responses delivered out of order.
        async with self._status_lock:
            status = scrub(await self.ask('status', status=502))
            try:
                control = bool(await self.ask('owner_has_control', status=502))
            except FacadeFailed as e:           # status stays readable even when control cannot be asked
                control, status['control_error'] = False, e.code
            doc = {'status': status, 'owner_has_control': control, 'status_sample': time.monotonic()}
            controller = status.get('control')
            mode = controller.get('mode') if isinstance(controller, dict) else None
            if mode in ('agents', 'owner', 'stopped') and not status.get('control_error'):
                stopped = mode == 'stopped'
                pause = status.get('pause') if isinstance(status.get('pause'), dict) else {}
                pause_summary = pause.get('summary') if stopped and isinstance(pause.get('summary'), str) else None
                doc['stop_control'] = {
                    'available': not stopped or not controller.get('resuming'),
                    'stopped': stopped,
                    **({'summary': pause_summary} if pause_summary else {}),
                    **({'owner_paused': pause['owner_paused']} if stopped and type(pause.get('owner_paused')) is bool else {}),
                }
            return doc

    async def api_status(self, request, writer, settings):
        return await self.answer(writer, settings, {'ok': True, **await self.status_doc()})

    def _previews_reader_for(self):
        reader = getattr(self, '_previews_reader', None)
        want_storage = (
            previews.MONITOR_STORAGE_PATH
            if (previews.LOCAL_REG == previews.om_core.LOCAL_REG
                or previews.MONITOR_STORAGE_PATH != previews.DEFAULT_MONITOR_STORAGE_PATH)
            else previews.LOCAL_REG / 'monitor-storage.json'
        )
        if (reader is None or reader.root != previews.LOCAL_REG
                or reader.storage_path != want_storage):
            reader = previews.LocalPreviewsReader(previews.LOCAL_REG, storage_path=want_storage)
            self._previews_reader = reader
        return reader

    async def api_previews(self, request, writer, settings):
        if self.instance != instances.MAIN:
            raise web.HTTPError(404)
        if request.has_body:
            raise web.HTTPError(400)
        return await self.answer(writer, settings, {'ok': True, **self._previews_reader_for().read()})

    def _om_published(self):
        from om_work import projection
        return projection.read_published(OM_PROJECTION_PATH)

    async def api_system(self, request, writer, settings):
        """On-request snapshot of local machine, tailnet, om.json, monitor findings and preview registry (#791)."""
        if self.instance != instances.MAIN or self.system_view is None:
            raise web.HTTPError(404)
        if request.has_body:
            raise web.HTTPError(400)
        if request.header('origin') is not None:
            self.check_origin(request)
        machine_only = request.target == '/api/system?view=machine'
        if not machine_only and urllib.parse.urlsplit(request.target).query:
            raise web.HTTPError(400)
        doc = await self.system_view.snapshot(
            read_previews=lambda: self._previews_reader_for().read(), machine_only=machine_only,
        )
        body = web.json_body(doc)
        headers = web.security_headers(settings) + [('Content-Type', 'application/json')]
        await web.send(writer, 200, headers, body)
        return 200

    def _trigger_om_refresh(self):
        from om_work import projection
        projection.request_refresh(OM_REFRESH_REQUEST_PATH)

    async def api_om(self, request, writer, settings):
        if request.target == '/api/om?view=answers':
            if request.has_body:
                raise web.HTTPError(400)
            if request.header('origin') is not None:
                self.check_origin(request)
            return await self._om_answers(request, writer, settings)

        published = self._om_published()
        if published is not None:
            if request.query.get('fresh') == ['1']:
                self._trigger_om_refresh()
            expired = published['expired']
            if request.target in OM_TAB_TARGETS and not request.has_body:
                tab_name = OM_TAB_TARGETS[request.target]
                tab = (published.get('tabs') or {}).get(tab_name)
                if isinstance(tab, dict):
                    return await self.om_display(request, writer, settings, 'tab', tab,
                                                 view=tab_name, expired=expired)
            view = request.query.get('view')
            if view in (['board'], ['now']):
                board = published.get(view[0])
                if isinstance(board, dict):
                    return await self.om_display(request, writer, settings, 'board', board,
                                                 view=view[0], expired=expired)
            text = published.get('text')
            if isinstance(text, str) and len(text) <= 1024 * 1024 + 100:
                board = published.get('board')
                if isinstance(board, dict):
                    board = await self._filter_read_posts(board)
                body = web.json_body({'ok': True, 'text': text,
                                      'board': board if isinstance(board, dict) else None})
                headers = web.security_headers(settings) + [('Content-Type', 'application/json')]
                return await self._om_reply(request, writer, headers, body, view='status', expired=expired)

        if request.target in OM_TAB_TARGETS and not request.has_body:
            tab = await self.ask('om_tab', OM_TAB_TARGETS[request.target], status=503)
            return await self.om_display(request, writer, settings, 'tab', tab)
        view = request.query.get('view')
        if view in (['board'], ['now']):
            board = (await self.ask('om_now', status=503) if view == ['now']
                     else await self.ask('om_board', request.query.get('fresh') != ['1'], status=503))
            return await self.om_display(request, writer, settings, 'board', board)

        async def read_board():
            try:
                return await self.ask('om_board', status=503)
            except FacadeFailed:
                return None  # The generated status text also serves when the board is unavailable.

        doc, board = await asyncio.gather(self.ask('om_status', status=503), read_board())
        if not isinstance(doc, dict) or not isinstance(doc.get('text'), str) or len(doc['text']) > 1024 * 1024 + 100:
            raise web.HTTPError(503)
        if isinstance(board, dict):
            board = await self._filter_read_posts(board)
        return await self.answer(writer, settings, {'ok': True, 'text': doc['text'],
                                                    'board': board if isinstance(board, dict) else None})

    async def _om_answers(self, request, writer, settings):
        try:
            answers = await self.ask('om_answers', status=503)
            status = 200
        except FacadeFailed:
            answers = {'answers': [], 'coverage': 'unavailable', 'omitted_answers': 0, 'reason': 'socket'}
            status = 503

        # The published board supplies freshness context for the live answer observation.
        published = self._om_published()
        snapshot = 'unavailable'
        if published is not None and isinstance(published.get('board'), dict):
            snapshot = 'stale' if published['stale'] else 'fresh'
        state = answers['coverage']
        if state == 'complete' and (snapshot != 'fresh' or answers['omitted_answers']):
            state = 'partial'
        doc = {'ok': status == 200, 'answers': answers, 'snapshot': snapshot, 'state': state}
        headers = web.security_headers(settings, cache='private, no-store') + [
            ('Content-Type', 'application/json'), ('Pragma', 'no-cache'),
        ]
        body = web.json_body(doc)
        if self.sessions.socket_end_reason(request.ui_session) is not None:
            raise forbidden(request, 'session')
        await web.send(writer, status, headers, body)
        return status

    def _next_evidence_obs_ns(self) -> int:
        """Return a strictly increasing nanosecond observation stamp for issued preview proofs (#854)."""
        obs = max(time.time_ns(), self._evidence_last_obs_ns + 1)
        self._evidence_last_obs_ns = obs
        return obs

    @staticmethod
    def _receipt_obs_ns(row: dict) -> int:
        obs = row.get('observed_ns')
        if type(obs) is int and obs >= 0:
            return obs
        at = row.get('at')
        return at * 1_000_000_000 if type(at) is int and at >= 0 else 0

    def _load_evidence_receipts(self):
        """Restore bounded private evidence read receipts from controller state (#854)."""
        if self._evidence_read_state is None:
            return
        try:
            info = self._evidence_read_state.lstat()
        except FileNotFoundError:
            self._evidence_read_stat = None
            return
        except OSError:
            log.warning('ui: evidence read receipt state unavailable')
            return
        if not web._private_file(info):
            log.warning('ui: evidence read receipt state is not private; ignoring')
            return
        try:
            doc = web.read_json(self._evidence_read_state, limit=EVIDENCE_READ_FILE_LIMIT)
            records = doc.get('receipts') if isinstance(doc, dict) and doc.get('version') == 1 else None
            if not isinstance(records, dict) or len(records) > EVIDENCE_READ_LIMIT:
                raise ValueError('invalid receipt store')
            restored: collections.OrderedDict[str, dict] = collections.OrderedDict()
            for key, row in records.items():
                if not isinstance(key, str) or not SHA256.fullmatch(key) or not isinstance(row, dict):
                    raise ValueError('invalid receipt entry')
                file_sha = row.get('file_sha256')
                post_rev = row.get('post_rev')
                at = row.get('at')
                obs = row.get('observed_ns')
                if (not isinstance(file_sha, str) or not SHA256.fullmatch(file_sha)
                        or (post_rev is not None and (not isinstance(post_rev, str) or not SHA256.fullmatch(post_rev)))
                        or type(at) is not int or at < 0
                        or (obs is not None and (type(obs) is not int or obs < 0))):
                    raise ValueError('invalid receipt metadata')
                entry = {'file_sha256': file_sha, 'post_rev': post_rev, 'at': at}
                if obs is not None:
                    entry['observed_ns'] = obs
                restored[key] = entry
        except (OSError, ValueError, RecursionError):
            log.warning('ui: evidence read receipt state unreadable; ignoring')
            return
        self._evidence_read_receipts = restored
        self._evidence_read_stat = (info.st_ino, info.st_size, info.st_mtime_ns)
        if restored:
            max_obs = max(self._receipt_obs_ns(row) for row in restored.values())
            if max_obs > self._evidence_last_obs_ns:
                self._evidence_last_obs_ns = max_obs

    def _sync_evidence_receipts(self):
        """Reload persisted receipts if another transport in this controller updated the state file."""
        if self._evidence_read_state is None:
            return
        try:
            info = self._evidence_read_state.lstat()
            sig = (info.st_ino, info.st_size, info.st_mtime_ns)
        except FileNotFoundError:
            if self._evidence_read_stat is not None:
                self._evidence_read_stat = None
                self._evidence_read_receipts.clear()
                self._invalidate_om_validators()
            return
        except OSError:
            return
        if sig != self._evidence_read_stat:
            self._load_evidence_receipts()
            self._invalidate_om_validators()

    def _save_evidence_receipts(self) -> bool:
        """Atomically persist bounded private evidence read receipts (#854)."""
        if self._evidence_read_state is None:
            return True
        try:
            web._write_private_json(self._evidence_read_state, {
                'version': 1,
                'receipts': dict(self._evidence_read_receipts),
            })
            info = self._evidence_read_state.lstat()
            self._evidence_read_stat = (info.st_ino, info.st_size, info.st_mtime_ns)
            return True
        except OSError:
            log.warning('ui: could not write private evidence read receipt state')
            return False

    def _invalidate_om_validators(self):
        for key in self._om_gzip_validators:
            self._om_gzip_validators[key] = None

    async def _current_evidence_post_rev(self, path_hash: str) -> str | None:
        """Observe the current board post revision for an evidence path at preview time (#854)."""
        published = self._om_published()
        if isinstance(published, dict):
            for key in ('board', 'now'):
                board = published.get(key)
                if isinstance(board, dict):
                    rev = _extract_board_post_revs(board).get(path_hash)
                    if rev is not None:
                        return rev
            return None
        fn = getattr(self.facade, 'om_board', None)
        if callable(fn):
            try:
                board = await fn(True)
            except Exception:
                board = None
            if isinstance(board, dict):
                return _extract_board_post_revs(board).get(path_hash)
        return None

    async def _filter_read_posts(self, display: dict) -> dict:
        posts = list(_iter_board_posts(display))
        if not posts:
            return display
        self._sync_evidence_receipts()
        if not self._evidence_read_receipts:
            return display

        candidates: dict[str, tuple[str, ...]] = {}
        for post in posts:
            href = post.get('href')
            if not isinstance(href, str):
                continue
            parsed = parse_files_evidence_path(href.split('?', 1)[0].split('#', 1)[0])
            if parsed is None:
                continue
            path_hash = _evidence_path_hash(parsed)
            if path_hash in self._evidence_read_receipts and path_hash not in candidates:
                candidates[path_hash] = parsed

        if not candidates:
            return display

        current_hashes: dict[str, str | None] = {}
        for path_hash, rel_parts in candidates.items():
            current_hashes[path_hash] = await asyncio.to_thread(om_evidence.evidence_file_sha256, rel_parts)

        def keep(post):
            if not isinstance(post, dict):
                return True
            href = post.get('href')
            if not isinstance(href, str):
                return True
            parsed = parse_files_evidence_path(href.split('?', 1)[0].split('#', 1)[0])
            if parsed is None:
                return True
            path_hash = _evidence_path_hash(parsed)
            receipt = self._evidence_read_receipts.get(path_hash)
            if receipt is None:
                return True
            if not receipt.get('post_rev') or _evidence_post_revision(post, parsed) != receipt['post_rev']:
                return True
            cur_sha = current_hashes.get(path_hash)
            if cur_sha is None or cur_sha != receipt['file_sha256']:
                return True
            return False

        out = None
        inbox = display.get('inbox')
        if isinstance(inbox, dict) and isinstance(inbox.get('posts'), list):
            filtered = [p for p in inbox['posts'] if keep(p)]
            if len(filtered) != len(inbox['posts']):
                out = dict(display)
                out['inbox'] = dict(inbox, posts=filtered)
        build_list = display.get('build')
        if isinstance(build_list, list) and build_list and isinstance(build_list[0], dict):
            needs = build_list[0].get('needs_you')
            if isinstance(needs, dict) and isinstance(needs.get('posts'), list):
                filtered = [p for p in needs['posts'] if keep(p)]
                if len(filtered) != len(needs['posts']):
                    if out is None:
                        out = dict(display)
                    new_build = list(build_list)
                    new_build[0] = dict(build_list[0], needs_you=dict(needs, posts=filtered))
                    out['build'] = new_build
        return out if out is not None else display

    async def om_display(self, request, writer, settings, name, display, *, view=None, expired=False):
        if name == 'board' and isinstance(display, dict):
            display = await self._filter_read_posts(display)
        body = web.json_body({'ok': True, name: display})
        headers = web.security_headers(settings) + [('Content-Type', 'application/json'), ('Vary', 'Accept-Encoding')]
        gzip_digest = None
        # The fixed target selects a projection. Headers, query text, session values and request body never populate it.
        if ((request.target in OM_BOARD_TARGETS or request.target in OM_TAB_TARGETS) and not request.has_body
                and accepts_gzip(request.header('accept-encoding', ''))):
            digest = None
            gzip_header = ('Content-Encoding', 'gzip')
            if not expired and view in self._om_gzip_validators:
                digest = hashlib.sha256(body).digest()
                tag = request.header('if-none-match', '').strip()
                # These exact resident JSON bytes already passed the scan and were encoded as gzip.
                if self._om_gzip_validators[view] == (digest, tag):
                    return await self._om_not_modified(writer, headers + [gzip_header, ('ETag', tag)])
            if om_display_gzip_safe(display, body):
                body = gzip.compress(body, compresslevel=6, mtime=0)
                headers.append(gzip_header)
                gzip_digest = digest
        return await self._om_reply(request, writer, headers, body, view=view, expired=expired,
                                    gzip_digest=gzip_digest)

    @staticmethod
    async def _om_not_modified(writer, headers):
        writer.write(web.head_bytes(304, headers, None))
        await writer.drain()
        return 304

    async def _om_reply(self, request, writer, headers, body, *, view, expired, gzip_digest=None):
        if view is not None:
            # Hash the selected response after applying age, Usage deadlines and content coding.
            digest = hashlib.sha256(body).hexdigest()[:32]
            etag = f'"{view}-{digest}"'
            headers.append(('ETag', etag))
            if gzip_digest is not None:
                self._om_gzip_validators[view] = (gzip_digest, etag)
            if not expired and request.header('if-none-match', '').strip() == etag:
                return await self._om_not_modified(writer, headers)
        await web.send(writer, 200, headers, body)
        return 200

    def _comms_hub_for(self):
        hub = getattr(self, '_comms_hub', None)
        if hub is None or hub.path != OM_COMMS_PATH or hub.roster_path != OM_ROSTER_PATH:
            hub = _CommsStreamHub(OM_COMMS_PATH, OM_ROSTER_PATH)
            self._comms_hub = hub
        return hub

    def _link_latency_hub_for(self):
        hub = getattr(self, '_link_latency_hub', None)
        if hub is None or hub.socket_path != OM_LINK_LATENCY_SOCKET:
            if hub is not None:
                hub.close()
            hub = _LinkLatencyHub(OM_LINK_LATENCY_SOCKET)
            self._link_latency_hub = hub
        return hub

    def _close_hubs(self):
        hub = getattr(self, '_link_latency_hub', None)
        if hub is not None:
            hub.close()
            self._link_latency_hub = None

    async def _api_link_latency_stream(self, request, writer, settings):
        """Authenticated SSE stream for live link latency (System & Phone viewers only)."""
        headers = web.security_headers(settings, cache='no-store') + [
            ('Content-Type', 'text/event-stream; charset=utf-8'),
            ('X-Accel-Buffering', 'no'),
        ]
        writer.write(web.head_bytes(200, headers, None, close=True))
        await writer.drain()

        hub = self._link_latency_hub_for()
        queue = hub.subscribe()
        session = getattr(request, 'ui_session', None)
        try:
            cached = hub.latest_snapshot()
            if cached is not None:
                writer.write(_sse_event('latency_snapshot', cached))
                await writer.drain()
            while True:
                if session is not None and session.removed.is_set():
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=OM_COMMS_KEEPALIVE_S)
                except TimeoutError:
                    writer.write(b': keepalive\n\n')
                    await writer.drain()
                    continue
                if item is None:
                    break
                ev_name, payload = item
                writer.write(_sse_event(ev_name, payload))
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            hub.unsubscribe(queue)
        return -1

    async def api_om_comms_stream(self, request, writer, settings):
        """Authenticated SSE stream for /om Agents live comms (zero subprocesses, zero idle work).

        It opens with one `roster` event (the live Orca dispatches) and sends another whenever the roster changes;
        every other event is one message from the comms ring.
        When `?scope=links` is requested on the main instance, it instead streams live link latency
        without activating or exposing the comms/roster stream.
        """
        scope_vals = request.query.get('scope')
        if scope_vals is not None:
            if self.instance != instances.MAIN:
                raise web.HTTPError(404)
            if scope_vals != ['links'] or set(request.query) != {'scope'}:
                raise web.HTTPError(400)
            return await self._api_link_latency_stream(request, writer, settings)
        from om_work import live_feed as comms

        raw_limit = (request.query.get('limit') or ['30'])[0]
        try:
            limit = max(0, min(comms.RING_MAX, int(raw_limit)))
        except ValueError:
            limit = 30
        raw_last = (request.header('last-event-id') or '').strip()
        last_id = int(raw_last) if raw_last.isdigit() else None

        headers = web.security_headers(settings, cache='no-store') + [
            ('Content-Type', 'text/event-stream; charset=utf-8'),
            ('X-Accel-Buffering', 'no'),
        ]
        writer.write(web.head_bytes(200, headers, None, close=True))
        await writer.drain()

        hub = self._comms_hub_for()
        queue = hub.subscribe()
        now_wall = time.time()
        sent_seq = last_id if last_id is not None else -1
        try:
            roster = comms.read_roster(hub.roster_path)
            if roster is not None:
                writer.write(_roster_event(roster))
            if last_id is not None:
                initial = comms.read_events(hub.path, after_seq=last_id)
                for ev in initial:
                    ts_ep = comms.parse_ts_epoch(ev.get('ts'))
                    is_replay = True if ts_ep is None else (now_wall - ts_ep) > 5.0
                    out = dict(ev, replay=is_replay)
                    writer.write(f"id: {out['seq']}\ndata: {json.dumps(out, separators=(',', ':'), sort_keys=True)}\n\n".encode('utf-8'))
                    sent_seq = max(sent_seq, int(out['seq']))
            else:
                initial = comms.read_events(hub.path, limit=limit)
                for ev in initial:
                    out = dict(ev, replay=True)
                    writer.write(f"id: {out['seq']}\ndata: {json.dumps(out, separators=(',', ':'), sort_keys=True)}\n\n".encode('utf-8'))
                    sent_seq = max(sent_seq, int(out['seq']))
            await writer.drain()

            session = getattr(request, 'ui_session', None)
            while True:
                if session is not None and session.removed.is_set():
                    break
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=OM_COMMS_KEEPALIVE_S)
                except TimeoutError:
                    writer.write(b': keepalive\n\n')
                    await writer.drain()
                    continue
                if ev is None:
                    break
                if isinstance(ev, tuple):
                    writer.write(_roster_event(ev[1]))
                    await writer.drain()
                    continue
                seq = int(ev.get('seq', 0))
                if seq <= sent_seq:
                    continue
                sent_seq = seq
                out = dict(ev, replay=False)
                writer.write(f"id: {seq}\ndata: {json.dumps(out, separators=(',', ':'), sort_keys=True)}\n\n".encode('utf-8'))
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            hub.unsubscribe(queue)
        return -1

    async def api_client_error(self, request, writer, settings):
        """The viewer's report of a startup error (#334), behind the session, CSRF, Origin and Sec-Fetch-Site checks every
        /api/ call has: exactly {message, file, line, column}; the message at most 300 characters, the file a same-origin
        path. Logged without query strings or control characters, at most 5 a minute per session and 30 in all."""
        doc = await request.json(limit=1024)
        if not isinstance(doc, dict) or set(doc) != CLIENT_ERROR_FIELDS:
            raise web.HTTPError(400)
        message, file, line, column = (doc[k] for k in ('message', 'file', 'line', 'column'))
        if type(message) is not str or len(message) > CLIENT_ERROR_MESSAGE or type(file) is not str \
                or not CLIENT_ERROR_FILE.fullmatch(file) \
                or any(type(v) is not int or not 0 <= v <= 10 ** 7 for v in (line, column)):
            raise web.HTTPError(400)
        now = CLOCK()
        for key in list(self.client_errors):
            times = self.client_errors[key]
            while times and now - times[0] >= CLIENT_ERROR_WINDOW:
                times.popleft()
            if not times:
                del self.client_errors[key]
        while self.client_errors_all and now - self.client_errors_all[0] >= CLIENT_ERROR_WINDOW:
            self.client_errors_all.popleft()
        mine = self.client_errors.setdefault(request.ui_session, collections.deque())
        if len(mine) >= CLIENT_ERROR_PER_SESSION or len(self.client_errors_all) >= CLIENT_ERROR_TOTAL:
            window = int(now // CLIENT_ERROR_WINDOW)
            if self.client_errors_dropped != window:
                self.client_errors_dropped = window
                log.warning('ui: client errors dropped (over %d a minute for a page or %d in all)',
                            CLIENT_ERROR_PER_SESSION, CLIENT_ERROR_TOTAL)
            if not mine:
                del self.client_errors[request.ui_session]
            return await self.answer(writer, settings, {'ok': False, 'code': 'rate_limited'}, status=429)
        mine.append(now)
        self.client_errors_all.append(now)
        text = ' '.join(_CONTROL.sub(' ', _QUERY.sub('', message)).split())[:CLIENT_ERROR_MESSAGE]
        log.warning('ui: client error %s:%d:%d %s', file, line, column, text)
        return await self.answer(writer, settings, {'ok': True})

    async def api_control(self, request, writer, settings):
        action = request.path.rsplit('/', 1)[-1]
        if action == 'takeover':
            doc = await request.json(limit=4096) if request.has_body else {}
            if set(doc) - {'confirm'} or ('confirm' in doc and type(doc['confirm']) is not bool):
                raise web.HTTPError(400)
            result = await self.ask('takeover', True) if doc.get('confirm') else await self.ask('takeover')
        elif action == 'request':
            doc = await request.json(limit=4096)
            if set(doc) != {'request_id', 'answer'} or not isinstance(doc.get('request_id'), str) \
                    or not REQUEST_ID.fullmatch(doc['request_id']) or doc.get('answer') not in ('let', 'not_now', 'later'):
                raise web.HTTPError(400)
            result = await self.ask('answer_request', doc['request_id'], doc['answer'])
        elif action in ('hold', 'unhold'):
            await request.discard()
            result = await self.ask('hold_control', action == 'hold')
        else:
            await request.discard()
            result = await self.ask({'takeover': 'takeover', 'resume': 'resume', 'stop': 'stop_agents'}[action])
        log.info('ui: control %s', action)
        return await self.answer(writer, settings, {'ok': True, 'result': scrub(result), **await self.status_doc()})

    # ----- authentication waits -----

    async def api_auth_waits(self, request, writer, settings):
        return await self.answer(writer, settings, {'ok': True, 'waits': scrub(await self.ask('auth_waits', status=502))})

    async def api_auth_submit(self, request, writer, settings):
        doc = await request.json(limit=4096)
        request_id, value = doc.get('request_id'), doc.get('value')
        if (set(doc) != {'request_id', 'value'} or not isinstance(request_id, str) or not REQUEST_ID.match(request_id)
                or not isinstance(value, str) or not value or len(value) > MAX_AUTH_INPUT):
            raise web.HTTPError(400)
        try:
            result = await self.ask('submit_auth_input', request_id, value)
        finally:
            value = doc = None
        log.info('ui: auth input submitted for one wait')
        return await self.answer(writer, settings, {'ok': True, 'result': scrub(result)})

    # ----- files -----

    def free_bytes(self):
        try:
            st = os.statvfs(self.downloads)
            return st.f_bavail * st.f_frsize
        except OSError:
            return None

    async def api_files(self, request, writer, settings):
        rows = scrub(await self.ask('downloads', status=502))
        return await self.answer(writer, settings, {'ok': True, 'downloads': rows, 'free_bytes': self.free_bytes(),
                                                    'folder': str(self.downloads)})

    def _evidence_handle(self, raw_path: str) -> str:
        handle = hmac.new(self._evidence_key, os.fsencode(raw_path), hashlib.sha256).hexdigest()[:32]
        self._evidence_handles[handle] = raw_path
        self._evidence_handles.move_to_end(handle)
        while len(self._evidence_handles) > EVIDENCE_HANDLE_LIMIT:
            self._evidence_handles.popitem(last=False)
        return handle

    def _evidence_folder_id(self, raw_folder: tuple[str, ...]) -> str:
        payload = b'dir\0' + b'\0'.join(os.fsencode(part) for part in raw_folder)
        return hmac.new(self._evidence_key, payload, hashlib.sha256).hexdigest()[:32]

    @staticmethod
    def _evidence_display(raw_path: str):
        parts = om_evidence.label_parts(raw_path)
        return parts, parts[-1], om_evidence.label('/'.join(parts))

    @staticmethod
    def _evidence_group_raw_parts(group_name: str) -> tuple[str, ...]:
        if group_name == 'reports':
            return ('reports',)
        if group_name == 'evidence':
            return ('evidence',)
        if group_name.startswith('evidence/'):
            return ('evidence', group_name[len('evidence/'):])
        return tuple(part for part in pathlib.PurePosixPath(group_name).parts if part not in ('', '.'))

    async def api_evidence(self, request, writer, settings):
        """Read-only redacted listing of ~/evidence and OS reports, newest first."""
        if request.has_body or set(request.query) - {'limit'}:
            raise web.HTTPError(400)
        limit = EVIDENCE_DEFAULT_LIMIT
        if 'limit' in request.query:
            raw = request.query['limit']
            if len(raw) != 1 or not EVIDENCE_LIMIT.fullmatch(raw[0]):
                raise web.HTTPError(400)
            limit = int(raw[0])
            if not 1 <= limit <= EVIDENCE_MAX_LIMIT:
                raise web.HTTPError(400)
        try:
            found = await asyncio.to_thread(om_evidence.list_files, limit, include_tree=True)
        except OSError as e:
            log.warning('ui: evidence list failed (%s)', type(e).__name__)
            return await self.answer(writer, settings, {'ok': False, 'code': 'unavailable'}, 503)
        raw_folders = found.get('folders') or {}
        timestamps = sorted(
            {row['mtime_ns'] for row in found['files'] if 'mtime_ns' in row}
            | {meta['newest_ns'] for meta in raw_folders.values() if 'newest_ns' in meta},
            reverse=True,
        )
        rank_of = {ts: idx for idx, ts in enumerate(timestamps)}
        files = []
        for idx, row in enumerate(found['files']):
            raw_path = row['path']
            rel_parts = row.get('rel_parts')
            try:
                if rel_parts:
                    parts = [om_evidence.label(part) for part in rel_parts]
                    name = parts[-1]
                    joined = om_evidence.label('/'.join(parts))
                    folder_ids = [self._evidence_folder_id(rel_parts[:depth]) for depth in range(1, len(rel_parts))]
                else:
                    parts, name, joined = self._evidence_display(raw_path)
                    folder_ids = []
            except ValueError:
                continue
            files.append({
                'id': self._evidence_handle(raw_path),
                'name': name,
                'label': joined,
                'parts': parts,
                'folder_ids': folder_ids,
                'size': row['size'],
                'kind': row['kind'],
                'bookmark': bool(rel_parts and rel_parts[0] == 'evidence' and list(rel_parts) == parts
                                 and all(not re.search(r'[\ud800-\udfff]', part) for part in parts)),
                'modified_ms': row['mtime_ns'] // 1_000_000 if 'mtime_ns' in row else None,
                'recency': rank_of[row['mtime_ns']] if 'mtime_ns' in row else idx,
            })
        folders = {}
        for prefix, meta in raw_folders.items():
            fid = self._evidence_folder_id(prefix)
            folders[fid] = {
                'total': meta['total'],
                'folders': meta.get('folders'),
                'modified_ms': meta['newest_ns'] // 1_000_000 if 'newest_ns' in meta else None,
                'recency': rank_of[meta['newest_ns']] if 'newest_ns' in meta else 0,
            }
        groups = []
        for group in found['groups']:
            raw_g_parts = self._evidence_group_raw_parts(group['name'])
            g_parts = [om_evidence.label(part) for part in raw_g_parts]
            g_label = om_evidence.label('/'.join(g_parts))
            groups.append({
                'id': self._evidence_folder_id(raw_g_parts) if raw_g_parts else '',
                'name': g_label,
                'parts': g_parts,
                'total': group['total'],
                'shown': group['shown'],
            })
        return await self.answer(writer, settings, {
            'ok': True,
            'files': files,
            'folders': folders,
            'groups': groups,
            'total': found['total'],
            'shown': len(files),
            'truncated': found['truncated'],
            'unreadable': len(found['errors']),
            'summary': om_evidence.summary(found),
        })

    async def api_evidence_file(self, request, writer, settings):
        """Read-only redacted text preview of one evidence or report file, by opaque handle or ~/evidence path."""
        if request.has_body:
            raise web.HTTPError(400)
        # Reserve request order before resolving a path or reading the board and file.
        observed_ns = self._next_evidence_obs_ns()
        qkeys = set(request.query)
        rel_parts = None
        if qkeys == {'id'} and len(request.query['id']) == 1:
            handle = request.query['id'][0]
            if not EVIDENCE_ID.fullmatch(handle):
                raise web.HTTPError(400)
            raw_path = self._evidence_handles.get(handle)
            if raw_path is None:
                return await self.answer(writer, settings, {'ok': False, 'code': 'not_found'}, 404)
        elif qkeys == {'path'} and len(request.query['path']) == 1:
            rel_parts = parse_evidence_query_path(request.query['path'][0])
            if rel_parts is None:
                raise web.HTTPError(400)
            try:
                resolved = await asyncio.to_thread(om_evidence.resolve_evidence_path, rel_parts)
            except om_evidence.EvidenceError as e:
                code = e.code if e.code in EVIDENCE_ERROR_STATUS else 'not_allowed'
                status = EVIDENCE_ERROR_STATUS.get(code, 404)
                log.info('ui: evidence file refused (%s)', code)
                return await self.answer(writer, settings, {'ok': False, 'code': code}, status)
            raw_path = str(resolved)
            handle = None
        else:
            raise web.HTTPError(400)
        ev_rel_parts = rel_parts
        if ev_rel_parts is None:
            evidence_root = pathlib.Path(os.path.abspath(om_evidence.roots()[0]))
            try:
                candidate_parts = pathlib.Path(os.path.abspath(raw_path)).relative_to(evidence_root).parts
            except ValueError:
                candidate_parts = ()
            if candidate_parts:
                ev_rel_parts = candidate_parts
        post_rev = None
        if ev_rel_parts:
            path_hash = _evidence_path_hash(ev_rel_parts)
            post_rev = await self._current_evidence_post_rev(path_hash)
        try:
            text, file_size, file_sha256 = await asyncio.to_thread(om_evidence.read_file_with_meta, raw_path)
            parts, name, joined = self._evidence_display(raw_path)
        except FileNotFoundError:
            log.info('ui: evidence file refused (not_found)')
            return await self.answer(writer, settings, {'ok': False, 'code': 'not_found'}, 404)
        except OSError as e:
            code, status = ('not_allowed', 404) if e.errno == errno.ELOOP else ('unreadable', 409)
            log.info('ui: evidence file refused (%s)', code)
            return await self.answer(writer, settings, {'ok': False, 'code': code}, status)
        except om_evidence.EvidenceError as e:
            code = e.code if e.code in EVIDENCE_ERROR_STATUS else 'unreadable'
            status = EVIDENCE_ERROR_STATUS.get(code, 409)
            log.info('ui: evidence file refused (%s)', code)
            return await self.answer(writer, settings, {'ok': False, 'code': code}, status)
        except ValueError:
            log.info('ui: evidence file refused (unreadable)')
            return await self.answer(writer, settings, {'ok': False, 'code': 'unreadable'}, 409)
        if handle is None:
            handle = self._evidence_handle(raw_path)
        payload = {
            'ok': True,
            'id': handle,
            'name': name,
            'label': joined,
            'parts': parts,
            'text': text,
            'truncated': text.endswith('\n[Display truncated]\n'),
        }
        if post_rev is not None:
            read_proof = os.urandom(16).hex()
            self._evidence_open_proofs[read_proof] = (path_hash, file_sha256, post_rev, observed_ns)
            self._evidence_open_proofs.move_to_end(read_proof)
            while len(self._evidence_open_proofs) > EVIDENCE_READ_LIMIT:
                self._evidence_open_proofs.popitem(last=False)
            payload['read_proof'] = read_proof
        if rel_parts is not None:
            full_rel = ('evidence', *rel_parts)
            payload['folder_ids'] = [
                self._evidence_folder_id(full_rel[:depth]) for depth in range(1, len(full_rel))
            ]
            payload['size'] = file_size
        return await self.answer(writer, settings, payload)

    async def api_evidence_read(self, request, writer, settings):
        """Persist a bounded read receipt bound to an opaque preview open proof (#854)."""
        doc = await request.json(limit=4096)
        if not isinstance(doc, dict) or set(doc) != {'proof'}:
            raise web.HTTPError(400)
        proof = doc.get('proof')
        if not isinstance(proof, str) or not EVIDENCE_ID.fullmatch(proof):
            raise web.HTTPError(400)
        opened = self._evidence_open_proofs.get(proof)
        if opened is None:
            return await self.answer(writer, settings, {'ok': False, 'code': 'not_found'}, 404)
        path_hash, file_sha256, post_rev, observed_ns = opened
        self._sync_evidence_receipts()
        existing = self._evidence_read_receipts.get(path_hash)
        if existing is not None:
            existing_obs = self._receipt_obs_ns(existing)
            if observed_ns < existing_obs:
                return await self.answer(writer, settings, {'ok': True})
            if (observed_ns == existing_obs
                    and existing.get('file_sha256') == file_sha256
                    and existing.get('post_rev') == post_rev):
                return await self.answer(writer, settings, {'ok': True})
        previous = collections.OrderedDict(self._evidence_read_receipts)
        self._evidence_read_receipts[path_hash] = {
            'file_sha256': file_sha256,
            'post_rev': post_rev,
            'at': int(time.time()),
            'observed_ns': observed_ns,
        }
        self._evidence_read_receipts.move_to_end(path_hash)
        while len(self._evidence_read_receipts) > EVIDENCE_READ_LIMIT:
            self._evidence_read_receipts.popitem(last=False)
        if not self._save_evidence_receipts():
            self._evidence_read_receipts = previous
            return await self.answer(writer, settings, {'ok': False, 'code': 'unavailable'}, 503)
        self._invalidate_om_validators()
        return await self.answer(writer, settings, {'ok': True})

    async def download(self, request, writer, settings):
        try:
            name = urllib.parse.unquote(request.path[len('/files/download/'):], errors='strict')
        except UnicodeDecodeError:
            raise web.HTTPError(404) from None
        if not plain_name(name):
            raise web.HTTPError(404)
        path = await self.ask('download_path', name, status=502)
        if path is None or os.path.normpath(os.fspath(path)) != os.path.normpath(self.downloads / name):
            raise web.HTTPError(404)
        try:
            folder = os.open(self.downloads, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            raise web.HTTPError(404) from None
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=folder)
        except OSError:
            raise web.HTTPError(404) from None
        finally:
            os.close(folder)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or not upload_visible(fd):
                raise web.HTTPError(404)
            return await self.stream_download(request, writer, settings, name, st.st_size,
                                              functools.partial(os.lseek, fd), functools.partial(os.read, fd))
        finally:
            os.close(fd)

    async def stream_download(self, request, writer, settings, name, size, seek, read):
        start, end, status = 0, size - 1, 200
        wanted = request.header('range')
        if wanted:
            parsed = byte_range(wanted, size)
            if parsed is None:
                raise web.HTTPError(416)
            if parsed != 'ignore':
                start, end, status = parsed[0], parsed[1], 206
        length = max(0, end - start + 1)
        headers = web.security_headers(settings, csp="default-src 'none'; sandbox") + [
            ('Content-Type', 'application/octet-stream'),
            ('Content-Disposition', web.content_disposition(name)), ('Accept-Ranges', 'bytes')]
        if status == 206:
            headers.append(('Content-Range', 'bytes ' + str(start) + '-' + str(end) + '/' + str(size)))
        writer.write(web.head_bytes(status, headers, length))
        if request.method == 'HEAD':
            await writer.drain()
            return status
        seek(start, os.SEEK_SET)
        left = length
        while left:
            data = read(min(web.CHUNK, left))
            if not data:
                break                       # the file shrank: the length promised cannot be kept
            writer.write(data)
            left -= len(data)
            await writer.drain()
        if left:
            log.warning('ui: download ended short')
            return -1
        log.info('ui: download sent (%d bytes)', length)
        return status

    async def api_upload(self, request, writer, settings):
        raw = request.header('x-om-filename') or ''
        if not raw:
            raise web.HTTPError(400)
        try:
            name = upload_name(urllib.parse.unquote(raw, errors='strict'))
        except UnicodeDecodeError:
            raise web.HTTPError(400) from None
        expected = request.length
        free = self.free_bytes()
        if expected is not None and free is not None and expected > free:
            await self.answer(writer, settings, {'ok': False, 'complete': False, 'code': 'no_space',
                                                 'expected': expected, 'free_bytes': free}, 507)
            return -1                           # the body was not read: close the connection
        received = 0
        cut = False

        async def body():
            nonlocal received, cut
            try:
                async for chunk in request.chunks():
                    received += len(chunk)
                    yield chunk
            except web.BodyIncomplete:
                cut = True
                raise

        try:
            final = await self.facade.accept_upload(name, body(), expected)
        except Exception as e:
            if cut or isinstance(e, web.BodyIncomplete):
                # The controller kept nothing (it answers `partial`); the viewer is gone or broke the framing, so
                # there is nobody to answer.
                log.warning('ui: upload interrupted after %d of %s bytes (%s)', received, expected, error_code(e))
                return -1
            log.warning('ui: upload not completed (%s: %s) after %d bytes', type(e).__name__, error_code(e), received)
            await self.answer(writer, settings, {'ok': False, 'complete': False, 'code': error_code(e),
                                                 'received': received, 'expected': expected,
                                                 'free_bytes': self.free_bytes()}, 409)
            return -1
        if not request.consumed or (expected is not None and received != expected):
            log.warning('ui: upload incomplete: %d of %s bytes', received, expected)
            await self.answer(writer, settings, {'ok': False, 'complete': False, 'code': 'partial',
                                                 'received': received, 'expected': expected}, 409)
            return -1
        log.info('ui: upload complete (%d bytes)', received)
        answer = {'ok': True, 'complete': True, 'name': os.path.basename(os.fspath(final)),
                  'size': received, 'free_bytes': self.free_bytes()}
        return await self.answer(writer, settings, answer)

    # ----- Password Manager -----

    async def api_pm_tree(self, request, writer, settings):
        tree = await self.ask('pm_tree', status=502)
        body = web.json_body({'ok': True, 'tree': pm_tree_view(tree)})
        headers = web.security_headers(settings) + [('Content-Type', 'application/json'), ('Vary', 'Accept-Encoding')]
        # Keep gzip local to this fixed metadata read. No query or body is used to select or populate its fields.
        if request.target == '/api/pm/tree' and not request.has_body \
                and accepts_gzip(request.header('accept-encoding', '')):
            body = gzip.compress(body, compresslevel=6, mtime=0)
            headers.append(('Content-Encoding', 'gzip'))
        await web.send(writer, 200, headers, body)
        return 200

    async def api_pm_reveal(self, request, writer, settings):
        doc = await request.json(limit=4096)
        account, field = doc.get('account'), doc.get('field')
        if set(doc) != {'account', 'field'} or not isinstance(account, str) or len(account) > 600 \
                or field not in FIELDS_REVEALED:
            raise web.HTTPError(400)
        got = await self.ask('pm_get', account, field)
        value = got.get('value') if isinstance(got, dict) else got
        if not isinstance(value, str):
            return await self.answer(writer, settings, {'ok': False, 'code': 'failed'}, 502)
        log.info('ui: pm reveal %s', field)
        return await self.answer(writer, settings, {'ok': True, 'field': field, 'value': value})

    async def api_pm_write(self, request, writer, settings):
        doc = await request.json()
        try:
            checked = pm_request(doc)
        except ValueError:
            raise web.HTTPError(400) from None
        finally:
            doc = None
        action = checked.get('action')
        try:
            result = await self.ask('pm_write', checked)
        finally:
            checked = None
        log.info('ui: pm write %s', action)
        return await self.answer(writer, settings, {'ok': True, 'result': pm_scrub(result)})

    # ----- the Passwords page (PES #149 R18): every one an /api/ call through route(), answered no-store -----

    async def api_pm_search(self, request, writer, settings):
        """Search as the owner types: a POST, so the query (which may match a note) is never in a URL or a log."""
        doc = await request.json(limit=4096)
        query = doc.get('query')
        if set(doc) != {'query'} or not isinstance(query, str) or not 1 <= len(query) <= MAX_QUERY or '\x00' in query:
            raise web.HTTPError(400)
        found = await self.ask('pm_search', query)
        query = doc = None
        return await self.answer(writer, settings, {'ok': True, **pm_search_view(found)})

    async def api_pm_value(self, request, writer, settings):
        """Copy and Reveal: one value (the Default, a history entry, the note or the TOTP seed) for one account, by its
        id or folder. One of the answers that carry a value; never logged with it."""
        doc = await request.json(limit=4096)
        account, field, entry = doc.get('account'), doc.get('field'), doc.get('entry')
        if not set(doc) <= {'account', 'field', 'entry'} or not {'account', 'field'} <= set(doc) \
                or not account_ref(account) or field not in VALUE_FIELDS \
                or ('entry' in doc and (field != 'PASSWORD' or not isinstance(entry, str) or not ENTRY_ID.match(entry))):
            raise web.HTTPError(400)
        got = await self.ask('pm_value', account, field, entry)
        value = got.get('value') if isinstance(got, dict) else None
        if not isinstance(value, str):
            return await self.answer(writer, settings, {'ok': False, 'code': 'failed'}, 502)
        log.info('ui: pm value %s%s', field, ' of an entry' if entry else '')
        shown = {'ok': True, 'field': field, 'value': value, 'entry': got.get('entry') if token(got.get('entry')) else None,
                 'default': got.get('default') if isinstance(got.get('default'), bool) else None}
        value = got = None
        return await self.answer(writer, settings, shown)

    async def api_pm_code(self, request, writer, settings):
        """The panel's live TOTP code (#530): {account} -> {code, remaining, period}, computed by the controller from
        the stored seed, which never reaches this server. A code is a value: never logged."""
        doc = await request.json(limit=1024)
        account = doc.get('account')
        if set(doc) != {'account'} or not account_ref(account):
            raise web.HTTPError(400)
        got = await self.ask('pm_code', account)
        if not isinstance(got, dict) or set(got) != {'code', 'remaining', 'period'}:
            got = None                       # any other shape is failed, below
        code = got.get('code') if isinstance(got, dict) else None
        remaining, period = (got.get('remaining'), got.get('period')) if isinstance(got, dict) else (None, None)
        got = None
        # The controller's contract, exactly: six digits, period 30, 1 to 30 seconds left; anything else is failed.
        if not isinstance(code, str) or not re.fullmatch(r'[0-9]{6}', code) or type(period) is not int \
                or period != 30 or type(remaining) is not int or not 1 <= remaining <= 30:
            return await self.answer(writer, settings, {'ok': False, 'code': 'failed'}, 502)
        log.info('ui: pm code')
        shown = {'ok': True, 'code': code, 'remaining': remaining, 'period': period}
        code = None
        return await self.answer(writer, settings, shown)

    async def api_pm_pending(self, request, writer, settings):
        """The status area's count of pending Default proposals (every page polls it)."""
        doc = await self.ask('pm_pending', status=502)
        count = doc.get('proposals') if isinstance(doc, dict) else None
        if type(count) is not int:
            return await self.answer(writer, settings, {'ok': False, 'code': 'failed'}, 502)
        return await self.answer(writer, settings, {'ok': True, 'proposals': count})

    async def api_pm_audit(self, request, writer, settings):
        doc = await request.json(limit=1024)
        if not set(doc) <= {'account', 'limit'} or ('account' in doc and not account_ref(doc['account'])) \
                or ('limit' in doc and (type(doc['limit']) is not int or not 1 <= doc['limit'] <= 1000)):
            raise web.HTTPError(400)
        found = await self.ask('pm_audit', doc.get('account'), doc.get('limit'))
        return await self.answer(writer, settings, {'ok': True, **pm_scrub(found if isinstance(found, dict) else {})})

    async def api_pm_removed(self, request, writer, settings):
        found = await self.ask('pm_removed', status=502)
        return await self.answer(writer, settings, {'ok': True, **pm_scrub(found if isinstance(found, dict) else {})})

    async def api_pm_sync(self, request, writer, settings):
        doc = await request.json(limit=1024)
        if set(doc) != {'account', 'action'} or not account_ref(doc['account']) or doc['action'] not in SYNC_ACTIONS:
            raise web.HTTPError(400)
        result = await self.ask('pm_sync', doc['account'], doc['action'])
        log.info('ui: pm sync %s', doc['action'])
        return await self.answer(writer, settings, {'ok': True, 'result': pm_scrub(result)})

    async def api_pm_sync_bulk(self, request, writer, settings):
        """R7 from the multi-select: one result per account, a refusal of one never stopping the others."""
        doc = await request.json(limit=16 * 1024)
        accounts = doc.get('accounts')
        if set(doc) != {'accounts', 'action'} or doc['action'] not in SYNC_ACTIONS \
                or doc['action'] in om_pm_api.SEED_ACTIONS or not isinstance(accounts, list) \
                or not 1 <= len(accounts) <= MAX_BULK or not all(isinstance(a, str) and ACCOUNT_ID.match(a) for a in accounts) \
                or len(set(accounts)) != len(accounts):
            raise web.HTTPError(400)
        result = await self.ask('pm_sync_bulk', accounts, doc['action'])
        log.info('ui: pm sync %s for %d accounts', doc['action'], len(accounts))
        return await self.answer(writer, settings, {'ok': True, **pm_scrub(result if isinstance(result, dict) else {})})

    async def api_pm_import(self, request, writer, settings):
        """CSV import (R3): the file is this request's body, streamed to the controller, which holds it in memory only
        (never a file: not in the downloads folder, not anywhere) up to om_pm_api.MAX_CSV bytes and passes it to the
        broker. X-OM-Import is preview or apply; apply names the previewed file's sha256 in X-OM-Preview-SHA256."""
        mode, digest = request.header('x-om-import'), request.header('x-om-preview-sha256')
        kind = (request.header('content-type') or '').split(';')[0].strip().lower()
        if mode not in ('preview', 'apply') or (mode == 'apply') != (digest is not None) \
                or (digest is not None and not SHA256.match(digest)) \
                or kind not in ('application/octet-stream', 'text/csv', 'text/plain', ''):
            raise web.HTTPError(400)
        expected = request.length
        if expected is not None and expected > om_pm_api.MAX_CSV:
            await self.answer(writer, settings, {'ok': False, 'code': 'too_large'}, 413)
            return -1                           # the body was not read: close the connection
        received = 0

        async def body():
            nonlocal received
            async for chunk in request.chunks():
                received += len(chunk)
                yield chunk

        try:
            result = await self.ask('pm_import', mode, body(), digest)
        except FacadeFailed as e:
            # The body may be partly unread (too_large stops reading at the limit): the connection closes.
            await self.answer(writer, settings, {'ok': False, 'code': e.code}, 413 if e.code == 'too_large' else e.status)
            return -1
        log.info('ui: pm import %s (%d bytes)', mode, received)
        return await self.answer(writer, settings, {'ok': True, 'result': pm_scrub(result)})

    async def api_pm_proposal(self, request, writer, settings):
        """A pending Default proposal's card: the proposal without its binding, and its old and new passwords in
        plaintext, labelled (R4, R13, R18). Answered no-store; the values are never logged."""
        doc = await request.json(limit=1024)
        if set(doc) != {'proposal'} or not isinstance(doc['proposal'], str) or not PROPOSAL_ID.match(doc['proposal']):
            raise web.HTTPError(400)
        card = await self.ask('pm_proposal_card', doc['proposal'])
        card = card if isinstance(card, dict) else {}
        shown = {'ok': True, 'proposal': pm_scrub(card.get('proposal') if isinstance(card.get('proposal'), dict) else {})}
        for side in ('old', 'new'):
            item = card.get(side)
            shown[side] = ({'entry': item['entry'], 'value': item['value']}
                           if isinstance(item, dict) and token(item.get('entry')) and isinstance(item.get('value'), str)
                           else None)
        log.info('ui: pm proposal card read')
        card = None
        return await self.answer(writer, settings, shown)

    async def api_pm_confirm(self, request, writer, settings):
        """The owner's Confirm or Decline of a Default proposal (channel ui): only this authenticated session's /api/
        call, with what the card showed; the controller adds the binding."""
        doc = await request.json(limit=1024)
        new = doc.get('new_entry')
        if set(doc) != {'proposal', 'decision', 'account', 'old_entry', 'new_entry'} \
                or not isinstance(doc['proposal'], str) or not PROPOSAL_ID.match(doc['proposal']) \
                or doc['decision'] not in ('confirm', 'decline') \
                or not isinstance(doc['account'], str) or not ACCOUNT_ID.match(doc['account']) \
                or not isinstance(doc['old_entry'], str) or not ENTRY_ID.match(doc['old_entry']) \
                or not (new is None or (isinstance(new, str) and ENTRY_ID.match(new))):
            raise web.HTTPError(400)
        result = await self.ask('pm_confirm', doc['proposal'], doc['decision'],
                                {k: doc[k] for k in ('account', 'old_entry', 'new_entry')})
        log.info('ui: pm proposal %s', 'confirmed' if doc['decision'] == 'confirm' else 'declined')
        return await self.answer(writer, settings, {'ok': True, 'result': pm_scrub(result)})

    # ----- the viewer's Password Manager panel -----

    async def api_pm_offers(self, request, writer, settings):
        doc = await self.ask('pm_offers', status=502)
        return await self.answer(writer, settings, {'ok': True, **scrub(doc if isinstance(doc, dict) else {})})

    async def api_pm_offer_save(self, request, writer, settings):
        doc = await request.json(limit=4096)
        keys = set(doc) - {'offer_id', 'default'}
        new = doc.get('new')
        if 'default' in doc and (doc['default'] is not True or keys != {'account', 'expected_version'}):
            raise web.HTTPError(400)            # Save as Default: an explicit true, only with Update (R18)
        if keys == {'account', 'expected_version'}:
            valid = token(doc['account']) and type(doc['expected_version']) is int
        else:
            valid = keys == {'new'} and isinstance(new, dict) and set(new) == {'path', 'label'} \
                and all(isinstance(new[k], str) and 0 < len(new[k]) <= 256 for k in new)
        if not valid or not token(doc.get('offer_id')):
            raise web.HTTPError(400)
        result = await self.ask('pm_offer_save', doc)
        log.info('ui: pm offer saved (%s)', ('update as default' if doc.get('default') else 'update') if 'account' in keys
                 else 'new')
        return await self.answer(writer, settings, {'ok': True, 'result': scrub(result)})

    async def api_pm_offer_dismiss(self, request, writer, settings):
        doc = await request.json(limit=1024)
        if set(doc) != {'offer_id'} or not token(doc['offer_id']):
            raise web.HTTPError(400)
        await self.ask('pm_offer_dismiss', doc['offer_id'])
        log.info('ui: pm offer dismissed')
        return await self.answer(writer, settings, {'ok': True})

    async def api_fill_tabs(self, request, writer, settings):
        return await self.answer(writer, settings, {'ok': True, 'tabs': scrub(await self.ask('fill_tabs', status=502))})

    # ----- private-host certificate exceptions (PES #149 R12 c) -----

    async def api_pm_cert_tabs(self, request, writer, settings):
        """The panel's certificate offer: the tabs that show a certificate warning, with host, leaf digest and the
        accounts a private host belongs to. Metadata only."""
        found = await self.ask('cert_tabs', status=502)
        return await self.answer(writer, settings, {'ok': True, **pm_scrub(found if isinstance(found, dict) else {})})

    async def api_pm_cert_accept(self, request, writer, settings):
        """Accept this certificate {tab, account}: the controller reads the warning again, records the exception as
        owner_ui and applies it through the broker's one-host policy window."""
        doc = await request.json(limit=1024)
        if set(doc) != {'tab', 'account'} or not token(doc['tab']) or not isinstance(doc['account'], str) \
                or not ACCOUNT_ID.match(doc['account']):
            raise web.HTTPError(400)
        result = await self.ask('cert_accept', doc['tab'], doc['account'])
        log.info('ui: certificate accept done')
        return await self.answer(writer, settings, {'ok': True, 'result': pm_scrub(result)})

    async def api_pm_cert_list(self, request, writer, settings):
        """Certificate exceptions of both partitions, from the facade; metadata only, under the same API checks."""
        doc = await self.ask('pm_cert_list', status=502)
        return await self.answer(writer, settings, {'ok': True, **pm_scrub(doc)})

    async def api_pm_cert_revoke(self, request, writer, settings):
        """Revoke {account, host}: every exception of that host on that account."""
        doc = await request.json(limit=1024)
        if set(doc) != {'account', 'host'} or not isinstance(doc['account'], str) \
                or not ACCOUNT_ID.fullmatch(doc['account']) or not isinstance(doc['host'], str) \
                or not CERT_HOST.match(doc['host']):
            raise web.HTTPError(400)
        result = await self.ask('pm_cert_revoke', doc['account'], doc['host'])
        log.info('ui: certificate revoke done')
        return await self.answer(writer, settings, {'ok': True, 'result': pm_scrub(result)})

    async def api_fill_accounts(self, request, writer, settings):
        doc = await request.json(limit=1024)
        if set(doc) != {'tab'} or not token(doc['tab']):
            raise web.HTTPError(400)
        return await self.answer(writer, settings, {'ok': True, **scrub(await self.ask('fill_accounts', doc['tab']))})

    async def api_fill(self, request, writer, settings):
        doc = await request.json(limit=1024)
        if set(doc) != {'tab', 'account_id', 'epoch', 'document'} or not all(token(doc[k]) for k in ('tab', 'account_id', 'document')) \
                or type(doc['epoch']) is not int or doc['epoch'] < 0:
            raise web.HTTPError(400)
        result = await self.ask('fill_login', doc['tab'], doc['account_id'], doc['epoch'], doc['document'])
        log.info('ui: fill done')
        return await self.answer(writer, settings, {'ok': True, 'result': scrub(result)})

    # ----- WebSockets -----

    async def run_viewer_socket(self, request, handle):
        session = request.ui_session
        handler = asyncio.create_task(handle)
        deadline = asyncio.create_task(self.sessions.wait_for_socket_end(session))
        try:
            done, _ = await asyncio.wait((handler, deadline), return_when=asyncio.FIRST_COMPLETED)
            reason = deadline.result() if deadline in done else self.sessions.socket_end_reason(session)
            if reason is None:
                return handler.result()
            handler.cancel()
            ws = request.viewer_socket
            if ws is None:
                raise forbidden(request, 'session', close=True)
            log.info('ui: %s ended (%s)', request.path, reason)
            await ws.close_session(reason)
            return -1
        finally:
            deadline.cancel()
            if not handler.cancelling():
                handler.cancel()
            await asyncio.gather(handler, deadline, return_exceptions=True)

    async def upgrade(self, request, writer, settings, *, max_message=rfb.MAX_CLIENT_MESSAGE):
        session = request.ui_session
        if self.sessions.socket_end_reason(session) is not None:
            raise forbidden(request, 'session', close=True)
        if request.from_fold and request.path == '/ws/phone':
            # ws_phone has validated the view and bound its selected stream to this session.
            # It enters relay and calls upgrade without yielding since that selection.
            view = self.facade.ctl.owner_phone_view
            if view.selections[request.query['view'][0]][1] == FOLD:
                raise web.HTTPError(403)
        try:
            response, _ = om_ws.server_handshake(request.raw_head)
        except om_ws.HandshakeError as e:
            raise web.HTTPError(e.status if e.status in web.REASONS else 400, close=True) from None
        ws = ViewerSocket(request.reader, writer, max_message, self.sessions, session)
        request.viewer_socket = ws
        extra = ''.join(name + ': ' + value + '\r\n' for name, value in web.hsts_headers(settings)).encode('ascii')
        writer.write(response[:-2] + extra + b'\r\n')
        await writer.drain()
        if request.path == '/ws/phone' and self.instance == instances.MAIN:
            hub = self._link_latency_hub_for()
            request.phone_latency_presence = hub, hub.add_presence()
        return ws

    async def ws_vnc(self, request, writer, settings):
        ws = await self.upgrade(request, writer, settings)
        log.info('ui: viewer connected')
        counts = await rfb.relay(ws, self.facade.owner_has_control, self.connect_vnc, resize=self.instance == instances.MAIN,
                                 admit=lambda activity: ws.admit(activity))
        log.info('ui: viewer ended (%s; input forwarded %d, dropped %d, key releases after control %d)',
                 counts['ended'], counts['input_forwarded'], counts['input_dropped'], counts['released_after_control'])
        return -1

    async def ws_events(self, request, writer, settings):
        ws = await self.upgrade(request, writer, settings)
        # Capture the subscription cursor before sampling the initial status.
        events = self.facade.subscribe()
        if inspect.isawaitable(events):
            events = await events

        async def push(kind):
            await ws.send(json.dumps({'type': kind, **await self.status_doc(),
                                      'waits': scrub(await self.facade.auth_waits())}, separators=(',', ':')))

        async def forward():
            await push('status')
            async for event in events:
                kind = event.get('type') if isinstance(event, dict) else None
                await push(kind if isinstance(kind, str) and WORD.match(kind) else 'changed')

        async def listen():
            while await ws.recv() is not None:   # the page sends nothing; this notices it leaving
                pass

        async def unsubscribe():
            close = getattr(events, 'aclose', None)
            if close is not None:
                try:
                    await close()
                except Exception:
                    pass

        tasks = [asyncio.ensure_future(forward()), asyncio.ensure_future(listen())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            try:
                await release_viewer_workers(tasks, unsubscribe)
            finally:
                if not ws.closed:
                    await ws.close()
        return -1

    async def ws_presence(self, request, writer, settings):
        """One origin/session-checked connection per Browser page. No client-supplied viewer identity or times.
        Reports contain booleans and event words only; first-input acknowledgements wait for takeover. Continue
        receiving blur/close/heartbeat reports while that acknowledgement waits for in-flight input to end."""
        from om_browser_ctl.control import VIEWER_SILENT
        scope = ()
        if 'phone' in request.query:
            names = request.query['phone']
            if self.instance.name != 'main' or set(request.query) != {'phone'} or len(names) != 1 or not names[0]:
                raise web.HTTPError(400)
            if request.from_fold and names == [FOLD]:
                raise web.HTTPError(403)
            scope = (names[0],)
        viewer = await self.ask('viewer_open', *scope)
        ws = None
        workers = []
        tasks = set()
        sending = asyncio.Lock()
        refused = False

        async def publish():
            async for state in self.facade.viewer_updates(*scope):
                async with sending:
                    await ws.send(json.dumps(state, separators=(',', ':')))

        async def report(doc):
            try:
                ws.admit()
                try:
                    result = await self.ask('viewer_report', viewer, doc['event'], doc['visible'], doc['focused'], *scope)
                    answer = {'ok': True, **result}
                    if doc['visible'] and doc['focused']:
                        ws.admit(activity=True)
                except FacadeFailed as e:
                    answer = {'ok': False, 'code': e.code}
                async with sending:
                    await ws.send(json.dumps({'seq': doc['seq'], **answer}, separators=(',', ':')))
                    if answer.get('code') == 'viewer_expired':
                        # Control.tick can expire a handle before this live socket's recv timeout. End it so
                        # the page reconnects through the full identity/origin/session checks with a new handle.
                        await ws.close(om_ws.POLICY, 'viewer expired')
            except (ConnectionError, OSError, om_ws.ProtocolError):
                pass

        async def receive():
            last_seq = -1
            while True:
                raw = await asyncio.wait_for(ws.recv(), VIEWER_SILENT)
                if raw is None:
                    break
                if not isinstance(raw, str) or len(raw) > 512:
                    raise ValueError('presence shape')
                doc = json.loads(raw)
                if not isinstance(doc, dict) or set(doc) != {'seq', 'event', 'visible', 'focused'} \
                        or type(doc['seq']) is not int or not last_seq < doc['seq'] < 2**53 \
                        or doc['event'] not in ('hello', 'heartbeat', 'focus', 'blur', 'visibility', 'activity', 'input',
                                                'input_confirmed', 'cancel_idle', 'pagehide') \
                        or type(doc['visible']) is not bool or type(doc['focused']) is not bool:
                    raise ValueError('presence shape')
                last_seq = doc['seq']
                if doc['event'] == 'pagehide':
                    break
                if len(tasks) >= 8:
                    raise ValueError('presence busy')
                task = asyncio.create_task(report(doc))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
                # Apply this report before reading another already-buffered message, preserving socket order.
                await asyncio.sleep(0)

        try:
            ws = await self.upgrade(request, writer, settings, max_message=512)
            if scope:
                receiver = asyncio.create_task(receive())
                publisher = asyncio.create_task(publish())
                workers.extend((receiver, publisher))
                done, _ = await asyncio.wait(workers, return_when=asyncio.FIRST_COMPLETED)
                if publisher in done and not publisher.cancelled() and (error := publisher.exception()) is not None:
                    log.warning('ui: presence publisher failed (%s)', type(error).__name__)
                if receiver in done:
                    receiver.result()
            else:
                await receive()
        except (ValueError, TimeoutError, om_ws.ProtocolError):
            refused = True
        finally:
            try:
                await release_viewer_workers((*tasks, *workers), lambda: self.ask('viewer_close', viewer, *scope))
            finally:
                if ws is not None and not ws.closed:
                    await ws.close(om_ws.POLICY if refused else om_ws.NORMAL, 'presence ended')
        return -1


def token(value) -> bool:
    return isinstance(value, str) and TOKEN.match(value) is not None


SYNC_ACTIONS = om_pm_api.SYNC_ACTIONS


def account_ref(value) -> bool:
    """An account as the Passwords page names one: its id, or its folder /category/service/account/."""
    if not isinstance(value, str) or len(value) > 200:
        return False
    if ACCOUNT_ID.match(value):
        return True
    parts = value.split('/')
    return len(parts) == 5 and parts[0] == parts[4] == '' and all(om_pm_api.SEGMENT.match(p) for p in parts[1:4])


def byte_range(header, size):
    """(start, end) of a single 'bytes=' range, 'ignore' for a form we do not serve partially, None when
    unsatisfiable."""
    m = re.fullmatch(r'bytes=(\d{0,18})-(\d{0,18})', header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return 'ignore'
    if m.group(1):
        start = int(m.group(1))
        end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
        if m.group(2) and int(m.group(2)) < start:
            return 'ignore'
    else:
        n = int(m.group(2))
        if n == 0:
            return None
        start, end = max(0, size - n), size - 1
    if start >= size:
        return None
    return start, end


# ---------- Password Manager requests ----------

ACCOUNT_CONFIRM = ('remove_account',)
FIELD_CONFIRM = ('remove_field',)


def pm_request(doc):
    """The pm.write request for the facade, from a page's JSON: exactly the fields the action takes
    (om_pm_api.WRITE_FIELDS, the broker's own table: the 4.4 actions and PES #149's add_entry, remove_entry,
    set_default, note and restore), and, for a removal of the account or of a value, the typed confirmation, checked
    here and removed. A label or on_behalf is never the page's to send."""
    if not isinstance(doc, dict):
        raise ValueError('not an object')
    action = doc.get('action')
    if action not in om_pm_api.WRITE_FIELDS or not isinstance(doc.get('account'), str):
        raise ValueError('unknown action')
    required, optional = om_pm_api.WRITE_FIELDS[action]
    allowed = {'action', 'account', 'confirm'} | required | optional
    if action in ACCOUNT_CONFIRM:
        allowed.add('displayed_path')
    if set(doc) - allowed or not required <= set(doc):
        raise ValueError('unexpected fields')
    confirm = doc.get('confirm')
    if action in ACCOUNT_CONFIRM:
        displayed = doc.get('displayed_path')
        if not ACCOUNT_ID.fullmatch(doc['account']):
            raise ValueError('removal targets the selected account id')
        if not isinstance(displayed, str) or not re.fullmatch(r'/(?:[a-z0-9][a-z0-9_-]{0,62}/){3}', displayed) \
                or confirm != displayed:
            raise ValueError('the confirmation is the displayed account path')
    if action in FIELD_CONFIRM and confirm != doc.get('field'):
        raise ValueError('the confirmation is the field name')
    if action not in ACCOUNT_CONFIRM + FIELD_CONFIRM and confirm is not None:
        raise ValueError('no confirmation for this action')
    return {k: v for k, v in doc.items() if k not in ('confirm', 'displayed_path')}


def _roster_event(roster: dict) -> bytes:
    return f"event: roster\ndata: {json.dumps(roster, separators=(',', ':'), sort_keys=True)}\n\n".encode('utf-8')


def _sse_event(name: str, payload: dict) -> bytes:
    return f"event: {name}\ndata: {json.dumps(payload, separators=(',', ':'), sort_keys=True)}\n\n".encode('utf-8')


class _LinkLatencyHub:
    """Subscribes to `om-comms` link-latency.sock ONLY while >=1 System or Phone viewer is active."""

    def __init__(self, socket_path: pathlib.Path, *, reconnect_s: float = 2.0):
        self.socket_path = pathlib.Path(socket_path)
        self.reconnect_s = float(reconnect_s)
        self.clients: set[asyncio.Queue] = set()
        self._presence: set[object] = set()
        self._task: asyncio.Task | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._latest: dict | None = None
        self._closed = False

    @property
    def viewer_count(self) -> int:
        return len(self.clients) + len(self._presence)

    @property
    def active(self) -> bool:
        return self._task is not None and not self._task.done()

    def latest_snapshot(self) -> dict | None:
        return self._latest

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=32)
        self.clients.add(q)
        self._ensure_running()
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.clients.discard(q)
        if self.viewer_count == 0:
            self._stop()

    def add_presence(self) -> object:
        token = object()
        self._presence.add(token)
        self._ensure_running()
        return token

    def remove_presence(self, token: object) -> None:
        self._presence.discard(token)
        if self.viewer_count == 0:
            self._stop()

    def _ensure_running(self) -> None:
        if self._closed or self.viewer_count == 0:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._upstream_loop())

    def _stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
        writer = self._writer
        self._writer = None
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass
        self._latest = None

    def close(self) -> None:
        self._closed = True
        self._presence.clear()
        for q in list(self.clients):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass
        self.clients.clear()
        self._stop()

    def _broadcast(self, ev_name: str, payload: dict) -> None:
        for q in list(self.clients):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait((ev_name, payload))
            except asyncio.QueueFull:
                pass

    @staticmethod
    def _unavailable_snapshot(reason: str) -> dict:
        from om_work import link_latency
        now = round(time.time(), 1)
        return {
            'type': 'snapshot',
            'status': 'unavailable',
            'reason': reason,
            'ts': now,
            'interval_s': link_latency.TICK_INTERVAL_S,
            'warn_ms': link_latency.WARN_MS,
            'max_samples': link_latency.MAX_SAMPLES,
            'links': {
                key: {
                    'key': key,
                    'label': link_latency.PEER_LABELS[key],
                    'name': link_latency.LINK_NAMES[key],
                    'state': 'unavailable',
                    'current_ms': None,
                    'last_ok_ms': None,
                    'last_ok_at': None,
                    'sampled_at': now,
                    'reason': reason,
                    'samples': [],
                    'stats': {'median': None, 'p95': None, 'worst': None, 'lost': 0, 'n': 0},
                }
                for key in link_latency.PEER_ORDER
            },
        }

    def _apply_message(self, doc: dict) -> tuple[str, dict] | None:
        from om_work import link_latency
        msg_type = doc.get('type')
        links = doc.get('links')
        if not isinstance(links, dict):
            return None
        if msg_type == 'snapshot':
            clean_links = {}
            for key in link_latency.PEER_ORDER:
                entry = links.get(key)
                if not isinstance(entry, dict):
                    continue
                samples = [
                    x if (type(x) in (int, float) and x >= 0) else None
                    for x in (entry.get('samples') or ())[-link_latency.MAX_SAMPLES:]
                ]
                clean_links[key] = {
                    'key': key,
                    'label': link_latency.PEER_LABELS[key],
                    'name': link_latency.LINK_NAMES[key],
                    'state': str(entry.get('state') or 'unavailable'),
                    'current_ms': entry.get('current_ms') if type(entry.get('current_ms')) in (int, float) else None,
                    'last_ok_ms': entry.get('last_ok_ms') if type(entry.get('last_ok_ms')) in (int, float) else None,
                    'last_ok_at': entry.get('last_ok_at') if type(entry.get('last_ok_at')) in (int, float) else None,
                    'sampled_at': entry.get('sampled_at') if type(entry.get('sampled_at')) in (int, float) else None,
                    'reason': str(entry.get('reason') or ''),
                    'samples': samples,
                    'stats': link_latency.compute_stats(samples),
                }
            snap = {
                'type': 'snapshot',
                'status': str(doc.get('status') or 'unavailable'),
                'reason': str(doc.get('reason') or ''),
                'ts': doc.get('ts'),
                'interval_s': link_latency.TICK_INTERVAL_S,
                'warn_ms': link_latency.WARN_MS,
                'max_samples': link_latency.MAX_SAMPLES,
                'links': clean_links,
            }
            self._latest = snap
            return ('latency_snapshot', snap)
        if msg_type == 'tick':
            if self._latest is None:
                self._latest = self._unavailable_snapshot('not_sampled')
            self._latest['status'] = str(doc.get('status') or 'unavailable')
            self._latest['reason'] = str(doc.get('reason') or '')
            self._latest['ts'] = doc.get('ts')
            for key in link_latency.PEER_ORDER:
                delta = links.get(key)
                cur = self._latest['links'].get(key)
                if not isinstance(delta, dict) or not isinstance(cur, dict):
                    continue
                state = str(delta.get('s') or 'unavailable')
                ms = delta.get('m') if type(delta.get('m')) in (int, float) else None
                cur['state'] = state
                cur['current_ms'] = ms
                if type(delta.get('ok')) in (int, float):
                    cur['last_ok_ms'] = delta['ok']
                if type(delta.get('at')) in (int, float):
                    cur['last_ok_at'] = delta['at']
                cur['sampled_at'] = doc.get('ts')
                cur['reason'] = str(delta.get('r') or '')
                if state != 'unavailable':
                    cur['samples'].append(ms)
                    if len(cur['samples']) > link_latency.MAX_SAMPLES:
                        del cur['samples'][:-link_latency.MAX_SAMPLES]
                cur['stats'] = link_latency.compute_stats(cur['samples'])
            return ('latency', doc)
        return None

    async def _upstream_loop(self) -> None:
        sent_unavailable = False
        try:
            while not self._closed and self.viewer_count > 0:
                writer = None
                try:
                    reader, writer = await asyncio.open_unix_connection(str(self.socket_path), limit=256 * 1024)
                    self._writer = writer
                    sent_unavailable = False
                    while not self._closed and self.viewer_count > 0:
                        raw_line = await reader.readline()
                        if not raw_line:
                            break
                        try:
                            doc = json.loads(raw_line.decode('utf-8'))
                        except (UnicodeDecodeError, ValueError):
                            continue
                        if not isinstance(doc, dict):
                            continue
                        applied = self._apply_message(doc)
                        if applied is not None:
                            self._broadcast(applied[0], applied[1])
                except asyncio.CancelledError:
                    raise
                except (OSError, ValueError, asyncio.LimitOverrunError):
                    if not sent_unavailable and not self._closed and self.viewer_count > 0:
                        snap = self._unavailable_snapshot('collector_unavailable')
                        self._latest = snap
                        self._broadcast('latency_snapshot', snap)
                        sent_unavailable = True
                finally:
                    if writer is not None:
                        if self._writer is writer:
                            self._writer = None
                        try:
                            writer.close()
                            await writer.wait_closed()
                        except Exception:
                            pass
                if not self._closed and self.viewer_count > 0:
                    await asyncio.sleep(self.reconnect_s)
        except asyncio.CancelledError:
            raise


class _CommsStreamHub:
    """Watches /run/om-admin/om/comms.ndjson and roster.json ONLY while >=1 SSE client is connected."""

    def __init__(self, path: pathlib.Path, roster_path: pathlib.Path):
        self.path = pathlib.Path(path)
        self.roster_path = pathlib.Path(roster_path)
        self.clients: set[asyncio.Queue] = set()
        self._watcher = None
        self._loop = None
        self._last_seq = -1

    @property
    def watching(self) -> bool:
        return self._watcher is not None and self._watcher.available

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        self.clients.add(q)
        if len(self.clients) == 1:
            self._start_watch()
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.clients.discard(q)
        if not self.clients:
            self._stop_watch()

    def _start_watch(self) -> None:
        from om_work import live_feed as comms
        existing = comms.read_events(self.path, limit=1)
        if existing:
            self._last_seq = max(self._last_seq, int(existing[-1]['seq']))
        watcher = comms.InotifyWatcher()
        if not watcher.available:
            return
        if self.path.parent.exists():
            watcher.add_watch(self.path.parent)
        if self.path.exists():
            watcher.add_watch(self.path)
        loop = asyncio.get_running_loop()
        loop.add_reader(watcher.fd, self._on_fs_event)
        self._watcher = watcher
        self._loop = loop

    def _stop_watch(self) -> None:
        if self._watcher is not None:
            if self._loop is not None and self._watcher.available:
                try:
                    self._loop.remove_reader(self._watcher.fd)
                except Exception:
                    pass
            self._watcher.close()
            self._watcher = None
            self._loop = None

    def _on_fs_event(self) -> None:
        if self._watcher is None:
            return
        evs = self._watcher.drain()
        hit = roster = False
        for base, _mask, name in evs:
            if base == self.path or (base == self.path.parent and name == self.path.name):
                hit = True
            if base == self.path.parent and name == self.roster_path.name:
                roster = True
        # the roster first: a message to a worker that just started then finds the worker's card on the map
        if roster:
            self.notify_roster()
        if hit:
            if self.path.exists():
                self._watcher.add_watch(self.path)
            self.notify_now()

    def notify_roster(self) -> None:
        from om_work import live_feed as comms
        roster = comms.read_roster(self.roster_path)
        if roster is None:
            return
        for q in list(self.clients):
            try:
                q.put_nowait(('roster', roster))
            except asyncio.QueueFull:
                pass

    def notify_now(self) -> None:
        from om_work import live_feed as comms
        fresh = comms.read_events(self.path, after_seq=self._last_seq if self._last_seq >= 0 else None, limit=comms.RING_MAX)
        for ev in fresh:
            seq = int(ev['seq'])
            if seq <= self._last_seq:
                continue
            self._last_seq = seq
            for q in list(self.clients):
                try:
                    q.put_nowait(ev)
                except asyncio.QueueFull:
                    pass


API = {
    ('GET', '/api/status'): App.api_status,
    ('GET', '/api/previews'): App.api_previews,
    ('GET', '/api/system'): App.api_system,
    ('POST', '/api/phone'): api_phone,
    ('GET', '/api/om'): App.api_om,
    ('GET', '/api/om/comms/stream'): App.api_om_comms_stream,
    ('POST', '/api/client-error'): App.api_client_error,
    ('POST', '/api/control/takeover'): App.api_control,
    ('POST', '/api/control/request'): App.api_control,
    ('POST', '/api/control/resume'): App.api_control,
    ('POST', '/api/control/stop'): App.api_control,
    ('POST', '/api/control/hold'): App.api_control,
    ('POST', '/api/control/unhold'): App.api_control,
    ('GET', '/api/auth/waits'): App.api_auth_waits,
    ('POST', '/api/auth/submit'): App.api_auth_submit,
    ('GET', '/api/files'): App.api_files,
    ('POST', '/api/files/upload'): App.api_upload,
    ('GET', '/api/evidence'): App.api_evidence,
    ('GET', '/api/evidence/file'): App.api_evidence_file,
    ('POST', '/api/evidence/read'): App.api_evidence_read,
    ('GET', '/api/pm/tree'): App.api_pm_tree,
    ('POST', '/api/pm/reveal'): App.api_pm_reveal,
    ('POST', '/api/pm/write'): App.api_pm_write,
    ('POST', '/api/pm/search'): App.api_pm_search,
    ('POST', '/api/pm/value'): App.api_pm_value,
    ('POST', '/api/pm/code'): App.api_pm_code,
    ('GET', '/api/pm/pending'): App.api_pm_pending,
    ('POST', '/api/pm/audit'): App.api_pm_audit,
    ('GET', '/api/pm/removed'): App.api_pm_removed,
    ('POST', '/api/pm/sync'): App.api_pm_sync,
    ('POST', '/api/pm/sync/bulk'): App.api_pm_sync_bulk,
    ('POST', '/api/pm/import'): App.api_pm_import,
    ('POST', '/api/pm/proposal'): App.api_pm_proposal,
    ('POST', '/api/pm/confirm'): App.api_pm_confirm,
    ('GET', '/api/pm/cert/tabs'): App.api_pm_cert_tabs,
    ('GET', '/api/pm/cert/list'): App.api_pm_cert_list,
    ('POST', '/api/pm/cert/accept'): App.api_pm_cert_accept,
    ('POST', '/api/pm/cert/revoke'): App.api_pm_cert_revoke,
    ('GET', '/api/pm/offers'): App.api_pm_offers,
    ('POST', '/api/pm/offers/save'): App.api_pm_offer_save,
    ('POST', '/api/pm/offers/dismiss'): App.api_pm_offer_dismiss,
    ('GET', '/api/fill/tabs'): App.api_fill_tabs,
    ('POST', '/api/fill/accounts'): App.api_fill_accounts,
    ('POST', '/api/fill'): App.api_fill,
}

REFUSAL_PATHS = (frozenset(PAGES) | frozenset(MAIN_ROUTES) | frozenset(PHONE_ROUTES) | PASSWORDS_ROUTES | {'/files'}
                 | frozenset(MAIN_LEGACY_REDIRECTS) | {AGENTS_ROUTE} | {path for _, path in API} | {
    '/browser', '/ws/vnc', '/ws/events', '/ws/presence', '/ws/phone',
})


async def serve(ui_listen_socket, facade, settings=None, **options):
    """Serve the private UI on an already listening Unix socket (systemd's ui.sock or ui-tls.sock) until cancelled.

    settings: a dict, or None (or a path) to read /etc/om/browser-ui.json and re-read it when it changes.
    transport: 'serve' (the default, Serve's headers) or 'proxy' (the root TLS terminator's PROXY v2 preface)."""
    app = App(facade, settings, **options)
    await app.refresh_addresses()
    refresher = asyncio.ensure_future(app.keep_refreshing())
    try:
        # systemd made the socket file and keeps it: asyncio (3.13+) would otherwise remove it when the server closes.
        keep = {'cleanup_socket': False} if sys.version_info >= (3, 13) else {}
        # asyncio re-listens even on an activated socket. Keep a system-sized pending queue
        # instead of its default 100; the backlog does not cap established UI connections.
        server = await asyncio.start_unix_server(app.connection, sock=ui_listen_socket, limit=web.MAX_HEAD * 2,
                                                backlog=socket.SOMAXCONN, **keep)
        log.info('ui: serving (static %s)', app.assets.digest)
        async with server:
            await server.serve_forever()
    finally:
        refresher.cancel()
        app._close_hubs()
        app.sessions.flush()
