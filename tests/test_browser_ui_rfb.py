"""The private UI's RFB proxy (ce_browser_ui.rfb) after control ends, mocked: a stand-in WebSocket and a socket pair
for the desktop, no browser, no network.

What must hold (DELTAB-7, FINALB-18): once the owner's control ends, the only input of a viewer still forwarded is
the release of a key that viewer pressed while it had control, each once. An auto-repeat key-down of a key the viewer
still holds is a press: it is dropped, so the owner's held key never keeps typing into an agent's session, and its
release still goes through afterwards.

LiveClipboardGateTests (CE_LIVE_TESTS=1) runs a scratch Xvnc instead: without control no viewer gets an agent's
copy, whatever it negotiates (DELTA12A-2).
"""
import asyncio
import os
import pathlib
import select
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import unittest
import zlib

import support  # noqa: F401  (kit/lib on the path)
import ce_browser_launch
from celive import requires_live
from ce_browser_ui import rfb

HANDSHAKE = b'RFB 003.008\n' + b'\x01' + b'\x00'
CTRL, A = 0xffe3, 0x61


def key_event(down, keysym):
    return struct.pack('>BBHI', 4, down, 0, keysym)


def qemu_key(down, keysym, keycode):
    return struct.pack('>BBHII', 255, 0, down, keysym, keycode)


def fb_request(incremental=1):
    return struct.pack('>BBHHHH', 3, incremental, 0, 0, 1024, 768)


class EncodingLimitTests(unittest.TestCase):
    def test_the_clipboard_extension_cannot_overflow_the_count(self):
        request = struct.pack('>BxH', 2, 65535) + struct.pack('>i', 0) * 65535
        with self.assertRaises(rfb.Violation):
            rfb.strip_encodings(request)


class HeldKeyTests(unittest.TestCase):
    def test_an_auto_repeat_press_after_control_ends_is_dropped_and_the_release_still_passes(self):
        for name, down, up in (('KeyEvent', key_event(1, CTRL), key_event(0, CTRL)),
                               ('QEMU', qemu_key(1, A, 30), qemu_key(0, A, 30))):
            with self.subTest(name):
                held = rfb.HeldKeys()
                self.assertTrue(held.admit(down, True))
                self.assertTrue(held.admit(down, True), 'with control, auto-repeat passes')
                for _ in range(3):
                    self.assertFalse(held.admit(down, False), 'after control ends, an auto-repeat press is dropped')
                self.assertTrue(held.admit(up, False), 'its release still passes')
                self.assertFalse(held.admit(up, False), 'once')
                self.assertFalse(held.admit(down, False))


class FakeSocket:
    """The viewer's side of /ws/vnc: the messages it sends, then the end of the connection."""

    def __init__(self, messages):
        self.queue = asyncio.Queue()
        for m in list(messages) + [None]:
            self.queue.put_nowait(m)
        self.closed = False

    async def recv(self):
        return await self.queue.get()

    async def send(self, data):
        pass

    async def close(self, code=1000, reason='', timeout=2.0):
        self.closed = True


class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def relay(self, steps, resize=False):
        """Run one viewer through rfb.relay; steps are (owner has control, bytes the viewer sends). Returns what
        reached the desktop's socket and the relay's counts. resize is the relay's own (True on Browser)."""
        ours, desktop = socket.socketpair()
        self.addCleanup(desktop.close)
        answers = []
        control = []
        messages = [HANDSHAKE]
        for allowed, data in steps:
            messages.append(data)
            control += [allowed] * len(rfb_items(data, resize))

        async def has_control():
            answers.append(control.pop(0) if control else False)
            return answers[-1]

        async def connect():
            return await asyncio.open_unix_connection(sock=ours)
        counts = await asyncio.wait_for(rfb.relay(FakeSocket(messages), has_control, connect, resize=resize), 10)
        desktop.setblocking(False)
        received = b''
        while True:
            try:
                chunk = desktop.recv(65536)
            except BlockingIOError:
                break
            if not chunk:
                break
            received += chunk
        start = b'RFB 003.008\n\x01\x01' + rfb.NEGOTIATION     # the handshake, then the proxy's clipboard negotiation
        self.assertEqual(received[:len(start)], start)
        return received[len(start):], counts

    async def test_the_desktop_never_gets_an_auto_repeat_press_after_control_ends(self):
        """FINALB-18: the owner holds Ctrl when control ends elsewhere; the viewer's keyboard keeps repeating it."""
        received, counts = await self.relay([
            (True, key_event(1, CTRL) + fb_request(0)),
            (False, key_event(1, CTRL) + key_event(1, CTRL) + qemu_key(1, A, 30)),
            (False, key_event(0, CTRL) + key_event(1, CTRL) + fb_request(1)),
        ])
        self.assertEqual(received, key_event(1, CTRL) + fb_request(0) + key_event(0, CTRL) + fb_request(1))
        self.assertEqual((counts['input_forwarded'], counts['released_after_control'], counts['input_dropped']),
                         (1, 1, 4))



