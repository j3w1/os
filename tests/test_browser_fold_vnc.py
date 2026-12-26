"""The phone VNC startup protocol and its cancellable private transport."""
import asyncio
import os
from pathlib import Path
import signal
import socket
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, AsyncMock, Mock, patch

import support  # noqa: F401
from celive import requires_live

from ce_browser_ctl import Config
from ce_browser_ctl.control import Refused, Session
from ce_browser_ctl import fold_rfb as rfb
from ce_browser_ctl.fold import FOLD, FoldPhone, FoldSpec
from ce_browser_ctl.fold_rfb import PIXEL_FORMAT, RAW_ONLY, first_frame, raw_update
from ce_browser_ctl.fold_vnc import FoldVnc
from ce_browser_ctl.phone_view import PhoneView
from ce_browser_ctl.tailnet import open_tailnet


SPEC = FoldSpec('198.51.100.20', 5900, '11111111-1111-4111-8111-111111111111')
SESSION = SimpleNamespace(principal=SimpleNamespace(kind='orca_agent'))
VERSION = b'RFB 003.008\n'
UPGRADE = b'HTTP/1.1 101 Switching Protocols\r\nConnection: upgrade\r\nUpgrade: ts-dial\r\n\r\n'


def saver_encoder_available():
    # These tests only check executable access. They never run the encoder.
    return patch('ce_browser_ctl.fold_vnc.JPEG_ENCODER', sys.executable)


