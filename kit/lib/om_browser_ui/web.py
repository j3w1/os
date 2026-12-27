"""HTTP/1.1 for the private UI, standard library only: requests from Serve or the TLS terminator, CE's headers,
and the session that ties a page to its API calls.

What it reads: a request head of at most MAX_HEAD bytes, one request at a time per connection (keep-alive),
bodies framed by Content-Length or chunked transfer coding (never both). What it never does: answer a request
whose framing is ambiguous or put a request body or header in a log.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import contextmanager
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
import tempfile
import threading
import time
import urllib.parse
import weakref

from om_browser_ctl.files import read_json


MAX_HEAD = 16 * 1024
MAX_JSON = 64 * 1024
CHUNK = 256 * 1024
TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
VIEWER_PROBE_HEADER = 'x-om-viewer-probe'
VIEWER_PROBE_NONCE = re.compile(r'[0-9a-f]{32}\Z')
#: Headers whose repetition makes a request ambiguous: refused, never merged.
SINGLE = ('host', 'content-length', 'transfer-encoding', 'origin', 'tailscale-user-login', 'x-forwarded-host',
          'x-forwarded-for', 'x-om-csrf', 'sec-fetch-site', 'range', VIEWER_PROBE_HEADER)
COOKIE = '__Host-om-browser'
CSRF_HEADER = 'x-om-csrf'
REASONS = {200: 'OK', 204: 'No Content', 206: 'Partial Content', 303: 'See Other', 400: 'Bad Request', 403: 'Forbidden',
           404: 'Not Found', 405: 'Method Not Allowed', 409: 'Conflict', 411: 'Length Required',
           413: 'Content Too Large', 416: 'Range Not Satisfiable', 431: 'Request Header Fields Too Large',
           500: 'Internal Server Error', 501: 'Not Implemented', 502: 'Bad Gateway', 503: 'Service Unavailable',
           507: 'Insufficient Storage'}


class HTTPError(Exception):
    """Answer with this status and a fixed text; the connection closes when `close` is set."""

    def __init__(self, status, close=False, *, headers=(), body=None):
        super().__init__(status)
        self.status = status
        self.close = close
        self.headers = headers
        self.body = body


class BodyIncomplete(Exception):
    """The client ended the connection (or broke the framing) before the whole body arrived."""


class Request:
    def __init__(self, method, target, headers, raw_head):
        self.method = method
        self.target = target
        self.headers = headers              # lower-case name -> value
        self.raw_head = raw_head
        split = urllib.parse.urlsplit(target)
        self.path = split.path
        self.query = urllib.parse.parse_qs(split.query, keep_blank_values=True)
        self.reader = None
        self.writer = None
        self.remaining = None               # Content-Length bytes not yet read; None for chunked
        self.chunked = False
        self.consumed = False
        self.proxy = None                   # (client address, authority) from the connection's PROXY preface
        self.origin = None                  # the configured origin this request matched
        self.from_fold = False              # trusted request source matches the configured phone
        self._json = None

    def header(self, name, default=None):
        return self.headers.get(name, default)

    @property
    def has_body(self):
        return self.chunked or bool(self.remaining)

    @property
    def length(self):
        return None if self.chunked else (self.remaining or 0)

    def wants_upgrade(self):
        return 'websocket' in {t.strip().lower() for t in self.headers.get('upgrade', '').split(',')}

    async def chunks(self):
        """The body, chunk by chunk, never all at once; BodyIncomplete when it ends short."""
        if self.consumed:
            return
        self.consumed = True
        if (self.header('expect') or '').lower() == '100-continue' and self.writer is not None:
            self.writer.write(b'HTTP/1.1 100 Continue\r\n\r\n')
            await self.writer.drain()
        if self.chunked:
            async for data in self._chunked():
                yield data
            return
        while self.remaining:
            try:
                data = await self.reader.read(min(CHUNK, self.remaining))
            except (ConnectionError, OSError):
                data = b''
            if not data:
                raise BodyIncomplete()
            self.remaining -= len(data)
            yield data

    async def _chunked(self):
        while True:
            line = await self._line()
            size_text = line.split(b';', 1)[0].strip()
            if not size_text or len(size_text) > 16 or not all(c in b'0123456789abcdefABCDEF' for c in size_text):
                raise BodyIncomplete()
            size = int(size_text, 16)
            if size == 0:
                while (await self._line()) != b'':      # trailers: read and ignore
                    pass
                return
            while size:
                try:
                    data = await self.reader.read(min(CHUNK, size))
                except (ConnectionError, OSError):
                    data = b''
                if not data:
                    raise BodyIncomplete()
                size -= len(data)
                yield data
            if await self._line() != b'':
                raise BodyIncomplete()

    async def _line(self):
        try:
            line = await self.reader.readuntil(b'\r\n')
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, OSError):
            raise BodyIncomplete() from None
        return line[:-2]

    async def json(self, limit=MAX_JSON):
        """The body as a JSON object, at most `limit` bytes."""
        if self._json is not None:
            size, doc = self._json
            if size > limit:
                raise HTTPError(413, close=True)
            return doc
        if (self.header('content-type') or '').split(';')[0].strip().lower() != 'application/json':
            raise HTTPError(400)
        if not self.chunked and (self.remaining or 0) > limit:
            raise HTTPError(413, close=True)
        data = bytearray()
        try:
            async for chunk in self.chunks():
                data += chunk
                if len(data) > limit:
                    raise HTTPError(413, close=True)
        except BodyIncomplete:
            raise HTTPError(400, close=True) from None
        try:
            doc = json.loads(bytes(data).decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            raise HTTPError(400) from None
        if not isinstance(doc, dict):
            raise HTTPError(400)
        self._json = len(data), doc
        return doc

    async def discard(self, limit=MAX_JSON):
        """Read and drop a small unread body so the connection can serve the next request; False when it cannot."""
        if self.consumed or not self.has_body:
            return True
        if not self.chunked and self.remaining > limit:
            return False
        total = 0
        try:
            async for chunk in self.chunks():
                total += len(chunk)
                if total > limit:
                    return False
        except BodyIncomplete:
            return False
        return True


async def read_request(reader, *, proxy=False):
    """The next request on a connection, None when the client closed it cleanly between requests."""
    try:
        head = await reader.readuntil(b'\r\n\r\n')
    except asyncio.IncompleteReadError as e:
        if not e.partial:
            return None
        raise HTTPError(400, close=True) from None
    except asyncio.LimitOverrunError:
        raise HTTPError(431, close=True) from None
    if len(head) > MAX_HEAD:
        raise HTTPError(431, close=True)
    try:
        text = head.decode('ascii')
    except UnicodeDecodeError:
        raise HTTPError(400, close=True) from None
    lines = text[:-4].split('\r\n')
    parts = lines[0].split(' ')
    if len(parts) != 3 or not TOKEN.match(parts[0]) or parts[2] != 'HTTP/1.1' or not parts[1].startswith('/'):
        raise HTTPError(400, close=True)
    if any(c in parts[1] for c in '\x00\r\n\t#') or len(parts[1]) > 4096:
        raise HTTPError(400, close=True)
    headers = {}
    for line in lines[1:]:
        name, sep, value = line.partition(':')
        if not sep or not TOKEN.match(name) or line[:1] in (' ', '\t'):
            raise HTTPError(400, close=True)
        key, value = name.lower(), value.strip(' \t')
        if proxy and key.startswith(('tailscale-', 'x-forwarded-')):
            raise HTTPError(403, close=True)
        if any(ord(c) < 32 and c != '\t' or ord(c) == 127 for c in value):
            raise HTTPError(400, close=True)
        if key in headers:
            if key in SINGLE:
                raise HTTPError(400, close=True)
            headers[key] += ('; ' if key == 'cookie' else ', ') + value
        else:
            headers[key] = value
    request = Request(parts[0], parts[1], headers, head)
    request.reader = reader
    if 'transfer-encoding' in headers:
        if 'content-length' in headers:
            raise HTTPError(400, close=True)
        if headers['transfer-encoding'].strip().lower() != 'chunked':
            raise HTTPError(501, close=True)
        request.chunked = True
    elif 'content-length' in headers:
        value = headers['content-length']
        if not value.isdigit() or len(value) > 18:
            raise HTTPError(400, close=True)
        request.remaining = int(value)
    return request


# ---------- responses ----------

def security_headers(settings, *, cache='no-store', csp=None) -> list:
    """The headers every answer carries. frame-ancestors comes from the settings: none unless the owner set some."""
    ancestors = (settings or {}).get('frame_ancestors') or []
    origin = (settings or {}).get('origin') or ''
    if csp is None:
        connect = "'self'" + (' wss://' + origin[len('https://'):] if origin else '')
        csp = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
               "connect-src " + connect + "; object-src 'none'; base-uri 'none'; form-action 'self'; "
               "frame-ancestors " + (' '.join(ancestors) if ancestors else "'none'"))
    headers = [('Content-Security-Policy', csp), ('X-Content-Type-Options', 'nosniff'),
               ('Referrer-Policy', 'no-referrer'), ('Cache-Control', cache),
               ('Cross-Origin-Resource-Policy', 'same-origin'),
               ('Permissions-Policy', 'camera=(), microphone=(), geolocation=(), payment=(), usb=()')]
    if not ancestors:
        headers.append(('X-Frame-Options', 'DENY'))
        headers.append(('Cross-Origin-Opener-Policy', 'same-origin'))
    if cache == 'no-store':
        headers.append(('Pragma', 'no-cache'))
    return headers + hsts_headers(settings)


def hsts_headers(settings) -> list:
    """The private names must never send their cookie after a certificate-warning click-through (PES #147)."""
    origin = (settings or {}).get('origin') or ''
    if urllib.parse.urlsplit(origin).hostname in ((settings or {}).get('names') or []):
        return [('Strict-Transport-Security', 'max-age=31536000')]
    return []


def head_bytes(status, headers, length, *, close=False) -> bytes:
    lines = ['HTTP/1.1 ' + str(status) + ' ' + REASONS.get(status, 'Error')]
    lines += [name + ': ' + value for name, value in headers]
    if length is not None:
        lines.append('Content-Length: ' + str(length))
    lines.append('Connection: ' + ('close' if close else 'keep-alive'))
    return ('\r\n'.join(lines) + '\r\n\r\n').encode('latin-1')


async def send(writer, status, headers, body=b'', *, close=False, head_only=False):
    writer.write(head_bytes(status, headers, len(body), close=close) + (b'' if head_only else body))
    await writer.drain()


def json_body(doc) -> bytes:
    return json.dumps(doc, separators=(',', ':'), sort_keys=True).encode('utf-8')


# ---------- sessions ----------

SESSION_DIGEST = re.compile(r'[0-9a-f]{64}\Z')
SESSION_ACTIVE = 120  # Eight Workboard refresh intervals, including time for a reload or reconnect.
SESSION_CLOCK_CHECK = 30  # Bound the effect of a wall-clock change while a socket is quiet.
log = logging.getLogger('om_browser_ui')


def _private_file(info):
    return stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and info.st_uid == os.geteuid()


def _write_private_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            if not _private_file(os.fstat(stream.fileno())):
                raise OSError('viewer session temporary file is not private')
            json.dump(value, stream)
        os.replace(temp, path)
    finally:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass


class Session:
    __slots__ = ('digest', 'login', 'origin', 'csrf', 'created', 'seen', 'used', 'connections',
                 'removed', 'removal_reason', 'revoked', 'commit_lock')

    def __init__(self, digest, login, origin, created, seen, used=False):
        self.digest = digest
        self.login = login
        self.origin = origin
        self.csrf = None
        self.created = created
        self.seen = seen
        self.used = used                   # it made an authorized API, WebSocket or download call
        self.connections = 0               # a connected viewer can be active without polling HTTP
        self.removed = asyncio.Event()
        self.removal_reason = None
        self.revoked = threading.Event()
        self.commit_lock = threading.Lock()


class Sessions:
    """Owner- and origin-bound sessions. Private state holds cookie digests and activity, and a separate
    server key re-derives the page's CSRF token from its cookie after restart."""

    SETTLE_RETRY_DELAY = 0.05
    SETTLE_RETRY_MAX_DELAY = 1.0
    SETTLE_MAX_RETRIES = 6

    def __init__(self, idle=12 * 3600, lifetime=7 * 24 * 3600, limit=64, *, cookie_name=COOKIE, state=None):
        self.idle, self.lifetime, self.limit = idle, lifetime, limit
        self.cookie_name = cookie_name
        self.state = state
        self.by_digest = {}
        self.dirty = False
        self.write_failed = False
        self._state_lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._version = 0
        self._saved_version = 0
        self._pending_settlement = False
        self._loop = None
        self._retry_scheduled = False
        self._retry_handle = None
        self._retry_attempts = 0
        self.key = secrets.token_bytes(32) if state is None else self._load_key(state.with_suffix('.key'))
        if self.key is not None and state is not None:
            self._restore()

    @staticmethod
    def _private_json(path, limit):
        if not _private_file(path.lstat()):
            raise ValueError('not private state')
        return read_json(path, limit=limit)

    def _load_key(self, path):
        try:
            try:
                doc = self._private_json(path, 256)
            except FileNotFoundError:
                # A missing key invalidates its previous table, including cookie-only routes.
                if not self._save({}):
                    return None
                key = secrets.token_hex(32)
                _write_private_json(path, {'key': key})
                return bytes.fromhex(key)
            key = doc.get('key') if isinstance(doc, dict) else None
            if not isinstance(key, str) or not SESSION_DIGEST.fullmatch(key):
                raise ValueError('invalid key')
            return bytes.fromhex(key)
        except (OSError, ValueError):
            log.warning('ui: viewer session key unavailable. Existing sessions are refused')
            return None

    def _restore(self):
        now = time.time()
        restored = {}
        try:
            doc = self._private_json(self.state, 512 * 1024)
            records = doc.get('sessions') if isinstance(doc, dict) and doc.get('version') == 1 else None
            if not isinstance(records, dict) or len(records) > self.limit:
                raise ValueError('invalid session store')
            for digest, row in records.items():
                if not isinstance(row, dict) or not SESSION_DIGEST.fullmatch(digest):
                    raise ValueError('invalid session record')
                login, origin, created, seen, used = (row.get(k) for k in ('login', 'origin', 'created', 'seen', 'used'))
                if (not isinstance(login, str) or not isinstance(origin, str) or type(used) is not bool
                        or type(created) not in (int, float) or type(seen) not in (int, float)
                        or not 0 <= created <= seen < float('inf')):
                    raise ValueError('invalid session metadata')
                login.encode('utf-8')
                restored[digest] = Session(digest, login, origin, created, seen, used)
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError):
            log.warning('ui: viewer session state unavailable. Existing sessions are refused')
            return
        self.by_digest = restored
        current = self._unexpired(now)
        if len(current) != len(restored):
            self._replace(current)

    def _save(self, sessions):
        if self.state is None:
            return True
        records = {digest: {'login': s.login, 'origin': s.origin, 'created': s.created, 'seen': s.seen, 'used': s.used}
                   for digest, s in sessions.items()}
        try:
            _write_private_json(self.state, {'version': 1, 'sessions': records})
        except OSError:
            if not self.write_failed:
                log.warning('ui: could not write private viewer session state')
            self.write_failed = True
            self.dirty = True
            return False
        self.write_failed = False
        self.dirty = False
        return True

    @contextmanager
    def commit_election(self, session):
        """Serialize one worker commit election against uncontended removals, then settle any deferred save."""
        try:
            with session.commit_lock:
                yield
        finally:
            self.settle_pending()

    def _capture_loop(self):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        with self._state_lock:
            self._loop = loop

    def _schedule_settle_retry(self, *, delay: float | None = None):
        """Schedule a non-blocking off-loop settle retry without taking _io_lock or commit_lock."""
        if self.state is None:
            return
        with self._state_lock:
            if not self._pending_settlement and self._saved_version == self._version:
                self._retry_attempts = 0
                return
            if self._retry_scheduled or self._retry_attempts >= self.SETTLE_MAX_RETRIES:
                return
            attempt = self._retry_attempts
            self._retry_attempts += 1
            self._retry_scheduled = True
            loop = self._loop
        if delay is None:
            wait = min(self.SETTLE_RETRY_DELAY * (2 ** attempt), self.SETTLE_RETRY_MAX_DELAY)
        else:
            wait = delay
        ref = weakref.ref(self)
        if loop is not None:
            if loop.is_closed():
                with self._state_lock:
                    self._retry_scheduled = False
                return
            try:
                loop.call_soon_threadsafe(self._arm_loop_retry, ref, loop, wait)
                return
            except RuntimeError:
                with self._state_lock:
                    self._retry_scheduled = False
                return
        timer = threading.Timer(wait, self._run_timer_retry, args=(ref,))
        timer.daemon = True
        timer.start()

    @staticmethod
    def _arm_loop_retry(ref, loop, wait):
        self = ref()
        if self is None or loop.is_closed():
            return
        with self._state_lock:
            if not self._pending_settlement and self._saved_version == self._version:
                self._retry_scheduled = False
                self._retry_attempts = 0
                return
            self._retry_handle = loop.call_later(wait, Sessions._dispatch_loop_retry, ref, loop)

    @staticmethod
    def _dispatch_loop_retry(ref, loop):
        self = ref()
        if self is None or loop.is_closed():
            return
        with self._state_lock:
            self._retry_handle = None
            if not self._pending_settlement and self._saved_version == self._version:
                self._retry_scheduled = False
                self._retry_attempts = 0
                return
        try:
            loop.run_in_executor(None, Sessions._run_retry_worker, ref)
        except RuntimeError:
            with self._state_lock:
                self._retry_scheduled = False

    @staticmethod
    def _run_timer_retry(ref):
        Sessions._run_retry_worker(ref)

    @staticmethod
    def _run_retry_worker(ref):
        self = ref()
        if self is None:
            return
        with self._state_lock:
            self._retry_scheduled = False
        self.settle_pending()

    def settle_pending(self):
        """Persist any session table mutations deferred while a worker held commit_lock."""
        while True:
            failed = False
            with self._io_lock:
                while True:
                    with self._state_lock:
                        if not self._pending_settlement and self._saved_version == self._version:
                            self._retry_attempts = 0
                            return not self.write_failed
                        version = self._version
                        snapshot = dict(self.by_digest)
                    if not self._save(snapshot):
                        with self._state_lock:
                            self.dirty = True
                            self._pending_settlement = self.state is not None
                        failed = True
                        break
                    with self._state_lock:
                        self._saved_version = version
                        if self._version == version:
                            self._pending_settlement = False
                            self.dirty = False
                            self._retry_attempts = 0
                            break
                        self.dirty = True
            if failed:
                self._schedule_settle_retry()
                return False
            with self._state_lock:
                if not self._pending_settlement and self._saved_version == self._version:
                    self._retry_attempts = 0
                    return not self.write_failed

    def _try_settle_nonblocking(self):
        if not self._io_lock.acquire(blocking=False):
            self._schedule_settle_retry(delay=0.01)
            return
        failed = False
        still_pending = False
        try:
            with self._state_lock:
                if not self._pending_settlement and self._saved_version == self._version:
                    self._retry_attempts = 0
                    return
                version = self._version
                snapshot = dict(self.by_digest)
            if not self._save(snapshot):
                with self._state_lock:
                    self.dirty = True
                    self._pending_settlement = self.state is not None
                failed = True
            else:
                with self._state_lock:
                    self._saved_version = version
                    if self._version == version:
                        self._pending_settlement = False
                        self.dirty = False
                        self._retry_attempts = 0
                    else:
                        self.dirty = True
                        self._pending_settlement = self.state is not None
                        still_pending = True
        finally:
            self._io_lock.release()
        if failed:
            self._schedule_settle_retry()
        elif still_pending:
            self._schedule_settle_retry(delay=0.01)

    def _replace(self, sessions, *, evicted=None):
        self._capture_loop()
        removed = [s for digest, s in self.by_digest.items() if sessions.get(digest) is not s]
        # The viewer loop is the sole table writer and must never wait on a
        # worker's commit_lock or background settlement I/O.
        acquired = []
        io_held = False
        try:
            contended = False
            for session in removed:
                if session.commit_lock.acquire(blocking=False):
                    acquired.append(session)
                else:
                    contended = True
                    break
            if not contended:
                io_held = self._io_lock.acquire(blocking=False)
                if io_held:
                    if not self._save(sessions):
                        return False
                    with self._state_lock:
                        for session in removed:
                            session.removal_reason = 'session evicted' if session.digest == evicted else 'session revoked'
                            session.revoked.set()
                            session.removed.set()
                        self.by_digest = sessions
                        self._version += 1
                        self._saved_version = self._version
                        self._pending_settlement = False
                        self.dirty = False
                        self._retry_attempts = 0
                    return True
        finally:
            if io_held:
                self._io_lock.release()
            for session in reversed(acquired):
                session.commit_lock.release()

        # Contended: mark removal immediately in memory for HTTP fail-closed
        # and election visibility, and leave durable settlement to the writer.
        with self._state_lock:
            if self.write_failed:
                return False
            for session in removed:
                session.removal_reason = 'session evicted' if session.digest == evicted else 'session revoked'
                session.revoked.set()
                session.removed.set()
            self.by_digest = sessions
            self._version += 1
            self.dirty = self.state is not None
            self._pending_settlement = self.state is not None
            self._retry_attempts = 0
        if self.state is not None and not any(s.commit_lock.locked() for s in removed):
            self._try_settle_nonblocking()
        return True

    @staticmethod
    def _digest(value):
        return hashlib.sha256(value.encode('ascii')).hexdigest()

    def _csrf(self, value):
        digest = hmac.digest(self.key, b'om-viewer-csrf\x00' + value.encode('ascii'), 'sha256')
        return base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')

    def _deadline(self, session):
        lifetime = session.created + self.lifetime
        idle = session.seen + self.idle
        if lifetime <= idle:
            return lifetime, 'session lifetime expired'
        return idle, 'session idle expired'

    def _live(self, session, now):
        return session.seen <= now < self._deadline(session)[0]

    def socket_end_reason(self, session, now=None):
        now = time.time() if now is None else now
        deadline, reason = self._deadline(session)
        if now >= deadline:
            return reason
        if now < session.seen:
            return 'session clock changed'
        if self.by_digest.get(session.digest) is not session:
            return session.removal_reason or 'session revoked'
        return None

    def live_grant_ok(self, session, *, digest, login, origin, admitted_seen, admitted_deadline) -> bool:
        """Read-only thread-safe check that an already-admitted session grant is still live and unexpired.

        Never mutates session or store state. Binds to the exact session object, revocation state,
        original admission expiry deadline, and live session timestamps.
        """
        with self._state_lock:
            if (session.revoked.is_set() or session.removed.is_set() or session.removal_reason is not None
                    or session.digest != digest or session.login != login or session.origin != origin
                    or self.by_digest.get(digest) is not session):
                return False
            # Sample session timestamps before reading the wall clock so a concurrent on-loop touch()
            # advancing session.seen cannot falsely trigger a backward-clock refusal.
            created = session.created
            seen = session.seen
        now = time.time()
        if not (admitted_seen <= now < admitted_deadline):
            return False
        deadline = min(created + self.lifetime, seen + self.idle)
        if not (seen <= now < deadline):
            return False
        with self._state_lock:
            return (not session.revoked.is_set() and not session.removed.is_set()
                    and session.removal_reason is None and self.by_digest.get(digest) is session)

    async def wait_for_socket_end(self, session):
        """Wait independently of traffic. A renewal can only push the idle timer later."""
        while True:
            now = time.time()
            if reason := self.socket_end_reason(session, now):
                return reason
            # Recalculate after an earlier deadline or a wall-clock correction.
            delay = min(self._deadline(session)[0] - now, SESSION_CLOCK_CHECK)
            try:
                async with asyncio.timeout(delay):
                    await session.removed.wait()
            except TimeoutError:
                pass

    def touch_socket(self, session):
        """Renew accepted socket activity or return the reason it can no longer be accepted."""
        now = time.time()
        reason = self.socket_end_reason(session, now)
        if reason is None:
            self._touch(session, now, used=True, defer=True)
        return reason

    def _unexpired(self, now):
        return {d: s for d, s in self.by_digest.items() if self._live(s, now)}

    def create(self, login, origin):
        """Issue on document navigation, evicting the oldest idle session if the table is full."""
        if self.key is None:
            raise HTTPError(503)
        now = time.time()
        sessions = self._unexpired(now)
        evicted = None
        if len(sessions) >= self.limit:
            idle = [d for d, s in sessions.items() if not s.connections and (not s.used or now - s.seen >= SESSION_ACTIVE)]
            if not idle:
                return None
            evicted = min(idle, key=lambda d: sessions[d].seen)
            del sessions[evicted]
        value = secrets.token_urlsafe(32)
        digest = self._digest(value)
        session = Session(digest, login, origin, now, now)
        session.csrf = self._csrf(value)
        sessions[digest] = session
        if not self._replace(sessions, evicted=evicted):
            raise HTTPError(503)
        return value, session

    def find(self, request, login, origin):
        """The live session the request's cookie names, when it was made for this login and origin."""
        value = cookie(request, self.cookie_name)
        if not value or len(value) > 128 or not value.isascii():
            return None
        digest = self._digest(value)
        session = self.by_digest.get(digest)
        if session is None:
            return None
        if not self._live(session, time.time()):
            sessions = self.by_digest.copy()
            del sessions[digest]
            if not self._replace(sessions):
                # An outage is not a committed expiry. Refuse temporarily while the store is unavailable.
                raise HTTPError(503)
            return None
        if session.origin != origin or not hmac.compare_digest(session.login.encode('utf-8'), login.encode('utf-8')):
            return None
        session.csrf = self._csrf(value)
        return session

    def touch(self, session, *, used=False, defer=False):
        """Only an accepted request renews the idle deadline."""
        self._touch(session, time.time(), used=used, defer=defer)

    def _touch(self, session, now, *, used, defer):
        """Update session activity in memory and persist when not deferred.

        When defer=False and a worker's settle_pending currently holds _io_lock,
        _touch never blocks the viewer event loop: it returns success without a
        durable save and leaves durability to the pending settle/flush (with a
        non-blocking retry if needed).
        """
        self._capture_loop()
        with self._state_lock:
            previous = session.seen, session.used
            session.seen = now
            session.used |= used
            self._version += 1
            if defer:
                self.dirty = self.state is not None
                self._pending_settlement = self.state is not None
                return
            version = self._version
            snapshot = dict(self.by_digest)
        if self._io_lock.acquire(blocking=False):
            still_pending = False
            try:
                if not self._save(snapshot):
                    with self._state_lock:
                        session.seen, session.used = previous
                        self._pending_settlement = self.state is not None
                    raise HTTPError(503)
                with self._state_lock:
                    self._saved_version = version
                    if self._version == version:
                        self._pending_settlement = False
                        self.dirty = False
                        self._retry_attempts = 0
                    else:
                        self.dirty = self.state is not None
                        self._pending_settlement = self.state is not None
                        still_pending = self.state is not None
            finally:
                self._io_lock.release()
            if still_pending:
                self._schedule_settle_retry(delay=0.01)
        else:
            with self._state_lock:
                if self.write_failed:
                    session.seen, session.used = previous
                    raise HTTPError(503)
                self.dirty = self.state is not None
                self._pending_settlement = self.state is not None
                self._retry_attempts = 0
            if self.state is not None:
                self._try_settle_nonblocking()

    def flush(self):
        if self.dirty or self._pending_settlement:
            self._replace(self._unexpired(time.time()))


def cookie(request, name):
    for part in (request.header('cookie') or '').split(';'):
        key, sep, value = part.strip().partition('=')
        if sep and key == name:
            return value
    return None


def set_cookie(value, lifetime=7 * 24 * 3600, *, name=COOKIE):
    return ('Set-Cookie', name + '=' + value + '; Path=/; Max-Age=' + str(lifetime)
            + '; Secure; HttpOnly; SameSite=Lax')


def csrf_ok(request, session):
    token = request.header(CSRF_HEADER) or ''
    return bool(token) and hmac.compare_digest(token.encode('utf-8', 'replace'), session.csrf.encode('ascii'))


# ---------- names in headers ----------

def content_disposition(name: str) -> str:
    """attachment with an ASCII fallback and the exact UTF-8 name (RFC 6266)."""
    fallback = ''.join(c if 32 <= ord(c) < 127 and c not in '"\\%;' else '_' for c in name) or 'download'
    return ('attachment; filename="' + fallback + '"; filename*=UTF-8\'\'' + urllib.parse.quote(name, safe=''))