def set_encodings(*encodings):
    return struct.pack('>BxH', 2, len(encodings)) + b''.join(struct.pack('>i', e) for e in encodings)


def set_desktop_size(width, height, screens=((0x6b8b4567, 0, 0, None, None, 0),)):
    """SetDesktopSize as noVNC sends it: one screen, the id the server gave (a screen's None size is the message's)."""
    body = b''.join(struct.pack('>IHHHHI', sid, x, y, width if w is None else w, height if h is None else h, flags)
                    for sid, x, y, w, h, flags in screens)
    return struct.pack('>BxHHBx', 251, width, height, len(screens)) + body


EXTENDED_DESKTOP_SIZE = -308


class DesktopSizeTests(unittest.TestCase):
    """#526 slice 3: SetDesktopSize reaches the desktop only from a viewer with control, on Browser (resize=True: the
    UI server enables resizing for Browser), after that viewer's own
    SetEncodings announced ExtendedDesktopSize (-308), clamped to one screen of 500..2560 x 300..1440. Without -308,
    Xvnc 1.16.2 crashes (writeDesktopSize, signal 11) on a SetDesktopSize, so the message is dropped, never forwarded."""

    def units(self, data, resize=True):
        f = rfb.ClientFilter(resize=resize)
        f.feed(HANDSHAKE + data)
        return [(kind, out, name) for kind, out, name in f.items()[3:]]

    def sizes(self, data, resize=True):
        """(width, height, screens) of every SetDesktopSize forwarded as input."""
        out = []
        for kind, message, name in self.units(data, resize):
            if name == 'SetDesktopSize' and kind == 'input':
                width, height, count = struct.unpack('>xxHHBx', message[:8])
                screens = [struct.unpack('>IHHHHI', message[8 + 16 * i:24 + 16 * i]) for i in range(count)]
                self.assertEqual(len(message), 8 + 16 * count)
                out.append((width, height, screens))
        return out

    def test_a_resize_on_browser_after_extended_desktop_size_is_forwarded_as_input(self):
        got = self.units(set_encodings(0, EXTENDED_DESKTOP_SIZE) + set_desktop_size(1280, 720))
        self.assertEqual([(k, n) for k, _, n in got], [('pass', 'SetEncodings'), ('input', 'SetDesktopSize')])
        self.assertEqual(got[1][1], set_desktop_size(1280, 720))

    def test_the_size_is_clamped_to_one_screen_of_500_to_2560_by_300_to_1440(self):
        for asked, kept in (((390, 700), (500, 700)), ((3840, 2160), (2560, 1440)), ((800, 120), (800, 300)),
                            ((1, 1), (500, 300)), ((2560, 1440), (2560, 1440)), ((500, 300), (500, 300))):
            with self.subTest(asked):
                got = self.sizes(set_encodings(EXTENDED_DESKTOP_SIZE) + set_desktop_size(*asked))
                self.assertEqual(got, [(*kept, [(0x6b8b4567, 0, 0, *kept, 0)])])

    def test_several_screens_become_the_first_ones_id_at_the_origin(self):
        two = set_desktop_size(2000, 800, screens=((7, 0, 0, 1000, 800, 1), (8, 1000, 0, 1000, 800, 0)))
        self.assertEqual(self.sizes(set_encodings(EXTENDED_DESKTOP_SIZE) + two), [(2000, 800, [(7, 0, 0, 2000, 800, 1)])])

    def test_without_extended_desktop_size_a_resize_is_dropped(self):
        for name, encodings in (('no SetEncodings', b''), ('without -308', set_encodings(0, -223)),
                                ('-308 withdrawn', set_encodings(EXTENDED_DESKTOP_SIZE) + set_encodings(0))):
            with self.subTest(name):
                got = self.units(encodings + set_desktop_size(1280, 720) + fb_request())
                self.assertEqual([(k, n) for k, _, n in got if n != 'SetEncodings'],
                                 [('drop', 'SetDesktopSize'), ('pass', 'FramebufferUpdateRequest')])

    def test_disabled_resize_and_the_default_never_forward_a_resize(self):
        data = set_encodings(EXTENDED_DESKTOP_SIZE) + set_desktop_size(1280, 720) + fb_request()
        for resize in (False, None):
            with self.subTest(resize=resize):
                self.assertEqual([k for k, _, n in self.units(data, resize) if n == 'SetDesktopSize'], ['drop'])
        f = rfb.ClientFilter()
        f.feed(HANDSHAKE + data)
        self.assertEqual([k for k, _, n in f.items() if n == 'SetDesktopSize'], ['drop'], 'fail closed by default')

    def test_a_resize_with_no_screen_is_dropped(self):
        empty = struct.pack('>BxHHBx', 251, 1280, 720, 0)
        self.assertEqual([k for k, _, n in self.units(set_encodings(EXTENDED_DESKTOP_SIZE) + empty)
                          if n == 'SetDesktopSize'], ['drop'])


