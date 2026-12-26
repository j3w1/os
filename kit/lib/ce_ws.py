"""RFC 6455 WebSocket, standard library only: one framing core, a blocking and an asyncio connection.

OM Browser's launcher serves Chromium's debugging pipe as a WebSocket on a Unix socket
(ce_browser_launch), and the controller is a client of that socket. Both use this module, so the
protocol is written once.

What it does: the opening handshake (server and client), framing with client masking, fragmented
messages, ping/pong (a ping is answered automatically), the close handshake, and messages up to
MAX_MESSAGE. What it does not: extensions (permessage-deflate is never negotiated), subprotocols,
TLS, or HTTP beyond the upgrade request and a plain refusal.

Layers, so each can be tested on its own:
- `frame`, `message_frames` and `Decoder` are the framing, with no I/O;
- `server_handshake`, `client_request` and `check_response` are the opening handshake, with no I/O;
- `Connection` (blocking sockets) and `AsyncConnection` (asyncio streams) put them on a transport.
"""
from __future__ import annotations

import asyncio
import base64
import collections
import hashlib
import os
import socket
import struct
import threading

GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
CONT, TEXT, BINARY, CLOSE, PING, PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA
DATA_OPCODES = (TEXT, BINARY)
CONTROL_OPCODES = (CLOSE, PING, PONG)
#: The largest message either side accepts. A full-page screenshot of a tall page, base64, is tens of MiB.
MAX_MESSAGE = 256 * 1024 * 1024
#: The largest opening handshake (request or response head) either side reads.
MAX_HEAD = 16 * 1024
#: How long a closing connection may wait for a peer to take what is still unsent before it is dropped.
SHUT_TIMEOUT = 2.0
NORMAL, GOING_AWAY, PROTOCOL_ERROR, UNSUPPORTED_DATA = 1000, 1001, 1002, 1003
NO_STATUS, ABNORMAL, INVALID_DATA, POLICY, TOO_BIG, INTERNAL = 1005, 1006, 1007, 1008, 1009, 1011


class ProtocolError(Exception):
    """The peer broke the protocol; `code` is the close code to answer with."""

    def __init__(self, message, code=PROTOCOL_ERROR):
        super().__init__(message)
        self.code = code


class HandshakeError(Exception):
    """The opening handshake failed; `status` is the HTTP status (a server answers with it, a client
    reports the one it got)."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ---------- framing ----------

def accept_key(key: str) -> str:
    """Sec-WebSocket-Accept for a Sec-WebSocket-Key."""
    return base64.b64encode(hashlib.sha1((key + GUID).encode('ascii')).digest()).decode('ascii')


def mask(payload: bytes, key: bytes) -> bytes:
    """XOR with the 4-byte masking key, as one big-integer operation: linear even for large payloads."""
    n = len(payload)
    if not n:
        return b''
    stream = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(payload, 'big') ^ int.from_bytes(stream, 'big')).to_bytes(n, 'big')


def frame(opcode: int, payload: bytes = b'', *, fin: bool = True, masked: bool = False) -> bytes:
    """One frame. A client masks every frame it sends (masked=True); a server never does."""
    n = len(payload)
    head = bytes([(0x80 if fin else 0) | opcode])
    bit = 0x80 if masked else 0
    if n < 126:
        head += bytes([bit | n])
    elif n < 1 << 16:
        head += bytes([bit | 126]) + struct.pack('>H', n)
    else:
        head += bytes([bit | 127]) + struct.pack('>Q', n)
    if masked:
        key = os.urandom(4)
        return head + key + mask(payload, key)
    return head + payload


def message_frames(opcode: int, payload: bytes, *, masked: bool = False, fragment: int | None = None) -> list:
    """A whole message as frames: one, or fragments of at most `fragment` bytes."""
    if not fragment or len(payload) <= fragment:
        return [frame(opcode, payload, masked=masked)]
    parts = [payload[i:i + fragment] for i in range(0, len(payload), fragment)]
    return [frame(opcode if i == 0 else CONT, part, fin=i == len(parts) - 1, masked=masked)
            for i, part in enumerate(parts)]


def close_payload(code: int | None, reason: str = '') -> bytes:
    """A close frame's body: the code and a UTF-8 reason cut to fit a control frame."""
    if code is None:
        return b''
    data = reason.encode('utf-8')[:123]
    while data:
        try:
            data.decode('utf-8')
            break
        except UnicodeDecodeError:
            data = data[:-1]
    return struct.pack('>H', code) + data


