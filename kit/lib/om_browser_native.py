"""OM Browser's native-messaging host, com.example.om_browser (#137, R9 and R13).

Chromium starts it for the Password Manager extension, the one origin its manifest allows, as a
child of the browser: it runs in om-browser.service's cgroup, so the controller serves it as CE
BROWSER. It reads Chrome's framing on stdin (a little-endian uint32 length, then UTF-8 JSON), checks
each message against a fixed allowlist of ops and fields, and forwards it, one connection each, to the
controller's socket. It never reaches the vault, keeps nothing between messages, and writes
diagnostics without payloads to stderr, which Chromium passes on to the browser unit's journal.
It exits when stdin closes. The protocol is kit/browser/extension/PROTOCOL.md.

No reply it forwards carries a value: the extension only offers a typed password to save (save_offer) and
reports the login's outcome; the owner fills logins and saves offers in the private viewer, through the
controller. Any other op is refused here and never reaches the controller.
"""
import json
import os
import re
import socket
import struct
import sys
import pathlib
import om_browser_instances as instances

NAME = 'com.example.om_browser'
EXTENSION_ID = 'mknacpmbegbabgjfeficomijcpacbidb'
#: The only caller Chromium may start the host for; Chromium passes it as the first argument.
CALLER = 'chrome-extension://' + EXTENSION_ID + '/'
CONTROLLER = str(instances.MAIN.control_socket)
#: Retained fixture key; production ignores it. Fixtures inject an explicit path into serve().
SOCKET_ENV = 'OM_BROWSER_CONTROLLER_SOCKET'
#: What the host reads from Chrome per message, and what Chrome accepts from a host.
MAX_IN = MAX_OUT = 1024 * 1024
MAX_REQUEST = 64 * 1024
MAX_REPLY = 1024 * 1024
TIMEOUT = 10
CODES = ('agent_in_control', 'no_offer', 'expired', 'unavailable', 'refused')
MAX_ID = 2 ** 53 - 1

ORIGIN = re.compile(r'https?://(?:\[[0-9a-f:.]{2,45}\]|[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?)(?::[1-9][0-9]{0,4})?\Z')
TOKEN = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')
VERSION = re.compile(r'[0-9]{1,6}(?:\.[0-9]{1,6}){0,3}\Z')
SIGNATURE = re.compile(r'[A-Za-z0-9:_-]{1,64}\Z')
SIGNAL = re.compile(r'[a-z_]{1,32}\Z')
CONTROL = re.compile(r'[\x00-\x1f\x7f]')


def _origin(v):
    return isinstance(v, str) and len(v) <= 300 and ORIGIN.match(v) is not None


def _token(v):
    return isinstance(v, str) and TOKEN.match(v) is not None


def _version(v):
    return isinstance(v, str) and VERSION.match(v) is not None


def _username(v):
    return isinstance(v, str) and len(v) <= 1024 and not any(c in v for c in '\0\r\n') and _utf8(v) is not None


def _password(v):
    data = _utf8(v) if isinstance(v, str) and '\0' not in v else None
    return data is not None and 1 <= len(data) <= 4096


def _signature(v):
    return isinstance(v, str) and SIGNATURE.match(v) is not None


def _outcome(v):
    return v in ('success', 'failure', 'unknown')


def _signal(v):
    return isinstance(v, str) and SIGNAL.match(v) is not None


def _utf8(text):
    try:
        return text.encode('utf-8')
    except UnicodeEncodeError:
        return None


#: op -> its fields, each with its check. Nothing else is forwarded.
OPS = {
    'native.hello': {'extension_version': _version},
    'native.save_offer': {'frame_origin': _origin, 'username': _username, 'password': _password,
                          'form_signature': _signature},
    'native.login_result': {'offer_id': _token, 'outcome': _outcome, 'signal': _signal},
    'native.dismiss': {'offer_id': _token},
}
#: op -> the reply fields passed back to the extension when the controller says ok: never a value.
REPLY = {
    'native.hello': ('controller_version', 'owner_has_control', 'epoch'),
    'native.save_offer': ('offer_id', 'expires_in'),
    'native.login_result': (),
    'native.dismiss': (),
}


def log(text):
    """One diagnostic line: op names, codes, sizes and error types, never a payload."""
    try:
        sys.stderr.write('om-browser-native: ' + text + '\n')
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def refusal(code, message, **extra):
    return dict({'ok': False, 'code': code, 'message': message}, **extra)


def check(msg):
    """(op, the controller request, None) for an allowed message, or (op, None, a refusal)."""
    op = msg.get('op')
    if op not in OPS:
        return None, None, refusal('refused', 'not an operation of this host')
    want = OPS[op]
    fields = set(msg) - {'id', 'op'}
    if fields != set(want):
        return op, None, refusal('refused', op + ' takes exactly ' + ', '.join(sorted(want)) + '.')
    for name in sorted(fields):
        if not want[name](msg[name]):
            return op, None, refusal('refused', op + ': ' + name + ' is not valid.')
    return op, dict({'v': 1, 'op': op}, **{k: msg[k] for k in fields}), None


def trusted(sock):
    """Whether the controller socket is served by root (socket activation) or by the owner, this host's uid."""
    uid = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))[1]
    return uid in (0, os.getuid())


def _recv(sock, limit):
    data = b''
    while not data.endswith(b'\n'):
        chunk = sock.recv(65536)
        if not chunk:
            break
        data += chunk
        if len(data) > limit:
            raise ValueError('reply over ' + str(limit) + ' bytes')
    return data