class RelayResizeTests(unittest.IsolatedAsyncioTestCase):
    relay = RelayTests.relay

    async def test_without_extended_desktop_size_a_resize_never_reaches_the_desktop(self):
        """The Xvnc crash (signal 11 in writeDesktopSize) needs a SetDesktopSize from a client without -308: none
        is ever sent to it, with control, on Browser."""
        received, counts = await self.relay([(True, set_encodings(0) + set_desktop_size(1280, 720) + fb_request())],
                                            resize=True)
        self.assertEqual(received, rfb.strip_encodings(set_encodings(0)) + rfb.CLIPBOARD_CAPS + fb_request())
        self.assertEqual((counts['input_forwarded'], counts['resize_dropped']), (0, 1))

    async def test_on_browser_with_control_the_clamped_resize_reaches_the_desktop(self):
        encodings = set_encodings(0, EXTENDED_DESKTOP_SIZE)
        received, counts = await self.relay([(True, encodings + set_desktop_size(390, 700))], resize=True)
        self.assertEqual(received, rfb.strip_encodings(encodings) + rfb.CLIPBOARD_CAPS + set_desktop_size(500, 700))
        self.assertEqual((counts['input_forwarded'], counts['resize_dropped']), (1, 0))

    async def test_without_control_or_with_resize_disabled_a_resize_never_reaches_the_desktop(self):
        encodings = set_encodings(0, EXTENDED_DESKTOP_SIZE)
        for allowed, resize in ((False, True), (True, False)):
            with self.subTest(control=allowed, resize=resize):
                received, _ = await self.relay([(allowed, encodings + set_desktop_size(1280, 720))], resize=resize)
                self.assertEqual(received, rfb.strip_encodings(encodings) + rfb.CLIPBOARD_CAPS)