def parse_close(payload: bytes) -> tuple:
    """(code, reason) of a received close frame; (NO_STATUS, '') for an empty one."""
    if not payload:
        return NO_STATUS, ''
    if len(payload) == 1:
        raise ProtocolError('a close frame body of one byte')
    code = struct.unpack('>H', payload[:2])[0]
    if code < 1000 or code in (1004, NO_STATUS, ABNORMAL, 1015) or 1016 <= code < 3000 or code > 4999:
        raise ProtocolError('close code ' + str(code) + ' is not allowed on the wire')
    try:
        return code, payload[2:].decode('utf-8')
    except UnicodeDecodeError:
        raise ProtocolError('a close reason that is not UTF-8', INVALID_DATA) from None


class Decoder:
    """Incremental frame parser. feed() returns the complete events so far, in arrival order:
    (TEXT or BINARY, whole message bytes), reassembled from fragments, and (CLOSE, PING or PONG,
    payload) for control frames, which may arrive between the fragments of a message.

    `masked` is what the peer must do: a server's decoder expects masked frames (from a client),
    a client's decoder expects unmasked ones. Anything else is a ProtocolError carrying its close
    code; a message larger than `max_message` is refused before its payload is buffered."""

    def __init__(self, *, masked: bool, max_message: int = MAX_MESSAGE):
        self.masked = masked
        self.max_message = max_message
        self.buf = bytearray()
        self.opcode = None          # the message in progress (TEXT or BINARY), between fragments
        self.parts = []
        self.size = 0

    def feed(self, data: bytes) -> list:
        self.buf += data
        out = []
        while True:
            got = self._frame()
            if got is None:
                return out
            opcode, fin, payload = got
            if opcode in CONTROL_OPCODES:
                out.append((opcode, payload))
            elif opcode == CONT:
                if self.opcode is None:
                    raise ProtocolError('a continuation frame with no message in progress')
                self._part(payload)
                if fin:
                    out.append(self._message())
            else:
                if self.opcode is not None:
                    raise ProtocolError('a new message before the previous one ended')
                self.opcode = opcode
                self._part(payload)
                if fin:
                    out.append(self._message())

    def _part(self, payload):
        self.parts.append(payload)
        self.size += len(payload)

    def _message(self):
        message = (self.opcode, b''.join(self.parts))
        self.opcode, self.parts, self.size = None, [], 0
        return message

    def _frame(self):
        buf = self.buf
        if len(buf) < 2:
            return None
        b0, b1 = buf[0], buf[1]
        fin, opcode, length, masked = bool(b0 & 0x80), b0 & 0x0F, b1 & 0x7F, bool(b1 & 0x80)
        if b0 & 0x70:
            raise ProtocolError('reserved bits set without a negotiated extension')
        if opcode not in DATA_OPCODES + CONTROL_OPCODES + (CONT,):
            raise ProtocolError('unknown opcode ' + str(opcode))
        if masked != self.masked:
            raise ProtocolError('an ' + ('unmasked frame from a client' if self.masked else 'masked frame from a server'))
        at = 2
        if length == 126:
            if len(buf) < 4:
                return None
            length, at = struct.unpack('>H', buf[2:4])[0], 4
        elif length == 127:
            if len(buf) < 10:
                return None
            length, at = struct.unpack('>Q', buf[2:10])[0], 10
            if length >> 63:
                raise ProtocolError('a frame length with the top bit set')
        if opcode in CONTROL_OPCODES and (not fin or length > 125):
            raise ProtocolError('a fragmented or oversized control frame')
        if opcode not in CONTROL_OPCODES and self.size + length > self.max_message:
            raise ProtocolError('a message over ' + str(self.max_message) + ' bytes', TOO_BIG)
        key_at = at
        if masked:
            at += 4
        if len(buf) < at + length:
            return None
        payload = bytes(buf[at:at + length])
        if masked:
            payload = mask(payload, bytes(buf[key_at:key_at + 4]))
        del buf[:at + length]
        return opcode, fin, payload


# ---------- opening handshake ----------

def _head(head: bytes) -> tuple:
    """(start line, {lower-case header: value}) of an HTTP head."""
    try:
        text = head.decode('latin-1')
    except UnicodeDecodeError:            # latin-1 decodes every byte; kept for clarity
        raise HandshakeError('an unreadable head') from None
    lines = text.split('\r\n')
    headers = {}
    for line in lines[1:]:
        if not line:
            continue
        name, sep, value = line.partition(':')
        if not sep or not name.strip() or name != name.strip():
            raise HandshakeError('a malformed header line')
        key = name.lower()
        headers[key] = (headers[key] + ', ' + value.strip()) if key in headers else value.strip()
    return lines[0], headers


