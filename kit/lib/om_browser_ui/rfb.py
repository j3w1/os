"""The RFB proxy behind /ws/vnc: a viewer's WebSocket to TigerVNC's Unix socket, with server-side read-only.

The server-to-client direction is relayed byte for byte. The client-to-server direction is parsed message by
message (RFB 3.8, docs/browser/BROWSER-UI.md has the table): messages that only shape what the viewer receives are
always forwarded; messages that act on the desktop (keys, pointer, clipboard, desktop size, ...) are forwarded
only while the owner holds control, asked again for every such message, so a takeover by an agent stops input
at the next message. The one exception: the release of a key this viewer pressed while it had control, so a key the
owner held when control ended (a latched Ctrl) does not stay down for the agents. SetDesktopSize needs more (#526):
Browser (relay's `resize`), the viewer's own SetEncodings announcing ExtendedDesktopSize, and
it is clamped to one screen of DESKTOP_WIDTH x DESKTOP_HEIGHT; without them it is dropped and the viewer stays.
Anything else the parser does not know closes that viewer; it is never forwarded. The noVNC view-only flag is only
what the page shows; this is the enforcement.

`ClientFilter` is the parser and `HeldKeys` the exception, with no I/O; `relay()` puts them between a WebSocket and
the VNC socket.
"""
from __future__ import annotations

import asyncio
import logging
import re
import struct

import om_ws

log = logging.getLogger('om_browser_ui')

VNC_SOCKET = '/run/om-browser/vnc.sock'
#: The largest clipboard message accepted from a viewer; TigerVNC itself drops more than its MaxCutText.
MAX_CUT_TEXT = 4 * 1024 * 1024
#: The largest WebSocket message accepted from a viewer (a clipboard message and its header fit).
MAX_CLIENT_MESSAGE = MAX_CUT_TEXT + 64
VERSION = re.compile(rb'RFB 003\.00[78]\n\Z')
SECURITY_NONE = 1

# Pseudo-encodings removed from SetEncodings, so the server never switches on a client message whose length
# depends on state this parser would have to read from the server's stream.
STRIPPED_ENCODINGS = {
    -316: 'ExtendedMouseButtons',   # makes a PointerEvent 6 or 7 bytes by a flag the server confirms
    -305: 'gii',                    # General Input Interface: input messages of type 253
    -259: 'QEMU audio',             # QEMU client messages of subtype 1
}

# Extended clipboard (ClientCutText with a negative length): the action bits of its flags word, and its formats.
CLIP_CAPS, CLIP_REQUEST, CLIP_PEEK, CLIP_NOTIFY, CLIP_PROVIDE = 1 << 24, 1 << 25, 1 << 26, 1 << 27, 1 << 28
CLIP_ACTIONS = 0xFF000000
CLIP_FORMATS = 0x0000FFFF
CLIP_TEXT = 1
#: The extended clipboard pseudo-encoding (0xc0a1e5ce). Without it Xvnc pushes its clipboard to the viewer as plain
#: text at every change, and with it but no capabilities from the viewer it assumes unsolicited text up to 20 MiB.
EXTENDED_CLIPBOARD = -1063131698
#: The viewer's capabilities this filter sends after every SetEncodings: text, every action, no unsolicited data.
#: Xvnc then only notifies a change, and sends the text when the viewer requests it, which needs control.
CLIPBOARD_CAPS = struct.pack('>BxxxiII', 6, -8, CLIP_CAPS | CLIP_REQUEST | CLIP_PEEK | CLIP_NOTIFY | CLIP_PROVIDE | CLIP_TEXT, 0)
#: Sent to the server with the viewer's ClientInit, before anything of the viewer's: Raw (the default) and the
#: extended clipboard, then CLIPBOARD_CAPS. So Xvnc never pushes its clipboard to a viewer, not even one that sends no
#: SetEncodings of its own (VIEWER13-1).
NEGOTIATION = struct.pack('>BxHii', 2, 2, 0, EXTENDED_CLIPBOARD) + CLIPBOARD_CAPS

#: The ExtendedDesktopSize pseudo-encoding. Xvnc (TigerVNC 1.16.2) crashes, signal 11 in writeDesktopSize, on a
#: SetDesktopSize from a client that did not announce it, so a viewer's SetDesktopSize needs it in its own SetEncodings.
EXTENDED_DESKTOP_SIZE = -308
#: The desktop sizes a viewer may ask for on Browser (#526): at least 500 px wide (a phone's width), at most 2560x1440.
DESKTOP_WIDTH = (500, 2560)
DESKTOP_HEIGHT = (300, 1440)