class ViewerWiringTests(unittest.IsolatedAsyncioTestCase):
    """The UI server's /ws/vnc gives the relay resize=True on Browser (#526 slice 3)."""

    async def test_browser_resizes(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        import ce_browser_instances as instances
        from ce_browser_ui import server
        settings = {'schema_version': 1, 'owner_login': 'owner@example.com', 'origin': 'https://dev.example.ts.net',
                    'port': 443, 'frame_ancestors': [], 'self_addresses': ['127.0.0.1'], 'refused_peers': {}}
        for instance, doc, resize in ((instances.MAIN, settings, True),):
            with self.subTest(instance.name):
                app = server.App(SimpleNamespace(owner_has_control=AsyncMock(return_value=False)), doc, instance=instance)
                app.upgrade = AsyncMock(return_value=FakeSocket([]))
                with patch.object(rfb, 'relay', AsyncMock(return_value={'ended': 'closed', 'input_forwarded': 0,
                                                                        'input_dropped': 0, 'released_after_control': 0,
                                                                        'resize_dropped': 0})) as relay:
                    await app.ws_vnc(None, None, {})
                self.assertIs(relay.call_args.kwargs['resize'], resize)


def rfb_items(data, resize=False):
    """How many input messages (each asks has_control once) a run of client messages holds."""
    f = rfb.ClientFilter(resize=resize)
    f.feed(HANDSHAKE + data)
    return [kind for kind, _, _ in f.items()[3:] if kind == 'input']



AGENT_COPY = b'an agent copied this'
EXTENDED_CLIPBOARD = -1063131698      # the extended clipboard pseudo-encoding, 0xc0a1e5ce
TEXT = 1                              # its text format bit


@requires_live
@unittest.skipUnless(shutil.which('Xvnc') and shutil.which('xclip'), 'Xvnc or xclip is not installed')
class LiveClipboardGateTests(unittest.TestCase):
    """A scratch Xvnc with OM Browser's clipboard switches, a viewer behind ClientFilter, and an agent's copy on the
    desktop. Without control no viewer gets the text, whatever it negotiates: the plain clipboard, the extended one
    without capabilities, or capabilities that accept unsolicited text (DELTA12A-2). With control the viewer's request
    gets it."""

    def exchange(self, encodings, caps_limit=None, control=False, copy_first=False, caps_actions=None):
        """What reaches the viewer of the agent's copy: a list of (kind, text) for each clipboard message. encodings None
        sends no SetEncodings (Raw, the default); copy_first puts the copy on the desktop before the viewer connects."""
        switches = [a for a in ce_browser_launch.xvnc_argv() if a in ('-AcceptCutText', '-SendCutText')
                    or a.startswith('-SendPrimary')]
        with tempfile.TemporaryDirectory(prefix='ce-clip-', dir='/tmp') as d:   # a Unix socket path is short
            sock_path = os.path.join(d, 'vnc.sock')
            rd, wr = os.pipe()
            xvnc = subprocess.Popen(['Xvnc', '-displayfd', str(wr), '-nolisten', 'tcp', '-rfbport', '-1', '-rfbunixpath',
                                     sock_path, '-SecurityTypes', 'None', '-AlwaysShared', *switches, '-geometry',
                                     '640x480', '-depth', '24'], pass_fds=(wr,), stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            os.close(wr)
            s = clip = None
            try:
                if not select.select([rd], [], [], 15)[0]:
                    self.fail('Xvnc did not start')
                display = os.read(rd, 64).decode().strip()
                env = {'PATH': os.environ.get('PATH', '/usr/bin'), 'DISPLAY': ':' + display, 'HOME': d}

                def copy():
                    p = subprocess.Popen(['xclip', '-quiet', '-selection', 'clipboard', '-i'], env=env,
                                         stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    p.stdin.write(AGENT_COPY)
                    p.stdin.close()
                    return p
                if copy_first:
                    clip = copy()
                    time.sleep(0.3)
                s = socket.socket(socket.AF_UNIX)
                s.settimeout(5)
                s.connect(sock_path)

                def recv(n):
                    out = b''
                    while len(out) < n:
                        part = s.recv(n - len(out))
                        if not part:
                            raise EOFError('Xvnc closed the viewer')
                        out += part
                    return out

                f = rfb.ClientFilter()

                def send(data):
                    f.feed(data)
                    for kind, out, _ in f.items():
                        if kind == 'pass' or control:
                            s.sendall(out)

                self.assertEqual(recv(12), b'RFB 003.008\n')
                send(b'RFB 003.008\n')
                recv(recv(1)[0])
                send(b'\x01')
                recv(4)
                send(b'\x01')
                init = recv(24)
                recv(struct.unpack('>I', init[20:24])[0])
                if encodings is not None:
                    send(struct.pack('>BxH', 2, len(encodings)) + b''.join(struct.pack('>i', e) for e in encodings))
                if caps_limit is not None:
                    every = rfb.CLIP_REQUEST | rfb.CLIP_PEEK | rfb.CLIP_NOTIFY | rfb.CLIP_PROVIDE
                    flags = rfb.CLIP_CAPS | (every if caps_actions is None else caps_actions) | TEXT
                    send(struct.pack('>BxxxiII', 6, -8, flags, caps_limit))
                time.sleep(0.3)
                if not copy_first:
                    clip = copy()
                got = []
                end = time.monotonic() + 2
                while time.monotonic() < end and select.select([s], [], [], max(0, end - time.monotonic()))[0]:
                    kind = recv(1)[0]
                    if kind == 2:                              # Bell
                        continue
                    self.assertEqual(kind, 3, 'a message other than the clipboard or a bell')
                    recv(3)
                    length = struct.unpack('>i', recv(4))[0]
                    body = recv(abs(length))
                    if length >= 0:
                        got.append(('plain', body))
                        continue
                    action = struct.unpack('>I', body[:4])[0] & rfb.CLIP_ACTIONS
                    if action == rfb.CLIP_PROVIDE:
                        got.append(('provide', zlib.decompressobj().decompress(body[4:])))
                    elif action == rfb.CLIP_NOTIFY:
                        got.append(('notify', b''))
                        # noVNC's answer to a notify: a request, which the filter forwards only under control
                        send(struct.pack('>BxxxiI', 6, -4, rfb.CLIP_REQUEST | TEXT))
                return got
            finally:
                if s:
                    s.close()
                for proc in (clip, xvnc):
                    if proc:
                        proc.terminate()
                        try:
                            proc.wait(10)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()

    def test_no_viewer_gets_an_agents_copy_without_control(self):
        no_notify = rfb.CLIP_REQUEST | rfb.CLIP_PEEK | rfb.CLIP_PROVIDE
        for name, encodings, limit, actions in (('no SetEncodings', None, None, None),
                                                ('plain clipboard', [0], None, None),
                                                ('extended, no capabilities', [0, EXTENDED_CLIPBOARD], None, None),
                                                ('capabilities with unsolicited text', [0, EXTENDED_CLIPBOARD], 1 << 20, None),
                                                ('capabilities with no action', [0, EXTENDED_CLIPBOARD], 0, 0),
                                                ('capabilities with provide only', [0, EXTENDED_CLIPBOARD], 0, rfb.CLIP_PROVIDE),
                                                ('capabilities without notify', [0, EXTENDED_CLIPBOARD], 0, no_notify),
                                                ('no SetEncodings, capabilities without notify', None, 0, no_notify),
                                                ('noVNC', [0, EXTENDED_CLIPBOARD], 0, None)):
            with self.subTest(name):
                got = self.exchange(encodings, limit, caps_actions=actions)
                self.assertFalse([g for g in got if AGENT_COPY in g[1]], got)
                self.assertIn(('notify', b''), got)            # the viewer still learns the clipboard changed

    def test_a_copy_already_on_the_desktop_does_not_reach_a_new_viewer_without_control(self):
        """A characterisation of Xvnc, not a guard of NEGOTIATION (R447A-2): Xvnc never pushes a clipboard that was there
        before the viewer connected, so this holds on 4.4.6 too; the no-SetEncodings case above guards the fix."""
        for name, encodings in (('no SetEncodings', None), ('plain clipboard', [0]), ('noVNC', [0, EXTENDED_CLIPBOARD])):
            with self.subTest(name):
                got = self.exchange(encodings, 0 if encodings and EXTENDED_CLIPBOARD in encodings else None, copy_first=True)
                self.assertFalse([g for g in got if AGENT_COPY in g[1]], got)

    def test_with_control_the_viewers_request_gets_the_desktops_clipboard(self):
        got = self.exchange([0, EXTENDED_CLIPBOARD], 0, control=True)
        self.assertTrue([g for g in got if g[0] == 'provide' and AGENT_COPY in g[1]], got)


@requires_live
@unittest.skipUnless(shutil.which('Xvnc'), 'Xvnc is not installed')
class LiveDesktopSizeTests(unittest.TestCase):
    """A scratch Xvnc with OM Browser's resize switch (#526 slice 3): a SetDesktopSize without ExtendedDesktopSize
    never reaches it (TigerVNC 1.16.2 crashes on one: signal 11 in writeDesktopSize), one after it is clamped and
    applied, and Desktop.restore_size gives the agents 1600x1000 back. Not the live desktop: no Chromium, no openbox."""

    def test_a_viewer_resizes_only_after_extended_desktop_size_and_the_agents_get_1600x1000_back(self):
        from ce_browser_ctl import Config, desktop
        with tempfile.TemporaryDirectory(prefix='ce-size-', dir='/tmp') as d:   # a Unix socket path is short
            sock_path = os.path.join(d, 'vnc.sock')
            rd, wr = os.pipe()
            xvnc = subprocess.Popen(['Xvnc', '-displayfd', str(wr), '-nolisten', 'tcp', '-rfbport', '-1', '-rfbunixpath',
                                     sock_path, '-SecurityTypes', 'None', '-AlwaysShared', '-AcceptSetDesktopSize',
                                     '-geometry', '1600x1000', '-depth', '24'], pass_fds=(wr,),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            os.close(wr)
            try:
                if not select.select([rd], [], [], 15)[0]:
                    self.fail('Xvnc did not start')
                os.read(rd, 64)

                def viewer(messages):
                    """A viewer behind ClientFilter(resize=True) with control: its messages, then one update request
                    answered; returns the size a new viewer then sees."""
                    s = socket.socket(socket.AF_UNIX)
                    s.settimeout(5)
                    s.connect(sock_path)
                    f = rfb.ClientFilter(resize=True)

                    def send(data):
                        f.feed(data)
                        for kind, out, _ in f.items():
                            if kind != 'drop':
                                s.sendall(out)
                    s.recv(12)
                    send(b'RFB 003.008\n')
                    s.recv(s.recv(1)[0])
                    send(b'\x01')
                    s.recv(4)
                    send(b'\x01')
                    time.sleep(0.2)
                    s.recv(65536)
                    send(messages)
                    time.sleep(0.5)
                    s.close()
                    return size_now()

                def size_now():
                    s = socket.socket(socket.AF_UNIX)
                    s.settimeout(5)
                    s.connect(sock_path)
                    s.recv(12)
                    s.sendall(b'RFB 003.008\n')
                    s.recv(s.recv(1)[0])
                    s.sendall(b'\x01')
                    s.recv(4)
                    s.sendall(b'\x01')
                    time.sleep(0.2)
                    init = s.recv(65536)
                    s.close()
                    return struct.unpack('>HH', init[:4])

                resize = struct.pack('>BxHHBx', 251, 390, 700, 1) + struct.pack('>IHHHHI', 0, 0, 0, 390, 700, 0)
                self.assertEqual(viewer(struct.pack('>BxHi', 2, 1, 0) + resize), (1600, 1000))
                self.assertIsNone(xvnc.poll(), 'Xvnc is still running')
                encodings = struct.pack('>BxHii', 2, 2, 0, -308)
                self.assertEqual(viewer(encodings + resize + fb_request(0)), (500, 700), 'clamped to 500 px wide')

                class Scratch(desktop.Desktop):
                    vnc_socket = pathlib.Path(sock_path)

                    async def display_reachable(self, timeout=1.0):
                        return True, None
                result = asyncio.run(Scratch(Config()).restore_size())
                self.assertEqual(result['result'], 'restored', result)
                self.assertEqual(size_now(), (1600, 1000))
                self.assertIsNone(xvnc.poll())
            finally:
                os.close(rd)
                xvnc.terminate()
                try:
                    xvnc.wait(10)
                except subprocess.TimeoutExpired:
                    xvnc.kill()
                    xvnc.wait()


if __name__ == '__main__':
    unittest.main()