class FirstFrameTests(unittest.IsolatedAsyncioTestCase):
    async def test_hq_allows_for_the_larger_first_picture_without_extending_incremental_timeout(self):
        wire = rfb.CompressedWire(3, 2, 3, 2, PIXEL_FORMAT, (7, -312), profile='hq')
        for full, expected in ((True, rfb.HQ_FIRST_TRANSFER_TIMEOUT), (False, rfb.TRANSFER_TIMEOUT)):
            reader = asyncio.StreamReader()
            downstream = SimpleNamespace(write=Mock(), drain=AsyncMock())
            reader.feed_data(raw_update(0, 0, 3, 2, bytes(24)))
            with patch.object(rfb.asyncio, 'timeout', wraps=asyncio.timeout) as timeout:
                await wire.update(reader, downstream, full=full)
            self.assertEqual(timeout.call_args_list[0].args, (expected,))

    async def test_owner_quality_negotiates_each_scale_and_tight_jpeg_level(self):
        for profile, factor, size, fine in (
                ('lq', 4, (270, 630), -487),
                ('mq', 2, (540, 1260), -467),
                ('hq', 1, (1080, 2520), -442)):
            with self.subTest(profile=profile):
                peer, viewer = asyncio.StreamReader(), asyncio.StreamReader()
                upstream, downstream = (SimpleNamespace(write=Mock(), drain=AsyncMock()) for _ in range(2))
                peer.feed_data(struct.pack('>HH', 1080, 2520) + PIXEL_FORMAT + struct.pack('>I', 1) + b'x')
                if factor > 1:
                    peer.feed_data(struct.pack('>BBHH', 4, 0, *size))
                viewer.feed_data(struct.pack('>BxHiiiBB4H', 2, 3, 7, 16, -312, 3, 0, 0, 0, *size))
                width, height, _, wire = await rfb.request_frame((peer, upstream), (viewer, downstream), 2560, 2560,
                                                                 profile=profile)
                sent = [call.args[0] for call in upstream.write.call_args_list]
                self.assertEqual((width, height), size)
                self.assertEqual(sent[:-1], [struct.pack('>BB2x', 8, factor)] if factor > 1 else [])
                self.assertIn(struct.pack('>i', fine), wire.preferences)
                self.assertEqual(sent[-1][-10:], struct.pack('>BB4H', 3, 0, 0, 0, *size))

    async def test_saver_validates_the_wire_scale_before_requesting_pixels(self):
        peer, viewer = asyncio.StreamReader(), asyncio.StreamReader()
        upstream, downstream = (SimpleNamespace(write=Mock(), drain=AsyncMock()) for _ in range(2))
        peer.feed_data(struct.pack('>HH', 540, 1260) + PIXEL_FORMAT + struct.pack('>I', 1) + b'x')
        peer.feed_data(struct.pack('>BBHH', 4, 0, 270, 630))
        viewer.feed_data(struct.pack('>BxHiiiBB4H', 2, 3, 7, 16, -312, 3, 0, 0, 0, 270, 630))
        width, height, _, wire = await rfb.request_frame((peer, upstream), (viewer, downstream), 2560, 2560,
                                                         profile='saver')
        self.assertEqual((width, height), (270, 630))
        self.assertEqual(upstream.write.call_args_list[0].args, (b'\x08\x02\0\0',))
        offer = upstream.write.call_args_list[1].args[0]
        self.assertIn(struct.pack('>i', -487), offer)
        self.assertEqual(offer[-10:], struct.pack('>BB4H', 3, 0, 0, 0, 270, 630))
        self.assertEqual(wire.profile, 'saver')

    async def test_saver_wrong_scale_ack_never_requests_pixels(self):
        peer, viewer = asyncio.StreamReader(), asyncio.StreamReader()
        upstream, downstream = (SimpleNamespace(write=Mock(), drain=AsyncMock()) for _ in range(2))
        peer.feed_data(struct.pack('>HH', 540, 1260) + PIXEL_FORMAT + struct.pack('>I', 1) + b'x')
        peer.feed_data(struct.pack('>BBHH', 4, 0, 269, 630))
        with self.assertRaises(rfb.ScaleUnavailable):
            await rfb.request_frame((peer, upstream), (viewer, downstream), 2560, 2560, profile='saver')
        upstream.write.assert_called_once_with(b'\x08\x02\0\0')
        downstream.write.assert_not_called()

    async def test_saver_holds_the_next_request_through_the_first_frame_fence(self):
        viewer = asyncio.StreamReader()
        downstream, upstream = (SimpleNamespace(write=Mock(), drain=AsyncMock()) for _ in range(2))
        wire = rfb.CompressedWire(270, 630, 2560, 2560, PIXEL_FORMAT, (7, -312), profile='saver')
        request = struct.pack('>BB4H', 3, 1, 0, 0, 270, 630)
        nonce = b'fixture'
        viewer.feed_data(request + struct.pack('>B3xIB', 248, 1, len(nonce)) + nonce)
        self.assertEqual(await wire.confirm_paint((viewer, downstream), upstream, nonce), request)
        upstream.write.assert_not_called()

    async def test_waits_for_every_byte_of_a_black_update(self):
        reader = asyncio.StreamReader()
        frame = asyncio.create_task(first_frame(reader, 3, 2))
        self.addCleanup(frame.cancel)
        update = raw_update(0, 0, 3, 2, bytes(24))
        reader.feed_data(update[:-1])
        await asyncio.sleep(0)
        self.assertFalse(frame.done())
        reader.feed_data(update[-1:])
        self.assertEqual(await frame, bytes(24))

    async def test_composes_rectangles_and_requires_full_coverage(self):
        rectangle_a = raw_update(0, 0, 2, 2, bytes([1] * 16))[4:]
        rectangle_b = raw_update(2, 0, 1, 2, bytes([2] * 8))[4:]
        header = b'\0\0\0\2'
        reader = asyncio.StreamReader()
        reader.feed_data(header + rectangle_b + rectangle_a)
        self.assertEqual(await first_frame(reader, 3, 2), (bytes([1] * 8) + bytes([2] * 4)) * 2)
        reader = asyncio.StreamReader()
        reader.feed_data(header + rectangle_a + rectangle_a)
        with self.assertRaises(Refused):
            await first_frame(reader, 3, 2)

    async def test_truncated_or_non_raw_first_update_refuses(self):
        raw = raw_update(0, 0, 1, 1, bytes(4))
        for update in (raw[:-1], raw[:12] + struct.pack('>i', 7) + raw[16:]):
            with self.subTest(update=update):
                reader = asyncio.StreamReader()
                reader.feed_data(update)
                reader.feed_eof()
                with self.assertRaises(Refused):
                    await first_frame(reader, 1, 1)


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name)
        accepts = asyncio.Queue()
        server = await asyncio.start_unix_server(lambda r, w: accepts.put_nowait((r, w)), path / 'fake.sock')
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        self.accepts = accepts
        self.broker = SimpleNamespace(call=AsyncMock())
        config = SimpleNamespace(instance=SimpleNamespace(runtime=path), home=path)
        self.upgraded = asyncio.Event()

        async def dial(address, port, *, before_dispatch):
            streams = await open_tailnet(address, port, path=path / 'fake.sock', before_dispatch=before_dispatch)
            self.upgraded.set()
            return streams

        self.vnc = FoldVnc(config, SPEC, self.broker, dial=dial)
        self.addAsyncCleanup(self.vnc.reset)

    async def endpoint(self, *, before_dispatch=lambda: None):
        task = asyncio.create_task(self.vnc.connect(SESSION, before_dispatch=before_dispatch))
        self.addCleanup(task.cancel)
        reader, writer = await asyncio.wait_for(self.accepts.get(), 2)
        self.addAsyncCleanup(writer.wait_closed)
        self.addCleanup(writer.close)
        request = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 2)
        self.assertIn(b'Dial-Host: 198.51.100.20\r\nDial-Port: 5900\r\nDial-Network: tcp\r\n', request)
        return task, reader, writer

    async def test_stop_aborts_withheld_greeting(self):
        task, reader, writer = await self.endpoint()
        writer.write(UPGRADE)
        await writer.drain()
        await asyncio.wait_for(self.upgraded.wait(), 2)
        self.vnc.stop()
        with self.assertRaisesRegex(Refused, 'interrupted'):
            await asyncio.wait_for(task, 2)
        self.assertEqual(await asyncio.wait_for(reader.read(1), 2), b'')
        self.assertIsNone(self.vnc.generation())
        self.broker.call.assert_not_awaited()

    async def test_stop_between_startup_completion_and_connect_reply(self):
        async def opening(_session, _profile, *, check):
            asyncio.get_running_loop().call_soon(self.vnc.stop)
            return True

        with patch.object(self.vnc, '_connect', opening), self.assertRaises(Refused) as refused:
            await self.vnc.connect(SESSION)
        self.assertEqual(refused.exception.code, 'phone_interrupted')
        self.assertIsNone(self.vnc.generation())

    async def test_abandoned_handshake_has_only_an_anonymous_viewer_password(self):
        self.broker.call.return_value = {'value': 'fixture-value'}
        encoded = b'fake-vnc'
        launched = asyncio.get_running_loop().create_future()

        def spawn(argv, *, pass_fds=(), **options):
            if argv[0] == '/usr/bin/Xvfb':
                self.assertEqual(pass_fds, (int(argv[2]),))
                os.write(pass_fds[0], b'91\n')
                return SimpleNamespace()
            self.assertEqual(argv[0], '/usr/bin/vncviewer')
            inherited = [os.dup(fd) for fd in pass_fds]
            for fd in inherited:
                self.addCleanup(os.close, fd)
            launched.set_result((argv, pass_fds, inherited))
            return SimpleNamespace(process=SimpleNamespace(pid=os.getpid()))

        with (patch.object(self.vnc, '_spawn', side_effect=spawn),
              patch.object(self.vnc, '_command', AsyncMock(return_value=(0, encoded)))):
            task, remote, upstream = await self.endpoint()
            upstream.write(UPGRADE + VERSION)
            argv, passed, inherited = await asyncio.wait_for(launched, 2)
            viewer, downstream = await asyncio.open_unix_connection(argv[-1])
            self.addAsyncCleanup(downstream.wait_closed)
            self.addCleanup(downstream.close)
            self.assertEqual(await asyncio.wait_for(viewer.readexactly(len(VERSION)), 2), VERSION)
            # Leave the viewer's reply outstanding. Even if the controller died here,
            # the credential has no directory entry for its cleanup to remove.
            self.assertEqual({p.name for p in Path(argv[-1]).parent.iterdir()}, {'xauth'})
            self.assertEqual(len(passed), 1)
            self.assertEqual(argv[argv.index('-PasswordFile') + 1], f'/proc/self/fd/{passed[0]}')
            self.assertEqual(os.fstat(inherited[0]).st_nlink, 0)
            self.assertEqual(os.pread(inherited[0], 8, 0), encoded)

            self.vnc.stop()
            with self.assertRaisesRegex(Refused, 'interrupted'):
                await asyncio.wait_for(task, 2)
            self.assertEqual(await asyncio.wait_for(remote.read(1), 2), b'')
            self.assertEqual(await asyncio.wait_for(viewer.read(1), 2), b'')
            self.assertFalse(Path(argv[-1]).parent.exists())
            self.assertEqual(os.pread(inherited[0], 8, 0), b'')

    async def viewer(self):
        local, peer = socket.socketpair()
        self.addCleanup(local.close)
        self.addCleanup(peer.close)
        client, viewer_writer = await asyncio.open_unix_connection(sock=local)
        reader, fake_writer = await asyncio.open_unix_connection(sock=peer)
        self.addAsyncCleanup(fake_writer.wait_closed)
        self.addCleanup(fake_writer.close)
        inherited = []
        self.broker.call.return_value = {'value': 'fixture-value'}

        async def display(secret, password, *, check):
            check()
            self.assertEqual(secret, b'fixture-value')
            password.write(b'fake-vnc')
            fd = os.dup(password.fileno())
            inherited.append(fd)
            self.addCleanup(os.close, fd)
            self.vnc._writers.add(viewer_writer)
            self.vnc._xserver = self.vnc._viewer = SimpleNamespace(alive=lambda: True)
            return client, viewer_writer

        self.vnc._start_display = display
        return reader, fake_writer, inherited

    async def handshake(self, remote, upstream, viewer, downstream, password, *, status=bytes(4)):
        async def expect(reader, data):
            self.assertEqual(await asyncio.wait_for(reader.readexactly(len(data)), 2), data)

        upstream.write(UPGRADE + VERSION)
        await expect(viewer, VERSION)
        downstream.write(VERSION)
        await expect(remote, VERSION)
        upstream.write(b'\x02\x01\x02')
        await expect(viewer, b'\x01\x02')
        downstream.write(b'\x02')
        await expect(remote, b'\x02')
        challenge, response = b'c' * 16, b'r' * 16
        upstream.write(challenge)
        await expect(viewer, challenge)
        self.assertEqual(os.pread(password[0], 8, 0), b'fake-vnc')
        downstream.write(response)
        await expect(remote, response)
        self.assertEqual(os.pread(password[0], 8, 0), b'')
        upstream.write(status)
        if status == bytes(4):
            await expect(viewer, status)
            downstream.write(b'\x00')
            await expect(remote, b'\x01')

    async def test_black_frame_needs_full_wire_update_and_x_readback(self):
        width, height = 3, 2
        capture_entered, release_capture, confirm_display = (asyncio.Event() for _ in range(3))
        rows = [bytes(width * 3)] * height

        async def capture(window):
            self.assertEqual(window, '123')
            if capture_entered.is_set():
                await confirm_display.wait()
            else:
                capture_entered.set()
                await release_capture.wait()
            return rows

        viewer, downstream, passwd = await self.viewer()
        task, peer, upstream = await self.endpoint()
        with (patch.multiple('ce_browser_ctl.fold_vnc', WIDTH=width, HEIGHT=height),
              patch.object(self.vnc, '_window', AsyncMock(return_value='123')),
              patch.object(self.vnc, '_capture', capture)):
            await self.handshake(peer, upstream, viewer, downstream, passwd)
            self.broker.call.assert_awaited_once_with(
                {'operation': 'pm.fill', 'alias': 'password-manager', 'account': SPEC.password_id,
                 'origin': SPEC.origin, 'field': 'PASSWORD'}, on_behalf='orca_agent')
            dimensions = struct.pack('>HH', width, height)
            upstream.write(dimensions + PIXEL_FORMAT + struct.pack('>I', 4) + b'test')
            name = b'phone'
            expected = dimensions + PIXEL_FORMAT + struct.pack('>I', len(name)) + name
            self.assertEqual(await asyncio.wait_for(viewer.readexactly(len(expected)), 2), expected)
            preferences = struct.pack('>BxHii', 2, 2, 7, 0)
            request = struct.pack('>BB4H', 3, 0, 0, 0, width, height)
            downstream.write(preferences + request)
            startup = bytes(4) + PIXEL_FORMAT + RAW_ONLY + request
            self.assertEqual(await asyncio.wait_for(peer.readexactly(len(startup)), 2), startup)
            black = raw_update(0, 0, width, height, bytes(width * height * 4))
            upstream.write(black[:-1])
            await asyncio.sleep(0)
            self.assertIsNone(self.vnc.generation())
            self.assertFalse(capture_entered.is_set())
            with self.assertRaises(Refused):
                await self.vnc.desktop.screenshot()
            with self.assertRaises(Refused):
                await self.vnc.desktop.click(1, 1)

            upstream.write(black[-1:])
            strip = await asyncio.wait_for(viewer.readexactly(16 + width * 4), 2)
            await asyncio.wait_for(capture_entered.wait(), 2)
            pixels = strip[16:]
            rows[0] = b''.join(bytes((pixels[i + 2], pixels[i + 1], pixels[i])) for i in range(0, len(pixels), 4))
            self.assertTrue(any(rows[0]))
            self.assertIsNone(self.vnc.generation())
            release_capture.set()
            self.assertEqual(await asyncio.wait_for(viewer.readexactly(len(black)), 2), black)
            self.assertIsNone(self.vnc.generation())
            self.assertFalse(task.done())
            rows[0] = bytes(width * 3)
            confirm_display.set()
            self.assertTrue(await asyncio.wait_for(task, 2))
            self.assertIsNotNone(self.vnc.generation())
            self.assertEqual(await asyncio.wait_for(peer.readexactly(len(preferences)), 2), preferences)
            self.vnc.stop()
            self.assertIsNone(self.vnc.generation())
            self.assertEqual(await asyncio.wait_for(peer.read(1), 2), b'')
            self.assertEqual(await asyncio.wait_for(viewer.read(1), 2), b'')

    async def test_compressed_start_fences_paint_and_pipelines_input_after_first_update(self):
        width, height = 3, 2
        dimensions = struct.pack('>HH', width, height)
        viewer, downstream, password = await self.viewer()
        task, peer, upstream = await self.endpoint()
        self.vnc.log = Mock()
        capture = AsyncMock(return_value=[bytes(width * 3)] * height)
        with (patch.object(self.vnc, '_window', AsyncMock(return_value='123')),
              patch.object(self.vnc, '_capture', capture)):
            await self.handshake(peer, upstream, viewer, downstream, password)
            upstream.write(dimensions + PIXEL_FORMAT + struct.pack('>I', 4) + b'test')
            name = b'phone'
            expected = dimensions + PIXEL_FORMAT + struct.pack('>I', len(name)) + name
            self.assertEqual(await asyncio.wait_for(viewer.readexactly(len(expected)), 2), expected)
            offered = struct.pack('>BxHiiiii', 2, 5, 7, 16, 0, -223, -312)
            request = struct.pack('>BB4H', 3, 0, 0, 0, width, height)
            downstream.write(offered + request)
            compressed = struct.pack('>BxHiiiiii', 2, 6, 7, 16, 0, -223, -29, -252)
            startup = bytes(4) + PIXEL_FORMAT + compressed + request
            self.assertEqual(await asyncio.wait_for(peer.readexactly(len(startup)), 2), startup)
            fill = struct.pack('>BxH4Hi', 0, 1, 0, 0, width, height, 7) + b'\x80' + bytes(3)
            upstream.write(fill[:-1])
            self.assertEqual(await asyncio.wait_for(viewer.readexactly(17), 2), fill[:17])
            self.assertIsNone(self.vnc.generation())
            capture.assert_not_awaited()
            upstream.write(fill[-1:])
            self.assertEqual(await asyncio.wait_for(viewer.readexactly(3), 2), fill[-3:])
            fence = await asyncio.wait_for(viewer.readexactly(25), 2)
            self.assertEqual(fence[:9], struct.pack('>B3xIB', 248, 0x80000001, 16))
            self.assertIsNone(self.vnc.generation())
            incremental = struct.pack('>BB4H', 3, 1, 0, 0, width, height)
            downstream.write(incremental + struct.pack('>B3xIB', 248, 1, 16) + fence[9:])
            self.assertEqual(await asyncio.wait_for(peer.readexactly(len(incremental)), 2), incremental)
            self.assertTrue(await asyncio.wait_for(task, 2))
            capture.assert_awaited_once_with('123')

            # Hold the end of the next compressed update. Input in the other
            # direction should reach the phone while this update is still on the wire.
            jpeg = struct.pack('>BxH4Hi', 0, 1, 1, 0, 1, 1, 7) + b'\x90\x03xyz'
            upstream.write(jpeg[:-1])
            self.assertEqual(await asyncio.wait_for(viewer.readexactly(18), 2), jpeg[:18])
            key = struct.pack('>BBHI', 4, 1, 0, 0xff50)
            downstream.write(key)
            self.assertEqual(await asyncio.wait_for(peer.readexactly(len(key)), 2), key)
            upstream.write(jpeg[-1:])
            self.assertEqual(await asyncio.wait_for(viewer.readexactly(3), 2), b'xyz')
            await asyncio.sleep(0)
            telemetry = [call.args[0] for call in self.vnc.log.call_args_list]
            self.assertIn('encodings=(7, 16, 0, -223)', telemetry[0])
            self.assertRegex(telemetry[1], r'update=1 wire_bytes=20 interval_ms=\d+ size=3x2 encodings=Tight/fill')
            self.assertRegex(telemetry[2], r'update=2 wire_bytes=21 interval_ms=\d+ size=3x2 encodings=Tight/JPEG')
            self.vnc.stop()
            self.assertIsNone(self.vnc.generation())

    async def test_closed_view_cannot_dispatch_vnc_after_the_local_socket_connects(self):
        _, ask = self.owner_view()
        session = object()
        entered, release = asyncio.Event(), asyncio.Event()
        writer = Mock(drain=AsyncMock())
        tab = 'f' * 32

        async def connect(*_args, **_kwargs):
            entered.set()
            await release.wait()
            return asyncio.StreamReader(), writer

        with patch('ce_browser_ctl.tailnet.asyncio.open_unix_connection', side_effect=connect):
            pending = asyncio.create_task(ask('frame', view=tab, lifetime=1, refresh=True, session=session))
            self.addCleanup(pending.cancel)
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertEqual(
                    await ask('close', view=tab, lifetime=2, session=session),
                    {'done': True},
                )
            finally:
                release.set()
            with self.assertRaises(Refused) as failure:
                await asyncio.wait_for(pending, 2)
        self.assertEqual(failure.exception.code, 'stale_view')
        writer.write.assert_not_called()
        writer.drain.assert_not_awaited()
        writer.transport.abort.assert_called_once_with()
        self.broker.call.assert_not_awaited()
        self.assertIsNone(self.vnc.generation())

    async def test_revoked_startup_does_not_forward_either_side_of_a_held_handshake(self):
        for direction in ('upstream', 'downstream'):
            with self.subTest(direction=direction):
                current = True

                def check():
                    if not current:
                        raise Refused('stale_view', 'Fixture selection retired.')

                viewer, downstream, _ = await self.viewer()
                task, peer, upstream = await self.endpoint(before_dispatch=check)
                upstream.write(UPGRADE + VERSION)
                self.assertEqual(await asyncio.wait_for(viewer.readexactly(len(VERSION)), 2), VERSION)
                if direction == 'downstream':
                    downstream.write(VERSION)
                    self.assertEqual(await asyncio.wait_for(peer.readexactly(len(VERSION)), 2), VERSION)
                    upstream.write(b'\x01\x02')
                    self.assertEqual(await asyncio.wait_for(viewer.readexactly(2), 2), b'\x01\x02')
                    downstream.write(b'\x02')
                    self.assertEqual(await asyncio.wait_for(peer.readexactly(1), 2), b'\x02')
                current = False
                if direction == 'upstream':
                    downstream.write(VERSION)
                else:
                    upstream.write(b'c' * 16)

                with self.assertRaises(Refused) as failure:
                    await asyncio.wait_for(task, 2)
                self.assertEqual(failure.exception.code, 'stale_view')
                self.assertEqual(await asyncio.wait_for(peer.read(1), 2), b'')
                self.assertEqual(await asyncio.wait_for(viewer.read(1), 2), b'')
                self.assertIsNone(self.vnc.generation())

    async def test_authentication_failure_is_a_refusal_and_removes_password(self):
        viewer, downstream, passwd = await self.viewer()
        task, peer, upstream = await self.endpoint()
        await self.handshake(peer, upstream, viewer, downstream, passwd, status=b'\0\0\0\1')
        with self.assertRaises(Refused) as refused:
            await asyncio.wait_for(task, 2)
        self.assertEqual(refused.exception.code, 'phone_password')
        self.assertIsNone(self.vnc.generation())
        self.assertEqual(await asyncio.wait_for(viewer.read(1), 2), b'')

    async def compressed_connection(self, profile='standard'):
        self.vnc.requested_profile = profile
        if rfb.paced(profile):
            self.enterContext(saver_encoder_available())
        viewer, downstream, password = await self.viewer()
        task, peer, upstream = await self.endpoint()
        with (patch.object(self.vnc, '_window', AsyncMock(return_value='123')),
              patch.object(self.vnc, '_capture', AsyncMock())):
            await self.handshake(peer, upstream, viewer, downstream, password)
            dimensions = struct.pack('>HH', *((6, 4) if profile == 'saver' else (3, 2)))
            upstream.write(dimensions + PIXEL_FORMAT + struct.pack('>I', 4) + b'test')
            if profile == 'saver':
                self.assertEqual(await asyncio.wait_for(peer.readexactly(4), 2), b'\x08\x02\0\0')
                upstream.write(struct.pack('>BxHH', 4, 3, 2))
            hello_size = len(dimensions) + len(PIXEL_FORMAT) + 4 + len(b'phone')
            await asyncio.wait_for(viewer.readexactly(hello_size), 2)
            downstream.write(struct.pack('>BxHiiiiiBB4H', 2, 5, 7, 16, 0, -223, -312, 3, 0, 0, 0, 3, 2))
            await asyncio.wait_for(peer.readexactly(58 if profile == 'standard' else 62), 2)
            black = raw_update(0, 0, 3, 2, bytes(24))
            upstream.write(black)
            await asyncio.wait_for(viewer.readexactly(len(black)), 2)
            fence = await asyncio.wait_for(viewer.readexactly(25), 2)
            downstream.write(struct.pack('>B3xIB', 248, 1, 16) + fence[9:])
            self.assertTrue(await asyncio.wait_for(task, 2))
        return peer, upstream, viewer, downstream

    def observe_saver_pacing(self):
        entered = asyncio.Queue()
        wait_for_urgency = self.vnc.urgent_update.wait

        async def wait():
            entered.put_nowait(None)
            await wait_for_urgency()

        # Keep the timer outside the test's observation window. Release the gate via urgency.
        self.enterContext(patch('ce_browser_ctl.fold_vnc.SAVER_INTERVAL', 60))
        self.enterContext(patch.object(self.vnc.urgent_update, 'wait', wait))
        return entered

    async def test_saver_has_one_incremental_request_in_flight_and_leaves_keys_independent(self):
        peer, upstream, viewer, downstream = await self.compressed_connection('saver')
        pacing = self.observe_saver_pacing()
        writer = self.vnc._upstream
        writes = self.enterContext(patch.object(writer, 'write', wraps=writer.write))
        frame_request = struct.pack('>BB4H', 3, 0, 0, 0, 3, 2)
        incremental = frame_request[:1] + b'\x01' + frame_request[2:]
        key = struct.pack('>BBHI', 4, 1, 0, 0xff1b)
        downstream.write(frame_request + key)
        await asyncio.wait_for(pacing.get(), 2)
        self.assertEqual(await asyncio.wait_for(peer.readexactly(8), 1), key)
        self.assertEqual([call.args[0] for call in writes.call_args_list], [key])
        self.vnc.urgent_update.set()
        self.assertEqual(await asyncio.wait_for(peer.readexactly(10), 2), incremental)

        # The following key confirms the input pump has consumed both requests.
        downstream.write(frame_request + frame_request + key)
        self.assertEqual(await asyncio.wait_for(peer.readexactly(8), 1), key)
        self.assertEqual([call.args[0] for call in writes.call_args_list], [key, incremental, key])
        self.assertTrue(pacing.empty())

        painted = self.vnc.paint
        update = raw_update(0, 0, 1, 1, bytes(4))
        upstream.write(update)
        self.assertEqual(await asyncio.wait_for(viewer.readexactly(len(update)), 1), update)
        await asyncio.wait_for(painted.wait(), 2)
        await asyncio.wait_for(pacing.get(), 2)
        self.assertEqual([call.args[0] for call in writes.call_args_list], [key, incremental, key])
        self.vnc.urgent_update.set()
        self.assertEqual(await asyncio.wait_for(peer.readexactly(10), 2), incremental)
        self.assertEqual([call.args[0] for call in writes.call_args_list], [key, incremental, key, incremental])
        self.assertTrue(pacing.empty())

    async def test_saver_releases_the_first_incremental_request_when_pacing_expires(self):
        peer, _upstream, _viewer, downstream = await self.compressed_connection('saver')
        pacing = asyncio.get_running_loop().create_future()
        timeout = asyncio.timeout
        timers = {}
        urgency = self.vnc.urgent_update
        writer = self.vnc._upstream
        write = writer.write
        expired_at_write = []

        def observe_timeout(delay):
            timer = timeout(delay)
            timers[asyncio.current_task()] = (delay, timer)
            return timer

        async def observe_wait():
            pacing.set_result(timers.pop(asyncio.current_task()))
            await wait_for_urgency()

        def observe_write(data):
            # Capture expiry when the request is written, before socket reads can be delayed.
            expired_at_write.append(pacing.done() and pacing.result()[1].expired())
            write(data)

        wait_for_urgency = urgency.wait
        frame_request = struct.pack('>BB4H', 3, 0, 0, 0, 3, 2)
        incremental = struct.pack('>BB4H', 3, 1, 0, 0, 3, 2)
        with (patch.object(asyncio, 'timeout', observe_timeout),
              patch.object(urgency, 'wait', observe_wait),
              patch.object(writer, 'write', observe_write)):
            downstream.write(frame_request)
            delay, _timer = await asyncio.wait_for(pacing, 2)
            self.assertGreater(delay, 0.1)
            self.assertEqual(await asyncio.wait_for(peer.readexactly(len(incremental)), 2), incremental)
            self.assertEqual(expired_at_write, [True])

    async def test_sharp_profile_only_transfers_its_first_full_picture(self):
        peer, _upstream, _viewer, downstream = await self.compressed_connection('sharp')
        downstream.write(struct.pack('>BB4H', 3, 1, 0, 0, 3, 2))
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(peer.read(1), 0.1)
        self.assertEqual(self.vnc.profile, 'sharp')

    async def test_live_watcher_requests_incremental_paint_and_releases_a_held_pointer(self):
        peer, upstream, viewer, downstream = await self.compressed_connection('saver')
        pacing = self.observe_saver_pacing()
        frame = struct.pack('>BB4H', 3, 1, 0, 0, 3, 2)
        owner = object()
        press = 'a' * 16
        self.vnc.watch()
        self.addCleanup(self.vnc.unwatch)
        downstream.write(frame)
        self.assertEqual(await asyncio.wait_for(peer.readexactly(len(frame)), 2), frame)
        self.assertTrue(pacing.empty())
        await self.vnc.pointer(owner, press, 'down', 1, 0, Mock())
        await self.vnc.pointer(owner, press, 'move', 2, 1, Mock())
        self.assertEqual(await asyncio.wait_for(peer.readexactly(12), 1),
                         struct.pack('>BBHHBBHH', 5, 1, 1, 0, 5, 1, 2, 1))
        self.vnc.cancel_pointer(owner, 'b' * 16)
        self.vnc.cancel_pointer(owner, press)
        self.assertEqual(await asyncio.wait_for(peer.readexactly(6), 1), struct.pack('>BBHH', 5, 0, 2, 1))
        with self.assertRaises(Refused):
            await self.vnc.pointer(owner, press, 'move', 1, 1, Mock())

        painted = self.vnc.paint
        update = raw_update(0, 0, 1, 1, bytes(4))
        upstream.write(update)
        self.assertEqual(await asyncio.wait_for(viewer.readexactly(len(update)), 1), update)
        fence = await asyncio.wait_for(viewer.readexactly(25), 1)
        self.assertFalse(painted.is_set())
        downstream.write(struct.pack('>B3xIB', 248, 1, 16) + fence[9:])
        await asyncio.wait_for(painted.wait(), 1)

    async def check_live_quality_cap(self, profile):
        peer, _, _, downstream = await self.compressed_connection(profile)
        self.vnc.watch()
        self.addCleanup(self.vnc.unwatch)
        request = struct.pack('>BB4H', 3, 1, 0, 0, 3, 2)
        downstream.write(request)
        await self.vnc.pointer(object(), 'a' * 16, 'down', 1, 0, Mock())
        self.assertEqual(await asyncio.wait_for(peer.readexactly(6), 0.25), struct.pack('>BBHH', 5, 1, 1, 0))
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(peer.read(1), 0.5 / rfb.QUALITY[profile].fps)
        self.assertEqual(await asyncio.wait_for(peer.readexactly(len(request)), 1), request)

    async def test_lq_caps_picture_requests_but_sends_pointer_immediately(self):
        await self.check_live_quality_cap('lq')

    async def test_mq_caps_picture_requests_but_sends_pointer_immediately(self):
        await self.check_live_quality_cap('mq')

    async def test_hq_caps_picture_requests_but_sends_pointer_immediately(self):
        await self.check_live_quality_cap('hq')

    async def test_hq_incremental_timeout_reconnects_with_effective_lq(self):
        with patch.object(rfb, 'TRANSFER_TIMEOUT', 0.15):
            _, upstream, _, _ = await self.compressed_connection('hq')
            relay = self.vnc._relay
            # A large frame whose payload is still in flight must not hurt later reconnects.
            update = raw_update(0, 0, 3, 2, bytes(24))
            upstream.write(update[:-1])
            await asyncio.wait_for(asyncio.shield(relay), 1)
        self.assertIsNone(self.vnc.generation())
        self.assertEqual(self.vnc.timed_out_quality, 'hq')
        with saver_encoder_available(), patch.object(self.vnc, '_connect', AsyncMock(return_value=True)) as connect:
            self.assertTrue(await self.vnc._connect_profile(SESSION, 'hq'))
        connect.assert_awaited_once_with(SESSION, 'lq', check=ANY)
        self.assertIn('HQ timed out', self.vnc.profile_notice)

    async def test_hq_start_timeout_does_not_reconnect_after_quality_changes_during_cleanup(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                entered, release = asyncio.Event(), asyncio.Event()
                timeout = Refused('phone_display', 'Startup timed out.', reason='startup_timeout')

                async def reap():
                    if connect.await_count == 1:
                        entered.set()
                        await release.wait()

                async def start(_session, _profile, *, check):
                    check()
                    if connect.await_count == 1:
                        raise timeout
                    generation.return_value = object()
                    return True

                self.vnc.timed_out_quality = None
                with (patch.object(self.vnc, '_connect', side_effect=start) as connect,
                      patch.object(self.vnc, '_reap', side_effect=reap),
                      patch.object(self.vnc, 'generation', return_value=None) as generation,
                      saver_encoder_available()):
                    attempt = asyncio.create_task(self.vnc.connect(SESSION, profile='hq'))
                    try:
                        await asyncio.wait_for(entered.wait(), 1)
                        if changed:
                            # The owner quality save clears the timeout marker before the current frame settles.
                            self.vnc.timed_out_quality = None
                    finally:
                        release.set()
                    self.assertFalse(await asyncio.wait_for(attempt, 1))
                    connect.assert_awaited_once_with(SESSION, 'hq', check=ANY)
                    self.assertTrue(await self.vnc.connect(SESSION, profile='lq' if changed else 'hq'))
                    self.assertEqual([call.args[1] for call in connect.await_args_list], ['hq', 'lq'])

    async def test_revoked_hq_startup_timeout_does_not_mark_timed_out_quality(self):
        current = True

        def check():
            if not current:
                raise Refused('stale_view', 'Fixture selection retired.')

        async def timed_out(_session, _profile, *, check):
            nonlocal current
            check()
            current = False
            raise Refused('phone_display', 'Startup timed out.', reason='startup_timeout')

        with saver_encoder_available(), patch.object(self.vnc, '_connect', side_effect=timed_out):
            with self.assertRaises(Refused) as failure:
                await self.vnc.connect(SESSION, profile='hq', before_dispatch=check)
        self.assertEqual(failure.exception.code, 'stale_view')
        self.assertIsNone(self.vnc.timed_out_quality)

    async def test_owner_still_jpeg_uses_the_effective_profile_quality(self):
        ready = object()
        rows = [bytes(9), bytes(9)]
        self.vnc.view_size = (3, 2)
        with (patch.object(self.vnc, 'generation', return_value=ready),
              patch.object(self.vnc.desktop, 'capture', AsyncMock(return_value=(rows, 3, 2))),
              patch.object(self.vnc, 'encode_jpeg', AsyncMock(return_value=b'\xff\xd8')) as encode):
            for profile, level in (('lq', '25'), ('mq', '45'), ('hq', '70')):
                self.vnc.profile = profile
                self.assertEqual(await self.vnc.screenshot(jpeg=True), (b'\xff\xd8', 3, 2))
                encode.assert_awaited_with(rows, 3, 2, level)

    async def test_standard_stream_crops_the_native_nonsquare_frame(self):
        await self.compressed_connection('standard')
        sample = ([bytes(9), bytes(9)], 3, 2)
        with patch.object(self.vnc.desktop, 'capture', AsyncMock(return_value=sample)) as capture:
            self.assertEqual((await self.vnc.stream_sample(self.vnc.generation(), None))[1:], sample)
        capture.assert_awaited_once_with(region=(1278, 1279, 3, 2), offload=True)

    async def test_stop_aborts_the_fold_socket_without_flushing_queued_input(self):
        owner, press = object(), 'a' * 16
        for held in (False, True):
            with self.subTest(held=held):
                transport = Mock()
                transport.get_write_buffer_size.return_value = 24
                writer = Mock(transport=transport, drain=AsyncMock())
                writer.is_closing.return_value = False
                self.vnc._upstream = writer
                self.vnc._writers = {writer}
                try:
                    await self.vnc.pointer(owner, press, 'down', 1, 1, Mock())
                    if not held:
                        await self.vnc.pointer(owner, press, 'up', 1, 1, Mock())
                    writer.write.reset_mock()
                    self.vnc.stop()
                    writer.write.assert_not_called()
                    writer.close.assert_not_called()
                    transport.abort.assert_called_once_with()
                finally:
                    self.vnc._writers.clear()

    def test_saver_coordinate_offsets_in_both_directions(self):
        self.vnc.profile = 'saver'
        self.vnc.view_size = (270, 630)
        self.assertEqual(self.vnc.viewport, (1145, 965, 270, 630))
        self.assertEqual(self.vnc.display_points((0, 0, 269, 629)), (1145, 965, 1414, 1594))
        self.vnc.profile = 'standard'
        self.assertIsNone(self.vnc.viewport)
        self.assertEqual(self.vnc.display_points((7, 8)), (7, 8))

    async def test_missing_cjpeg_uses_standard_before_saver_negotiation(self):
        dial = AsyncMock(return_value=True)
        self.vnc.requested_profile = 'saver'
        with (patch('ce_browser_ctl.fold_vnc.os.access', return_value=False),
              patch.object(self.vnc, '_connect', dial)):
            self.assertTrue(await self.vnc._connect_profile(SESSION))
        dial.assert_awaited_once_with(SESSION, 'standard', check=ANY)
        self.assertIn('JPEG encoder is unavailable', self.vnc.profile_notice)

    async def test_wrong_scale_reopens_once_with_standard_and_no_old_reader(self):
        dial = AsyncMock(side_effect=(rfb.ScaleUnavailable(), True))
        reap = AsyncMock()
        self.vnc.requested_profile = 'saver'
        with (saver_encoder_available(), patch.object(self.vnc, '_connect', dial),
              patch.object(self.vnc, '_abort') as abort,
              patch.object(self.vnc, '_reap', reap)):
            self.assertTrue(await self.vnc._connect_profile(SESSION))
        self.assertEqual([call.args for call in dial.await_args_list], [(SESSION, 'saver'), (SESSION, 'standard')])
        abort.assert_called_once()
        reap.assert_awaited_once()

    def owner_view(self):
        config = Config(state=self.vnc.runtime, fold=SPEC)
        adb = SimpleNamespace(paired=Mock(return_value=True), stop=Mock(), interrupt=Mock())
        fold = FoldPhone(config, None, adb=adb, vnc=self.vnc)
        fold.route = 'vnc'
        view = PhoneView(SimpleNamespace(phone=None, phones={FOLD: fold}, journal=Mock()))

        async def ask(action, *, session=None, **args):
            if action != 'close':
                args['phone'] = FOLD
            return await view.request({'action': action, **args}, session=session)

        return fold, ask

    async def test_takeover_before_any_local_input_keeps_the_same_transport(self):
        peer, _upstream, viewer, _downstream = await self.compressed_connection()
        fold, ask = self.owner_view()
        generation = fold.generation()
        await ask('takeover')
        self.assertIs(fold.generation(), generation)
        await ask('stop')
        self.assertEqual(await asyncio.wait_for(peer.read(1), 2), b'')
        self.assertEqual(await asyncio.wait_for(viewer.read(1), 2), b'')

    async def test_takeover_after_local_input_closes_old_transport_and_restarts_clean(self):
        old_peer, _upstream, old_viewer, old_downstream = await self.compressed_connection()
        fold, ask = self.owner_view()
        generation = fold.generation()
        agent = Session('agent', SESSION.principal)
        agent_view = fold.view_for(agent)
        fold.control.acquire(agent_view, 'key')
        fold.connected = fold.control.lease, generation
        fold.observed_screenshot(agent_view, b'png', 2560, 2560, fold.control.epoch)
        escape_down = struct.pack('>BBHI', 4, 1, 0, 0xff1b)
        escape_up = struct.pack('>BBHI', 4, 0, 0, 0xff1b)

        async def held_key(argv, **_kwargs):
            if argv[0] == '/usr/bin/xdotool':
                old_downstream.write(escape_down)
                await asyncio.Future()
            return 0, b''

        with patch.object(self.vnc, '_command', side_effect=held_key):
            key = asyncio.create_task(fold.tool(agent, {'phone': FOLD, 'action': 'key', 'key': 'KEYCODE_BACK'}))
            self.addCleanup(key.cancel)
            self.assertEqual(await asyncio.wait_for(old_peer.readexactly(8), 2), escape_down)
            await ask('takeover')
            with self.assertRaises(Refused):
                await key
            self.assertIsNone(fold.generation())
            self.assertEqual(await asyncio.wait_for(old_peer.read(1), 2), b'')
            self.assertEqual(await asyncio.wait_for(old_viewer.read(1), 2), b'')
        self.assertEqual(fold.route_name(), 'vnc')
        new_peer, _upstream, _viewer, new_downstream = await self.compressed_connection()
        self.assertIsNot(fold.generation(), generation)

        async def press(argv, **_kwargs):
            if argv[0] == '/usr/bin/xdotool':
                new_downstream.write(escape_down + escape_up)
            return 0, b'fixture'

        with (patch.object(self.vnc, '_command', side_effect=press),
              patch.object(self.vnc.desktop, '_encode_screenshot', return_value=(b'png', 2560, 2560))):
            token = (await ask('frame'))['frame']['epoch']
            self.assertEqual(await ask('key', key='back', epoch=token), {'done': True})
            self.assertEqual(await asyncio.wait_for(new_peer.readexactly(16), 2), escape_down + escape_up)

    async def test_desktop_resize_refuses_capture_and_old_owner_coordinates(self):
        _peer, upstream, viewer, _downstream = await self.compressed_connection()
        fold, ask = self.owner_view()
        capturing, release = asyncio.Event(), asyncio.Event()

        async def capture(*_args, **_kwargs):
            capturing.set()
            await release.wait()
            return b'fixture'

        with (patch.object(self.vnc.desktop, '_ok', AsyncMock(return_value=b'fixture')) as readback,
              patch.object(self.vnc.desktop, '_encode_screenshot', return_value=(b'png', 2560, 2560)),
              patch.object(self.vnc.desktop, 'click', AsyncMock()) as click):
            await ask('takeover')
            token = (await ask('frame'))['frame']['epoch']
            readback.side_effect = capture
            frame = asyncio.create_task(ask('frame'))
            self.addCleanup(frame.cancel)
            await asyncio.wait_for(capturing.wait(), 2)
            # Even if the root stays 2560x2560 and the phone returns to its old size,
            # it has passed through a different coordinate mapping.
            resize = struct.pack('>BxH4Hi', 0, 1, 0, 0, 2, 3, -223)
            resize_back = struct.pack('>BxH4Hi', 0, 1, 0, 0, 3, 2, -223)
            upstream.write(resize + resize_back)
            await asyncio.wait_for(viewer.read(64), 2)
            release.set()
            with self.assertRaises(Refused):
                await frame
            with self.assertRaises(Refused) as refused:
                await ask('tap', x=1280, y=1280, epoch=token)
            self.assertEqual(refused.exception.code, 'stale_view')
            click.assert_not_awaited()
            self.assertIsNone(fold.generation())
            await self.compressed_connection()
            with self.assertRaises(Refused) as refused:
                await ask('tap', x=1280, y=1280, epoch=token)
            self.assertEqual(refused.exception.code, 'stale_view')
            readback.side_effect = None
            fresh = (await ask('frame'))['frame']['epoch']
            self.assertEqual(await ask('tap', x=1280, y=1280, epoch=fresh), {'done': True})
            click.assert_awaited_once_with(1280, 1280)

    async def test_partial_update_has_a_deadline_but_idle_does_not(self):
        peer, upstream, viewer, _downstream = await self.compressed_connection()
        relay = self.vnc._relay
        self.vnc.log = Mock()
        with patch('ce_browser_ctl.fold_rfb.TRANSFER_TIMEOUT', 0.03, create=True):
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(relay), 0.08)
            self.assertIsNotNone(self.vnc.generation())
            update = raw_update(0, 0, 1, 1, bytes(4))
            upstream.write(update)
            self.assertEqual(await asyncio.wait_for(viewer.readexactly(len(update)), 2), update)
            completed = self.vnc.log.call_args.args[0]
            upstream.write(update[:-1])
            self.assertEqual(await asyncio.wait_for(viewer.readexactly(16), 2), update[:16])
            await asyncio.wait_for(asyncio.shield(relay), 0.5)
            self.assertIsNone(self.vnc.generation())
            self.assertEqual(await asyncio.wait_for(peer.read(1), 2), b'')
            self.assertEqual(await asyncio.wait_for(viewer.read(1), 2), b'')
            self.assertRegex(self.vnc.log.call_args.args[0], r'update.*timeout')
            self.assertRegex(completed, r'wait_ms=\d+ transfer_ms=\d+')

    async def test_blocked_input_write_closes_both_pumps(self):
        peer, _upstream, viewer, downstream = await self.compressed_connection()
        relay = self.vnc._relay
        blocked = asyncio.Event()

        async def drain():
            blocked.set()
            await asyncio.Future()

        remote_writer = next(writer for writer in self.vnc._writers
                             if writer.get_extra_info('peername') == str(self.vnc.runtime / 'fake.sock'))
        with (patch.object(remote_writer, 'drain', side_effect=drain),
              patch('ce_browser_ctl.fold_rfb.TRANSFER_TIMEOUT', 0.03, create=True)):
            key = struct.pack('>BBHI', 4, 1, 0, 0xff50)
            downstream.write(key)
            await asyncio.wait_for(blocked.wait(), 2)
            await asyncio.wait_for(asyncio.shield(relay), 0.5)
        self.assertIsNone(self.vnc.generation())
        self.assertEqual(await asyncio.wait_for(peer.read(), 2), key)
        self.assertEqual(await asyncio.wait_for(viewer.read(), 2), b'')

    async def test_stop_signals_a_spawned_input_before_it_completes_and_waits_for_exact_child(self):
        # Keep the child's stdout open to represent a spawn whose async setup has not finished.
        # A pipe stands in for its pidfd and is readable only once the fake kernel signals exit.
        proc = SimpleNamespace(pid=42001)
        pidfd, exited = os.pipe()
        self.addCleanup(os.close, exited)
        started = asyncio.Event()
        signalled = []
        pipes = []
        reaped = []

        def launch(argv, *, stdout, **options):
            self.assertEqual(argv[:2], ['/usr/bin/xdotool', 'mousemove'])
            pipes.append(os.dup(stdout.fileno()))
            started.set()
            return proc

        def kill(fd, sig):
            signalled.append((fd, sig))
            os.close(pipes.pop())
            os.write(exited, b'x')

        def reap():
            reaped.append(proc.pid)
            return -signal.SIGKILL

        proc.wait = reap
        self.vnc._xserver = self.vnc._viewer = SimpleNamespace(alive=lambda: True)
        self.vnc._relay = asyncio.create_task(asyncio.Event().wait())
        self.vnc._ready = object()
        with (patch('ce_browser_ctl.fold_vnc.subprocess.Popen', side_effect=launch) as spawn,
              patch('ce_browser_ctl.fold_vnc.os.pidfd_open', return_value=pidfd) as pidfd_open,
              patch('ce_browser_ctl.fold_vnc.signal.pidfd_send_signal', side_effect=kill)):
            action = asyncio.create_task(self.vnc.desktop.click(1, 1))
            self.addCleanup(action.cancel)
            await asyncio.wait_for(started.wait(), 2)
            self.vnc.stop()
            self.assertEqual(signalled, [(pidfd, signal.SIGKILL)])
            self.assertIsNone(self.vnc.generation())
            with self.assertRaises(Refused) as refused:
                await asyncio.wait_for(action, 2)
            self.assertEqual(refused.exception.code, 'phone_interrupted')
            with self.assertRaises(Refused):
                await self.vnc.desktop.click(1, 1)
            await self.vnc.reset()
            spawn.assert_called_once()
            pidfd_open.assert_called_once_with(proc.pid)
        self.assertEqual(reaped, [proc.pid])

    async def test_bad_localapi_response_starts_no_native_or_credential_work(self):
        with patch('ce_browser_ctl.fold_vnc.subprocess.Popen', side_effect=AssertionError('native work')):
            task, reader, writer = await self.endpoint()
            writer.write(b'HTTP/1.1 200 OK\r\nDial-Self: true\r\n\r\n' + VERSION)
            self.assertFalse(await asyncio.wait_for(task, 2))
            self.assertEqual(await asyncio.wait_for(reader.read(1), 2), b'')
        self.broker.call.assert_not_awaited()

    async def test_greeting_eof_and_wrong_application_have_distinct_results(self):
        task, _, writer = await self.endpoint()
        writer.write(UPGRADE)
        writer.write_eof()
        self.assertFalse(await asyncio.wait_for(task, 2))
        task, _, writer = await self.endpoint()
        writer.write(UPGRADE + b'HTTP/1.1 200')
        with self.assertRaises(Refused):
            await asyncio.wait_for(task, 2)
        self.broker.call.assert_not_awaited()

    async def test_xvfb_disables_randr_so_viewer_window_uses_full_display_size(self):
        self.broker.call.return_value = {'value': 'fixture-value'}
        xvfb_argv = None
        launched = asyncio.get_running_loop().create_future()

        def spawn(argv, *, pass_fds=(), **options):
            nonlocal xvfb_argv
            if argv[0] == '/usr/bin/Xvfb':
                xvfb_argv = list(argv)
                os.write(pass_fds[0], b'92\n')
                return SimpleNamespace()
            launched.set_result(argv[-1])
            return SimpleNamespace(process=SimpleNamespace(pid=os.getpid()))

        with (patch.object(self.vnc, '_spawn', side_effect=spawn),
              patch.object(self.vnc, '_command', AsyncMock(return_value=(0, b'fake-vnc')))):
            task, _, upstream = await self.endpoint()
            upstream.write(UPGRADE + VERSION)
            sock = await asyncio.wait_for(launched, 2)
            viewer, downstream = await asyncio.open_unix_connection(sock)
            self.addAsyncCleanup(downstream.wait_closed)
            self.addCleanup(downstream.close)
            self.assertEqual(await asyncio.wait_for(viewer.readexactly(len(VERSION)), 2), VERSION)
            self.vnc.stop()
            with self.assertRaisesRegex(Refused, 'interrupted'):
                await asyncio.wait_for(task, 2)
        self.assertIsNotNone(xvfb_argv)
        idx = xvfb_argv.index('-extension')
        self.assertEqual(xvfb_argv[idx + 1], 'RANDR')

    async def test_wrong_viewer_window_size_names_viewer_window_and_both_sizes(self):
        header = [0] * 25
        header[0], header[1], header[2], header[3] = 100, 7, 2, 24
        header[4], header[5] = 1280, 1024
        header[7], header[11], header[12], header[13] = 0, 32, 1280 * 4, 4
        header[14], header[15], header[16] = 0xff0000, 0xff00, 0xff
        xwd = struct.pack('>25I', *header) + bytes(1280 * 1024 * 4)
        self.vnc.desktop.display = ':92'
        self.vnc.desktop.authority = Path('/tmp/fake-xauth')
        with patch.object(self.vnc, '_command', AsyncMock(return_value=(0, xwd))):
            with self.assertRaises(Refused) as failed:
                await self.vnc._capture('12345')
        self.assertEqual(failed.exception.code, 'phone_display')
        self.assertEqual(failed.exception.details.get('reason'), 'viewer_window_size')
        message = str(failed.exception)
        self.assertIn('viewer window', message.lower())
        self.assertIn('1280x1024', message)
        self.assertIn('2560x2560', message)
        self.assertNotIn('phone display changed size', message)

    async def test_oversized_phone_screen_names_phone_screen_and_both_sizes(self):
        peer, viewer = asyncio.StreamReader(), asyncio.StreamReader()
        upstream, downstream = (SimpleNamespace(write=Mock(), drain=AsyncMock()) for _ in range(2))
        peer.feed_data(struct.pack('>HH', 2600, 2520) + PIXEL_FORMAT + struct.pack('>I', 1) + b'x')
        with self.assertRaises(Refused) as failed:
            await rfb.request_frame((peer, upstream), (viewer, downstream), 2560, 2560, profile='standard')
        self.assertEqual(failed.exception.code, 'phone_display')
        self.assertEqual(failed.exception.details.get('reason'), 'phone_screen_size')
        message = str(failed.exception)
        self.assertIn('phone screen', message)
        self.assertIn('2600x2520', message)
        self.assertIn('2560x2560', message)