#: Message type: (name, always forwarded). The lengths are in ClientFilter._message.
MESSAGES = {
    0: ('SetPixelFormat', True),
    2: ('SetEncodings', True),
    3: ('FramebufferUpdateRequest', True),
    4: ('KeyEvent', False),
    5: ('PointerEvent', False),
    6: ('ClientCutText', False),        # extended caps is forwarded always, as CLIPBOARD_CAPS (see _clipboard)
    150: ('EnableContinuousUpdates', True),
    248: ('ClientFence', True),
    250: ('xvp', False),
    251: ('SetDesktopSize', False),     # dropped unless resize and ExtendedDesktopSize (see _desktop_size)
    255: ('QEMUExtendedKeyEvent', False),
}


class Violation(Exception):
    """The viewer sent something this proxy does not forward: the viewer is closed."""


class ClientFilter:
    """Incremental parser of the client-to-server RFB stream.

    feed() adds bytes; items() returns the complete units so far as (kind, bytes, name): kind 'pass' is
    forwarded as is, 'input' only while the owner holds control, 'drop' never (a SetDesktopSize this viewer may not
    send: `resize` false by default, or no ExtendedDesktopSize announced). A Violation means: close
    this viewer.
    The handshake must be RFB 3.7 or 3.8 with security type None; the ClientInit shared flag is forced to 1,
    so one viewer can never ask the server to disconnect the others, and NEGOTIATION follows it."""

    def __init__(self, max_cut_text=MAX_CUT_TEXT, resize=False):
        self.buf = bytearray()
        self.stage = 'version'
        self.max_cut_text = max_cut_text
        self.resize = resize is True
        self.extended_desktop_size = False      # the viewer's last SetEncodings announced EXTENDED_DESKTOP_SIZE

    def feed(self, data: bytes) -> None:
        self.buf += data

    def items(self) -> list:
        out = []
        while True:
            item = self._next()
            if item is None:
                if len(self.buf) > self.max_cut_text + 64:
                    raise Violation('more unparsed data than any message holds')
                return out
            out.append(item)

    def _take(self, n):
        data = bytes(self.buf[:n])
        del self.buf[:n]
        return data

    def _next(self):
        b = self.buf
        if self.stage == 'version':
            if len(b) < 12:
                return None
            data = self._take(12)
            if not VERSION.match(data):
                raise Violation('not an RFB 3.7 or 3.8 version')
            self.stage = 'security'
            return 'pass', data, 'ProtocolVersion'
        if self.stage == 'security':
            if len(b) < 1:
                return None
            data = self._take(1)
            if data[0] != SECURITY_NONE:
                raise Violation('a security type other than None')
            self.stage = 'init'
            return 'pass', data, 'SecurityType'
        if self.stage == 'init':
            if len(b) < 1:
                return None
            self._take(1)
            self.stage = 'messages'
            return 'pass', b'\x01' + NEGOTIATION, 'ClientInit'
        return self._message()

    def _message(self):
        b = self.buf
        if not b:
            return None
        kind = b[0]
        if kind not in MESSAGES:
            raise Violation('unknown message type ' + str(kind))
        name, always = MESSAGES[kind]
        if kind == 0:
            n = 20
        elif kind == 2:
            if len(b) < 4:
                return None
            n = 4 + 4 * struct.unpack('>H', b[2:4])[0]
        elif kind in (3, 150):
            n = 10
        elif kind == 4:
            n = 8
        elif kind == 5:
            n = 6
        elif kind == 6:
            if len(b) < 8:
                return None
            length = struct.unpack('>i', b[4:8])[0]
            size = abs(length)
            if size > self.max_cut_text:
                raise Violation('a clipboard message over ' + str(self.max_cut_text) + ' bytes')
            n = 8 + size
            if len(b) < n:
                return None
            if length < 0:
                always, clipboard = self._clipboard(bytes(b[8:n]))
        elif kind == 248:
            if len(b) < 9:
                return None
            if b[8] > 64:
                raise Violation('a fence payload over 64 bytes')
            n = 9 + b[8]
        elif kind == 250:
            n = 4
        elif kind == 251:
            if len(b) < 8:
                return None
            n = 8 + 16 * b[6]
        else:                                   # 255: QEMU client message
            if len(b) < 2:
                return None
            if b[1] != 0:
                raise Violation('a QEMU client message other than the extended key event')
            n = 12
        if len(b) < n:
            return None
        data = self._take(n)
        if kind == 2:
            self.extended_desktop_size = EXTENDED_DESKTOP_SIZE in struct.unpack('>' + 'i' * ((n - 4) // 4), data[4:])
            data = strip_encodings(data) + CLIPBOARD_CAPS
        elif kind == 251:
            data = self._desktop_size(data)
            if data is None:
                return 'drop', b'', name
        elif kind == 6 and data[4] & 0x80:      # a negative length: the extended clipboard
            data = CLIPBOARD_CAPS if clipboard is None else data[:8] + clipboard
        return ('pass' if always else 'input'), data, name

    def _desktop_size(self, message):
        """The SetDesktopSize forwarded (with control) for this one, or None: dropped. Forwarded only with resize and
        after ExtendedDesktopSize, as one screen at the origin, with the first screen's id and flags (the id Xvnc gave
        it), its size the message's clamped to DESKTOP_WIDTH x DESKTOP_HEIGHT."""
        if not (self.resize and self.extended_desktop_size) or message[6] == 0:
            return None
        width, height = struct.unpack('>HH', message[2:6])
        screen, flags = struct.unpack('>I', message[8:12])[0], struct.unpack('>I', message[20:24])[0]
        width = min(max(width, DESKTOP_WIDTH[0]), DESKTOP_WIDTH[1])
        height = min(max(height, DESKTOP_HEIGHT[0]), DESKTOP_HEIGHT[1])
        return (struct.pack('>BxHHBx', 251, width, height, 1)
                + struct.pack('>IHHHHI', screen, 0, 0, width, height, flags))

    @staticmethod
    def _clipboard(payload):
        """Extended clipboard: (always forwarded, the payload forwarded). Caps, what the viewer supports, is always
        forwarded, but as CLIPBOARD_CAPS whatever the viewer sent: text, every action, no unsolicited data. Without
        notify among a viewer's actions Xvnc sends a change at once, as plain text or a provide (R447B-1), so the
        viewer's own actions and sizes never reach it; noVNC sends exactly CLIPBOARD_CAPS. Notify and provide put the viewer's
        clipboard into the desktop; request and peek ask for the desktop's, which the viewer writes to the owner's
        device (4.4.6). All four need control. With NEGOTIATION after ClientInit, the extended clipboard in every
        SetEncodings and CLIPBOARD_CAPS after it, Xvnc sends the desktop's text only on a request, so nothing an
        agent copies reaches a viewer without control, even before the page learns control ended (DELTA11B-1,
        DELTA12A-2, VIEWER13-1)."""
        if len(payload) < 4:
            raise Violation('an extended clipboard message without flags')
        flags = struct.unpack('>I', payload[:4])[0]
        actions = flags & CLIP_ACTIONS
        if actions & CLIP_CAPS:
            sizes = 4 * bin(flags & CLIP_FORMATS).count('1')
            if len(payload) != 4 + sizes:
                raise Violation('extended clipboard capabilities of the wrong length')
            return True, None
        if actions not in (CLIP_REQUEST, CLIP_PEEK, CLIP_NOTIFY, CLIP_PROVIDE):
            raise Violation('an extended clipboard message with no single known action')
        return False, payload


def key_of(data: bytes):
    """(key, down) for a KeyEvent or a QEMU extended key event, None for any other message. The key is what a
    release must repeat of its press: the keysym, and for the QEMU event the keycode too."""
    if data[0] == 4:
        return ('KeyEvent', struct.unpack('>I', data[4:8])[0]), data[1] != 0
    if data[0] == 255:
        down, keysym, keycode = struct.unpack('>HII', data[2:12])
        return ('QEMUExtendedKeyEvent', keysym, keycode), down != 0
    return None


class HeldKeys:
    """The keys one viewer pressed while it had control and has not released yet. Once control ends, their releases
    are the only input of that viewer still forwarded, each once, so a key the owner held (a latched Ctrl) does not
    stay down for the agents; a release cannot type anything."""

    def __init__(self):
        self.keys = set()

    def admit(self, data: bytes, allowed: bool) -> bool:
        """Whether this input message goes to the desktop, `allowed` being whether the owner holds control now."""
        key = key_of(data)
        if allowed:
            if key:
                (self.keys.add if key[1] else self.keys.discard)(key[0])
            return True
        if key and not key[1] and key[0] in self.keys:
            self.keys.discard(key[0])
            return True
        return False


def strip_encodings(message: bytes) -> bytes:
    """SetEncodings without STRIPPED_ENCODINGS, the order of the rest kept, and with EXTENDED_CLIPBOARD (noVNC asks
    for it already)."""
    count = struct.unpack('>H', message[2:4])[0]
    encodings = struct.unpack('>' + 'i' * count, message[4:4 + 4 * count])
    kept = [e for e in encodings if e not in STRIPPED_ENCODINGS]
    if EXTENDED_CLIPBOARD not in kept:
        if len(kept) == 65535:
            raise Violation('too many requested encodings')
        kept.append(EXTENDED_CLIPBOARD)
    return message[:2] + struct.pack('>H', len(kept)) + struct.pack('>' + 'i' * len(kept), *kept)


async def open_vnc(path=None):
    return await asyncio.open_unix_connection(path or VNC_SOCKET, limit=1 << 20)


async def relay(ws: om_ws.AsyncConnection, has_control, connect=open_vnc, *, resize=False, send_timeout=None,
                admit=None, quiet_timeout=None) -> dict:
    """Relay one viewer until either side ends. `has_control` is an async callable asked before every input
    message; `resize` is whether this desktop takes the viewer's SetDesktopSize (disabled by default). `admit` checks the viewer session before a batch goes upstream and receives whether it contains
    authorized input. `quiet_timeout` bounds the wait for bytes from a Phone stream. On that timeout the caller
    retires its attachment before closing the WebSocket. Returns nonsecret counts: forwarded and dropped input,
    releases forwarded after control ended, resizes dropped, and why the viewer ended."""
    counts = {'input_forwarded': 0, 'input_dropped': 0, 'released_after_control': 0, 'resize_dropped': 0,
              'ended': 'closed'}
    try:
        reader, writer = await connect()
    except OSError:
        counts['ended'] = 'vnc_unavailable'
        await ws.close(om_ws.INTERNAL, 'the desktop is not available')
        return counts
    parser = ClientFilter(resize=resize)
    held = HeldKeys()

    async def upstream():
        while True:
            message = await ws.recv()
            if message is None:
                return
            if isinstance(message, str):
                raise Violation('a text message')
            parser.feed(message)
            out = bytearray()
            activity = False
            for kind, data, _name in parser.items():
                if kind == 'drop':
                    counts['resize_dropped'] += 1
                    continue
                if kind == 'input':
                    try:
                        allowed = await has_control()
                    except Exception as e:      # control cannot be asked: no input (fail closed)
                        log.warning('ui: control check failed (%s); input dropped', type(e).__name__)
                        allowed = False
                    if not held.admit(data, allowed):
                        counts['input_dropped'] += 1
                        continue
                    counts['input_forwarded' if allowed else 'released_after_control'] += 1
                    activity |= allowed
                out += data
            if out:
                if admit is not None:
                    admit(activity)
                writer.write(out)
                await writer.drain()

    async def downstream():
        while True:
            idle = asyncio.timeout(quiet_timeout)
            try:
                async with idle:
                    data = await reader.read(1 << 16)
            except TimeoutError:
                if not idle.expired():
                    raise
                return 'stream_idle'
            if not data:
                return 'vnc_closed'
            async with asyncio.timeout(send_timeout):
                await ws.send(data)

    tasks = [asyncio.ensure_future(upstream()), asyncio.ensure_future(downstream())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            error = task.exception()
            if isinstance(error, Violation):
                counts['ended'] = 'refused: ' + str(error)
                log.warning('ui: viewer closed: %s', error)
                await ws.close(om_ws.POLICY, 'refused')
            elif isinstance(error, om_ws.ProtocolError):
                counts['ended'] = 'websocket_error'
            elif isinstance(error, (ConnectionError, OSError)):
                counts['ended'] = 'connection_lost'
            elif error is not None:
                raise error
            elif task is tasks[1]:
                counts['ended'] = task.result()
    finally:
        for task in tasks:
            task.cancel()
        try:
            # Once the session ends, discard queued input even if graceful cleanup already started.
            if asyncio.current_task().cancelling() or counts['ended'] == 'stream_idle':
                writer.transport.abort()
            else:
                writer.close()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
            if not ws.closed and counts['ended'] != 'stream_idle':
                await ws.close(om_ws.GOING_AWAY if counts['ended'] == 'vnc_closed' else om_ws.NORMAL)
        except asyncio.CancelledError:
            writer.transport.abort()
            raise
    return counts