def _tokens(value: str) -> set:
    return {t.strip().lower() for t in value.split(',') if t.strip()}


def server_handshake(head: bytes) -> tuple:
    """(the 101 response, the request target) for a WebSocket upgrade request head, or HandshakeError
    with the status to refuse it with."""
    start, headers = _head(head)
    parts = start.split(' ')
    if len(parts) != 3 or parts[0] != 'GET' or not parts[2].startswith('HTTP/1.1') or not parts[1].startswith('/'):
        raise HandshakeError('not an HTTP/1.1 GET request', 400)
    if 'websocket' not in _tokens(headers.get('upgrade', '')) or 'upgrade' not in _tokens(headers.get('connection', '')):
        raise HandshakeError('not a WebSocket upgrade', 400)
    if headers.get('sec-websocket-version') != '13':
        raise HandshakeError('only WebSocket version 13 is supported', 426)
    key = headers.get('sec-websocket-key', '')
    try:
        if len(base64.b64decode(key, validate=True)) != 16:
            raise ValueError
    except ValueError:
        raise HandshakeError('a missing or malformed Sec-WebSocket-Key', 400) from None
    response = ('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                'Sec-WebSocket-Accept: ' + accept_key(key) + '\r\n\r\n').encode('ascii')
    return response, parts[1]


REASONS = {400: 'Bad Request', 403: 'Forbidden', 409: 'Conflict', 426: 'Upgrade Required', 503: 'Service Unavailable'}


def http_response(status: int, body: str = '') -> bytes:
    """A plain HTTP refusal, closing the connection (a server's answer to a request it will not upgrade)."""
    data = body.encode('utf-8')
    extra = 'Sec-WebSocket-Version: 13\r\n' if status == 426 else ''
    return ('HTTP/1.1 ' + str(status) + ' ' + REASONS.get(status, 'Error') + '\r\n'
            'Content-Type: text/plain; charset=utf-8\r\nContent-Length: ' + str(len(data)) + '\r\n'
            + extra + 'Connection: close\r\n\r\n').encode('ascii') + data


def client_request(resource: str = '/', host: str = 'localhost') -> tuple:
    """(the upgrade request, its Sec-WebSocket-Key)."""
    if not resource.startswith('/') or any(c in resource for c in ' \r\n'):
        raise ValueError('a WebSocket resource is an absolute path without spaces')
    key = base64.b64encode(os.urandom(16)).decode('ascii')
    request = ('GET ' + resource + ' HTTP/1.1\r\nHost: ' + host + '\r\nUpgrade: websocket\r\n'
               'Connection: Upgrade\r\nSec-WebSocket-Key: ' + key + '\r\nSec-WebSocket-Version: 13\r\n\r\n')
    return request.encode('ascii'), key


def check_response(head: bytes, key: str, body: bytes = b'') -> None:
    """Accept the server's answer to client_request, or raise HandshakeError with its status and text."""
    start, headers = _head(head)
    parts = start.split(' ', 2)
    status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    if status != 101:
        text = body.decode('utf-8', 'replace').strip()
        raise HandshakeError('refused: ' + start.strip() + (' (' + text[:200] + ')' if text else ''), status or 502)
    if 'websocket' not in _tokens(headers.get('upgrade', '')) or 'upgrade' not in _tokens(headers.get('connection', '')):
        raise HandshakeError('the server did not switch to WebSocket', 502)
    if headers.get('sec-websocket-accept') != accept_key(key):
        raise HandshakeError('a wrong Sec-WebSocket-Accept', 502)
    if headers.get('sec-websocket-extensions') or headers.get('sec-websocket-protocol'):
        raise HandshakeError('an extension or subprotocol nobody asked for', 502)


def _split_head(data: bytes) -> tuple:
    at = data.find(b'\r\n\r\n')
    return (data[:at + 4], data[at + 4:]) if at >= 0 else (None, data)


def _content_length(head: bytes) -> int:
    try:
        return max(0, min(int(_head(head)[1].get('content-length', '0')), MAX_HEAD))
    except (HandshakeError, ValueError):
        return 0


# ---------- shared message state ----------

class _State:
    """What both connection kinds share: decoding, ping answers, the close handshake."""

    def __init__(self, *, client: bool, max_message: int):
        self.client = client
        self.decoder = Decoder(masked=not client, max_message=max_message)
        self.events = collections.deque()
        self.close_sent = False
        self.close_received = False
        self.close_code = None       # the peer's close code, or ABNORMAL when the transport just ended
        self.close_reason = ''
        self.last_pong = None

    def outgoing(self, message, fragment=None) -> list:
        if self.close_sent:
            raise ConnectionError('the WebSocket is closing')
        if isinstance(message, str):
            return message_frames(TEXT, message.encode('utf-8'), masked=self.client, fragment=fragment)
        return message_frames(BINARY, bytes(message), masked=self.client, fragment=fragment)

    def outgoing_text_bytes(self, payload: bytes, fragment=None) -> list:
        """A text message whose UTF-8 bytes the caller already has (the CDP bridge relays Chromium's)."""
        if self.close_sent:
            raise ConnectionError('the WebSocket is closing')
        return message_frames(TEXT, payload, masked=self.client, fragment=fragment)

    def control(self, opcode, payload=b'') -> bytes:
        return frame(opcode, payload, masked=self.client)

    def next_event(self):
        """('message', value) | ('reply', frame bytes to send) | ('closed', close frame to send or b'') | None."""
        while self.events:
            opcode, payload = self.events.popleft()
            if opcode == PING:
                if not self.close_sent:
                    return 'reply', self.control(PONG, payload)
                continue
            if opcode == PONG:
                self.last_pong = payload
                continue
            if opcode == CLOSE:
                self.close_received = True
                try:
                    self.close_code, self.close_reason = parse_close(payload)
                    echo = close_payload(None if self.close_code == NO_STATUS else self.close_code)
                except ProtocolError as error:
                    self.close_code, self.close_reason = error.code, str(error)
                    echo = close_payload(error.code)
                answer = b'' if self.close_sent else self.control(CLOSE, echo)
                self.close_sent = True
                return 'closed', answer
            if opcode == TEXT:
                try:
                    return 'message', payload.decode('utf-8')
                except UnicodeDecodeError:
                    raise ProtocolError('a text message that is not UTF-8', INVALID_DATA) from None
            return 'message', payload
        return None


# ---------- blocking ----------

class Connection:
    """A WebSocket over a connected blocking socket. recv() returns str (text) or bytes (binary), or
    None once the connection is closed; send() is safe from several threads."""

    def __init__(self, sock: socket.socket, *, client: bool, max_message: int = MAX_MESSAGE, buffered: bytes = b''):
        self.sock = sock
        self.state = _State(client=client, max_message=max_message)
        self.lock = threading.Lock()
        self.closed = False
        if buffered:
            self.state.events.extend(self.state.decoder.feed(buffered))

    @property
    def close_code(self):
        return self.state.close_code

    def _write(self, frames):
        with self.lock:
            for data in frames:
                self.sock.sendall(data)

    def send(self, message, *, fragment=None):
        self._write(self.state.outgoing(message, fragment))

    def send_text_bytes(self, payload: bytes, *, fragment=None):
        self._write(self.state.outgoing_text_bytes(payload, fragment))

    def ping(self, payload=b''):
        self._write([self.state.control(PING, payload)])

    def recv(self, timeout=None):
        """The next message; TimeoutError when `timeout` seconds pass without one."""
        while True:
            try:
                event = self.state.next_event()
            except ProtocolError as error:
                self._fail(error)
                raise
            if event:
                kind, value = event
                if kind == 'message':
                    return value
                if kind == 'reply':
                    try:
                        self._write([value])
                    except OSError:
                        pass             # the peer is gone; the next read says so
                    continue
                if value:
                    try:
                        self._write([value])
                    except OSError:
                        pass             # the peer closed and hung up before our answer
                self._shut()
                return None
            if self.closed:
                return None
            self.sock.settimeout(timeout)
            try:
                data = self.sock.recv(1 << 16)
            except socket.timeout:
                raise TimeoutError('no WebSocket message within ' + str(timeout) + ' s') from None
            except OSError:
                data = b''
            if not data:
                if self.state.close_code is None:
                    self.state.close_code = ABNORMAL
                self._shut()
                return None
            try:
                self.state.events.extend(self.state.decoder.feed(data))
            except ProtocolError as error:
                self._fail(error)
                raise

    def close(self, code=NORMAL, reason='', timeout=2.0):
        """Start (or finish) the close handshake, wait briefly for the peer's close, then end the socket."""
        if self.closed:
            return
        if not self.state.close_sent:
            self.state.close_sent = True
            try:
                self._write([self.state.control(CLOSE, close_payload(code, reason))])
            except OSError:
                self._shut()
                return
        try:
            while not self.state.close_received and not self.closed:
                if self.recv(timeout) is None:
                    break
        except (TimeoutError, ProtocolError, OSError):
            pass
        self._shut()

    def _fail(self, error):
        try:
            if not self.state.close_sent:
                self.state.close_sent = True
                self._write([self.state.control(CLOSE, close_payload(error.code, str(error)[:100]))])
        except OSError:
            pass
        self._shut()

    def _shut(self):
        if not self.closed:
            self.closed = True
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.sock.close()


def _read_head(sock, deadline_timeout):
    data = b''
    sock.settimeout(deadline_timeout)
    while True:
        head, rest = _split_head(data)
        if head is not None:
            return head, rest
        if len(data) > MAX_HEAD:
            raise HandshakeError('a head over ' + str(MAX_HEAD) + ' bytes', 400)
        chunk = sock.recv(4096)
        if not chunk:
            raise HandshakeError('the connection ended during the handshake', 502)
        data += chunk


def connect_unix(path, resource='/', *, timeout=10.0, max_message=MAX_MESSAGE) -> Connection:
    """A blocking client connection to a WebSocket served on a Unix socket."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(str(path))
        request, key = client_request(resource)
        sock.sendall(request)
        head, rest = _read_head(sock, timeout)
        if b' 101 ' not in head.split(b'\r\n', 1)[0] + b' ':
            want = _content_length(head)
            while len(rest) < want:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                rest += chunk
        check_response(head, key, rest)
        sock.settimeout(None)
        return Connection(sock, client=True, max_message=max_message, buffered=rest)
    except BaseException:
        sock.close()
        raise


def accept(sock: socket.socket, *, timeout=10.0, max_message=MAX_MESSAGE) -> tuple:
    """(Connection, request target) for an accepted blocking socket; a bad request is answered and raised."""
    try:
        head, rest = _read_head(sock, timeout)
        response, target = server_handshake(head)
    except HandshakeError as error:
        try:
            sock.sendall(http_response(error.status, str(error)))
        except OSError:
            pass
        sock.close()
        raise
    sock.sendall(response)
    sock.settimeout(None)
    return Connection(sock, client=False, max_message=max_message, buffered=rest), target


# ---------- asyncio ----------

class AsyncConnection:
    """A WebSocket over asyncio streams. recv() returns str (text) or bytes (binary), or None once the
    connection is closed. One send writes all its frames before yielding, so concurrent senders never
    interleave fragments."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, client: bool,
                 max_message: int = MAX_MESSAGE):
        self.reader, self.writer = reader, writer
        self.state = _State(client=client, max_message=max_message)
        self.closed = False
        self.receiving = False           # a coroutine is waiting in recv(): close() lets it read the answer
        self.ended = asyncio.Event()

    @property
    def close_code(self):
        return self.state.close_code

    async def _write(self, frames):
        for data in frames:
            self.writer.write(data)
        await self.writer.drain()

    async def send(self, message, *, fragment=None):
        await self._write(self.state.outgoing(message, fragment))

    async def send_text_bytes(self, payload: bytes, *, fragment=None):
        await self._write(self.state.outgoing_text_bytes(payload, fragment))

    async def ping(self, payload=b''):
        await self._write([self.state.control(PING, payload)])

    async def recv(self):
        while True:
            try:
                event = self.state.next_event()
            except ProtocolError as error:
                await self._fail(error)
                raise
            if event:
                kind, value = event
                if kind == 'message':
                    return value
                if kind == 'reply':
                    try:
                        await self._write([value])
                    except (ConnectionError, OSError):
                        pass
                    continue
                if value:
                    try:
                        await asyncio.wait_for(self._write([value]), SHUT_TIMEOUT)
                    except (asyncio.TimeoutError, ConnectionError, OSError):
                        self._abort()
                await self._shut()
                return None
            if self.closed:
                return None
            self.receiving = True
            try:
                data = await self.reader.read(1 << 16)
            except (ConnectionError, OSError):
                data = b''
            finally:
                self.receiving = False
            if not data:
                if self.state.close_code is None:
                    self.state.close_code = ABNORMAL
                await self._shut()
                return None
            try:
                self.state.events.extend(self.state.decoder.feed(data))
            except ProtocolError as error:
                await self._fail(error)
                raise

    async def close(self, code=NORMAL, reason='', timeout=2.0):
        """The close handshake, bounded: a peer that stopped reading never takes the close frame, so after
        `timeout` seconds the connection is dropped instead (a stop must not wait on a stalled client)."""
        if self.closed:
            return
        if not self.state.close_sent:
            self.state.close_sent = True
            try:
                await asyncio.wait_for(self._write([self.state.control(CLOSE, close_payload(code, reason))]), timeout)
            except (asyncio.TimeoutError, ConnectionError, OSError):
                self._abort()
                await self._shut()
                return

        async def drain_until_close():
            if self.receiving:
                # Another coroutine is in recv(): only one may read, so it reads the peer's answer.
                await self.ended.wait()
                return
            while not self.state.close_received and not self.closed:
                if await self.recv() is None:
                    return
        try:
            await asyncio.wait_for(drain_until_close(), timeout)
        except (asyncio.TimeoutError, ProtocolError, ConnectionError, OSError):
            pass
        await self._shut()

    async def _fail(self, error):
        if not self.state.close_sent:
            self.state.close_sent = True
            try:
                await asyncio.wait_for(self._write([self.state.control(CLOSE, close_payload(error.code,
                                                                                            str(error)[:100]))]),
                                       SHUT_TIMEOUT)
            except (asyncio.TimeoutError, ConnectionError, OSError):
                self._abort()
        await self._shut()

    def _abort(self):
        """Drop the connection now, with whatever it could not send."""
        transport = self.writer.transport
        if transport is not None:
            transport.abort()

    async def _shut(self):
        if self.closed:
            return
        self.closed = True
        self.ended.set()
        self.writer.close()
        try:
            # Closing waits until the buffer is sent; a peer that stopped reading would hold it forever. Shielded:
            # a timeout must not cancel the stream's own close future, which a later wait_closed() still awaits.
            await asyncio.wait_for(asyncio.shield(self.writer.wait_closed()), SHUT_TIMEOUT)
        except asyncio.TimeoutError:
            self._abort()
        except (ConnectionError, OSError):
            pass