def forward(request, path=None, timeout=None):
    """The controller's reply object, or a refusal: `unavailable` when it is not reachable, not root's or
    the owner's, slow or malformed."""
    op = request['op']
    if path is None:
        try:
            path = str(instance_from_self().control_socket)
        except (OSError, ValueError):
            return refusal('unavailable', 'OM Browser native host has no recognized instance.')
    data = (json.dumps(request, separators=(',', ':')) + '\n').encode('ascii')
    if len(data) > MAX_REQUEST:
        return refusal('refused', 'the request is too large.')
    sent = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout or TIMEOUT)
            s.connect(path)
            if not trusted(s):
                log(op + ': the controller socket is not served by root or the owner; nothing sent')
                return refusal('unavailable', instances.prose('OM Browser\'s controller is not available.'))
            s.sendall(data)
            sent = True
            s.shutdown(socket.SHUT_WR)
            raw = _recv(s, MAX_REPLY)
    except OSError as e:
        log(op + ': controller ' + ('did not answer' if sent else 'unreachable') + ' (' + type(e).__name__ + ')')
        return refusal('unavailable', instances.prose('OM Browser\'s controller is not available.'))
    except ValueError as e:
        log(op + ': controller reply refused (' + str(e) + ')')
        return refusal('unavailable', instances.prose('OM Browser\'s controller answered something malformed.'))
    finally:
        data = request = None
    try:
        reply = json.loads(raw.decode('utf-8'))
    except ValueError:
        log(op + ': controller reply is not JSON (' + str(len(raw)) + ' bytes)')
        return refusal('unavailable', instances.prose('OM Browser\'s controller answered something malformed.'))
    if not isinstance(reply, dict) or not isinstance(reply.get('ok'), bool):
        log(op + ': controller reply has no ok')
        return refusal('unavailable', instances.prose('OM Browser\'s controller answered something malformed.'))
    return shape(op, reply)


def shape(op, reply):
    """The reply the extension gets: the listed fields of an ok reply, or a refusal with a fixed code."""
    if not reply['ok']:
        code = reply.get('code') if reply.get('code') in CODES else 'refused'
        message = reply.get('message') if isinstance(reply.get('message'), str) else ''
        log(op + ': ' + code)
        return refusal(code, CONTROL.sub(' ', message)[:300])
    out = {'ok': True}
    for name in REPLY[op]:
        if name in reply:
            out[name] = reply[name]
    return out


def handle(body, path=None):
    """The reply to one framed message body."""
    try:
        msg = json.loads(body.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        log('a message is not UTF-8 JSON (' + str(len(body)) + ' bytes)')
        return refusal('refused', 'not a JSON object.')
    if not isinstance(msg, dict):
        log('a message is not a JSON object')
        return refusal('refused', 'not a JSON object.')
    ident = msg.get('id')
    if not (type(ident) is int and 0 <= ident <= MAX_ID):
        return refusal('refused', 'id must be an integer.')
    op, request, refused = check(msg)
    msg = body = None
    if refused:
        log((op or 'an unknown op') + ': refused by the host')
        return dict(refused, id=ident)
    reply = forward(request, path)
    request = None
    return dict(reply, id=ident)


def frame(reply):
    """The reply as Chrome's framing; one too large for Chrome is replaced by a refusal."""
    data = json.dumps(reply, separators=(',', ':')).encode('ascii')
    if len(data) > MAX_OUT:
        log('a reply of ' + str(len(data)) + ' bytes is over Chrome\'s limit')
        data = json.dumps(dict(refusal('refused', 'the reply is too large.'), id=reply.get('id')),
                          separators=(',', ':')).encode('utf-8')
    return struct.pack('<I', len(data)) + data


def _read(fd, n):
    data = b''
    while len(data) < n:
        chunk = os.read(fd, n - len(data))
        if not chunk:
            break
        data += chunk
    return data


def _write(fd, data):
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def serve(stdin=0, stdout=1, path=None) -> int:
    """Answer framed messages until stdin closes: 0 at a message boundary, 1 for a broken frame."""
    while True:
        header = _read(stdin, 4)
        if not header:
            return 0
        if len(header) < 4:
            log('stdin closed inside a message header')
            return 1
        length = struct.unpack('<I', header)[0]
        if length > MAX_IN:
            log('a message of ' + str(length) + ' bytes is over the 1 MiB limit; stopping')
            return 1
        body = _read(stdin, length)
        if len(body) < length:
            log('stdin closed inside a message')
            return 1
        reply = handle(body, path)
        body = None
        try:
            _write(stdout, frame(reply))
        except OSError:
            return 0                  # Chrome closed the port
        finally:
            reply = None


def instance_from_self(proc=pathlib.Path('/proc')):
    """The browser unit containing this native host fixes its instance; environment and messages cannot select it."""
    instance = instances.from_cgroup((pathlib.Path(proc) / 'self/cgroup').read_text().strip())
    if instance is None:
        raise ValueError('Native host is outside a recognized browser unit.')
    return instance


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] != CALLER:
        log('started for ' + (repr(argv[0][:80]) if argv else 'no caller') + '; this host serves only ' + CALLER)
        return 2
    try:
        instance = instance_from_self()
    except (OSError, ValueError):
        log('refused: no recognized browser instance in the native host cgroup')
        return 2
    with instances.selected(instance):
        return serve(path=str(instance.control_socket))