@requires_live
class LiveFoldVncDisplayTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_xvfb_vncviewer_opens_at_full_display_size(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            sock_path = td_path / 'fake_tailnet.sock'

            async def handle_remote(reader, writer):
                try:
                    writer.write(VERSION)
                    await writer.drain()
                    await reader.readexactly(12)
                    writer.write(b'\x01\x02')
                    await writer.drain()
                    await reader.readexactly(1)
                    writer.write(b'\x11' * 16)
                    await writer.drain()
                    await reader.readexactly(16)
                    writer.write(bytes(4))
                    await writer.drain()
                    await reader.readexactly(1)
                    name = b'phone'
                    w, h = 1080, 2520
                    writer.write(struct.pack('>HH', w, h) + PIXEL_FORMAT + struct.pack('>I', len(name)) + name)
                    await writer.drain()
                    while True:
                        msg_type = await reader.readexactly(1)
                        if msg_type == b'\x08':
                            factor = (await reader.readexactly(3))[0]
                            w, h = 1080 // factor, 2520 // factor
                            writer.write(struct.pack('>BxHH', 4, w, h))
                            await writer.drain()
                        elif msg_type == b'\x00':
                            await reader.readexactly(19)
                        elif msg_type == b'\x02':
                            cnt, = struct.unpack('>xH', await reader.readexactly(3))
                            await reader.readexactly(cnt * 4)
                        elif msg_type == b'\x03':
                            await reader.readexactly(9)
                            writer.write(raw_update(0, 0, w, h, b'\x10\x20\x30\x00' * (w * h)))
                            await writer.drain()
                        elif msg_type == b'\x04':
                            await reader.readexactly(7)
                        elif msg_type == b'\x05':
                            await reader.readexactly(5)
                        elif msg_type == b'\xf8':
                            hdr = await reader.readexactly(8)
                            await reader.readexactly(hdr[-1])
                        else:
                            break
                except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
                    pass
                finally:
                    writer.close()
                    await writer.wait_closed()

            async def dial(_address, _port, *, before_dispatch=None):
                if before_dispatch:
                    before_dispatch()
                return await asyncio.open_unix_connection(str(sock_path))

            server = await asyncio.start_unix_server(handle_remote, path=str(sock_path))
            self.addAsyncCleanup(server.wait_closed)
            self.addCleanup(server.close)
            broker = SimpleNamespace(call=AsyncMock(return_value={'value': 'fixture-pass'}))
            config = SimpleNamespace(instance=SimpleNamespace(runtime=td_path), home=td_path)
            vnc = FoldVnc(config, SPEC, broker, dial=dial, profile='saver')
            self.addAsyncCleanup(vnc.reset)
            self.assertTrue(await vnc.connect(SESSION))
            png, width, height = await vnc.screenshot()
            self.assertTrue(png.startswith(b'\x89PNG\r\n\x1a\n'))
            self.assertEqual((width, height), (270, 630))


if __name__ == '__main__':
    unittest.main()