async def _read_head_async(reader, timeout):
    try:
        return await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), timeout)
    except asyncio.LimitOverrunError:
        raise HandshakeError('a head over the reader limit', 400) from None
    except asyncio.IncompleteReadError:
        raise HandshakeError('the connection ended during the handshake', 502) from None
    except asyncio.TimeoutError:
        raise HandshakeError('no handshake within ' + str(timeout) + ' s', 408) from None


async def server_accept(reader, writer, *, timeout=10.0, max_message=MAX_MESSAGE) -> tuple:
    """(AsyncConnection, request target) for an accepted stream; a bad request is answered, closed and raised."""
    try:
        head = await _read_head_async(reader, timeout)
        if len(head) > MAX_HEAD:
            raise HandshakeError('a head over ' + str(MAX_HEAD) + ' bytes', 400)
        response, target = server_handshake(head)
    except HandshakeError as error:
        await refuse(reader, writer, error.status, str(error), read_request=False)
        raise
    writer.write(response)
    await writer.drain()
    return AsyncConnection(reader, writer, client=False, max_message=max_message), target


async def refuse(reader, writer, status: int, body: str, *, read_request=True, timeout=2.0):
    """Answer a connection with a plain HTTP refusal and close it (a busy or stopping server)."""
    if read_request:
        try:
            await _read_head_async(reader, timeout)
        except HandshakeError:
            pass
    try:
        writer.write(http_response(status, body))
        await writer.drain()
    except (ConnectionError, OSError):
        pass
    writer.close()
    try:
        await writer.wait_closed()
    except (ConnectionError, OSError):
        pass


async def connect_unix_async(path, resource='/', *, timeout=10.0, max_message=MAX_MESSAGE) -> AsyncConnection:
    """An asyncio client connection to a WebSocket served on a Unix socket."""
    reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(path), limit=MAX_HEAD * 4), timeout)
    try:
        request, key = client_request(resource)
        writer.write(request)
        await writer.drain()
        head = await _read_head_async(reader, timeout)
        body = b''
        if b' 101 ' not in head.split(b'\r\n', 1)[0] + b' ':
            want = _content_length(head)
            try:
                body = await asyncio.wait_for(reader.readexactly(want), timeout) if want else b''
            except (asyncio.IncompleteReadError, asyncio.TimeoutError):
                body = b''
        check_response(head, key, body)
        return AsyncConnection(reader, writer, client=True, max_message=max_message)
    except BaseException:
        writer.close()
        raise
