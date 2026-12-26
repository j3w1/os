"""The dev phone's controller and exact ADB operation ownership, mocked."""
import asyncio
import io
import json
import pathlib
import socket
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, AsyncMock, Mock

import support  # noqa: F401

from ce_browser_ctl import Config, tools
from ce_browser_ctl.control import Refused, Session
from ce_browser_ctl.phone import Adb
from ce_browser_ctl.server import Controller

PNG = b'\x89PNG\r\n\x1a\n' + struct.pack('>I4sII', 13, b'IHDR', 12, 10)


def actor(name):
    return Session(name, SimpleNamespace(kind='orca_agent'))


class PhoneTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = pathlib.Path(folder.name)
        config = Config(state=root, home=root, phone=True)
        self.controller = Controller(config, log_fn=lambda _: None)
        self.controller.desktop.clipboard_clear = AsyncMock(return_value={})
        self.phone = self.controller.phone
        self.phone.ready = root / 'run' / 'ready'
        self.phone.adb = SimpleNamespace(connect=AsyncMock(side_effect=self.connect),
                                         shell=AsyncMock(side_effect=self.adb_shell), interrupt=Mock())
        self.first, self.second = actor('first'), actor('second')

    async def connect(self):
        self.phone.ready.parent.mkdir(exist_ok=True)
        self.phone.ready.write_text('')
        return True

    async def adb_shell(self, command, **kwargs):
        return PNG if command == 'screencap -p' else b''

    async def tool(self, action, session=None, **kwargs):
        conn = SimpleNamespace(session=session or self.first, peer=SimpleNamespace(check=lambda: None))
        args = {'action': action, **({'phone': 'dev phone'} if action not in ('list', 'status') else {}), **kwargs}
        return await tools.call(self.controller, conn, {'name': 'browser_phone', 'arguments': args}, action)

    async def test_status_reads_without_starting_and_connect_is_independent_of_chromium(self):
        browser = actor('browser')
        control = self.controller.control
        control.acquire(browser, 'browser task')
        self.assertIn('browser_phone', {tool['name'] for tool in self.controller.tool_list(self.first)})
        status = json.loads((await self.tool('status'))['content'][0]['text'])
        self.assertEqual(status, {'phones': [{'phone': 'dev phone', 'route': 'adb', 'status': 'stopped'}]})
        self.phone.adb.connect.assert_not_awaited()
        self.assertFalse((await self.tool('connect', route='adb'))['isError'])
        self.phone.adb.connect.assert_awaited_once_with()
        other = await self.tool('connect', self.second)
        self.assertIn('lease_held', other['content'][0]['text'])
        self.assertIs(control.lease.session, browser)
        self.assertIsNone(self.first.desktop_epoch)

    async def test_screenshot_coordinates_and_guest_arguments(self):
        await self.tool('connect')
        stale = await self.tool('tap', x=1, y=2)
        self.assertIn('Take a browser_phone screenshot', stale['content'][0]['text'])
        self.assertEqual((await self.tool('screenshot'))['content'][0]['type'], 'image')
        self.assertFalse((await self.tool('tap', x=1, y=2))['isError'])
        self.phone.adb.shell.assert_awaited_with('input tap 1 2', before_dispatch=ANY)
        self.assertTrue((await self.tool('swipe', x=1, y=2, end_x=12, end_y=9))['isError'])
        self.assertFalse((await self.tool('swipe', x=1, y=2, end_x=11, end_y=9))['isError'])
        self.phone.adb.shell.assert_awaited_with('input swipe 1 2 11 9', before_dispatch=ANY)
        self.assertFalse((await self.tool('type', text='a & b'))['isError'])
        self.phone.adb.shell.assert_awaited_with("input text 'a%s&%sb'", before_dispatch=ANY)
        self.assertFalse((await self.tool('launch', package='com.example.metaapp'))['isError'])
        self.phone.adb.shell.assert_awaited_with(
            'monkey -p com.example.metaapp -c android.intent.category.LAUNCHER 1', before_dispatch=ANY)

    async def test_dev_phone_ui_text_keeps_raw_behavior(self):
        await self.tool('connect')
        xml = b'<hierarchy rotation="0"/>\n'
        self.phone.adb.shell.return_value = xml
        self.phone.adb.shell.side_effect = None
        raw = await self.tool('ui_text')
        self.assertEqual(json.loads(raw['content'][0]['text']), {
            'done': 'ui_text', 'output': xml.decode(), 'epoch': self.phone.control.epoch,
        })
        self.assertTrue((await self.tool('ui_text', format='compact'))['isError'])
        self.assertEqual(self.phone.adb.shell.await_count, 1)

    async def test_stop_withholds_late_connect_and_releases_its_lease(self):
        entered = asyncio.Event()

        async def boot(*command, **kwargs):
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                # Model a child that had already produced a success receipt when Stop won.
                return await self.connect()

        self.phone.adb.connect.side_effect = boot
        connect = asyncio.create_task(self.tool('connect'))
        await entered.wait()
        self.controller.control.stop_agents('owner')
        self.assertTrue((await connect)['isError'])
        self.phone.adb.interrupt.assert_called_once()
        self.assertIsNone(self.phone.connected)
        self.assertIsNone(self.phone.control.lease)

    async def test_cancelling_a_queued_connect_preserves_the_admitted_call(self):
        entered, finish = asyncio.Event(), asyncio.Event()

        async def boot(*command, **kwargs):
            entered.set()
            await finish.wait()
            return await self.connect()

        self.phone.adb.connect.side_effect = boot
        first = asyncio.create_task(self.tool('connect'))
        await entered.wait()
        second = asyncio.create_task(self.tool('connect'))
        await asyncio.sleep(0)
        second.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await second
        self.assertFalse(self.phone.control.lease.release_pending)
        finish.set()
        self.assertFalse((await first)['isError'])
        self.assertTrue(self.phone.has_connection(self.phone.control.lease))
        self.assertIn('lease_held', (await self.tool('connect', self.second))['content'][0]['text'])

    async def test_takeover_cancels_the_admitted_input_then_requires_a_new_screenshot(self):
        await self.tool('connect')
        await self.tool('screenshot')
        entered = asyncio.Event()

        async def tap(*command, **kwargs):
            entered.set()
            await asyncio.Future()

        self.phone.adb.shell.side_effect = tap
        task = asyncio.create_task(self.tool('tap', x=1, y=2))
        await entered.wait()
        control = self.controller.control
        control.takeover('owner')
        self.assertIn('phone_interrupted', (await task)['content'][0]['text'])
        self.assertIsNone(self.phone.control.lease)
        self.assertIn('owner_control', (await self.tool('connect'))['content'][0]['text'])
        control.resume('owner')
        self.phone.adb.shell.side_effect = self.adb_shell
        await self.tool('connect')
        self.assertIn('stale_view', (await self.tool('tap', x=1, y=2))['content'][0]['text'])

    async def test_service_generation_change_requires_connect_and_a_fresh_screenshot(self):
        await self.tool('connect')
        await self.tool('screenshot')
        marker = self.phone.ready.with_name('next')
        marker.touch()
        marker.replace(self.phone.ready)
        self.assertIn('phone_disconnected', (await self.tool('tap', x=1, y=2))['content'][0]['text'])
        await self.tool('connect')
        self.assertIn('stale_view', (await self.tool('tap', x=1, y=2))['content'][0]['text'])

    async def test_reconnect_changes_the_epoch_and_a_replacement_transport_receives_no_tap(self):
        first = json.loads((await self.tool('connect'))['content'][0]['text'])
        await self.tool('screenshot')
        second = json.loads((await self.tool('connect'))['content'][0]['text'])
        self.assertGreater(second['epoch'], first['epoch'])
        self.assertIn('stale_view', (await self.tool('tap', x=1, y=2))['content'][0]['text'])
        await self.tool('screenshot')
        path = self.phone.config.home / 'adb.sock'
        self.phone.adb = Adb(path)
        received = asyncio.Future()

        async def server(reader, writer):
            try:
                command = await reader.readexactly(int(await reader.readexactly(4), 16))
                if command == b'host:version':
                    writer.write(b'OKAY00040029')
                    await writer.drain()
                    return
                self.assertEqual(command, b'host:transport:127.0.0.1:5555')
                replacement = self.phone.ready.with_name('new-ready')
                replacement.touch()
                replacement.replace(self.phone.ready)
                writer.write(b'OKAY')
                await writer.drain()
                received.set_result(await reader.read())
            finally:
                writer.close()

        async with await asyncio.start_unix_server(server, path=path):
            refused = await self.tool('tap', x=1, y=2)
            self.assertIn('take a fresh screenshot', refused['content'][0]['text'])
            self.assertEqual(await asyncio.wait_for(received, 1), b'')

    async def test_slow_cold_boot_reports_starting_and_releases_the_lease(self):
        self.phone.ready.parent.mkdir()
        self.phone.adb.connect.side_effect = None
        self.phone.adb.connect.return_value = False
        result = json.loads((await self.tool('connect'))['content'][0]['text'])
        self.assertEqual(result, {'phone': 'dev phone', 'status': 'starting', 'connected': False})
        self.assertIsNone(self.phone.control.lease)
        status = json.loads((await self.tool('status'))['content'][0]['text'])
        self.assertEqual(status['phones'][0]['status'], 'starting')
        self.phone.adb.connect.assert_awaited_once()

    async def test_apk_is_pinned_through_transfer_and_closed_afterwards(self):
        await self.tool('connect')
        root = self.phone.config.home / 'Downloads/ce-browser'
        root.mkdir(parents=True)
        apk = root / 'test.apk'
        apk.write_bytes(b'original')
        opened = []

        async def install(command, *, apk, size, timeout, before_dispatch):
            before_dispatch()
            opened.append(apk)
            replacement = root / 'replacement.apk'
            replacement.write_bytes(b'replacement')
            replacement.replace(root / 'test.apk')
            self.assertEqual(command, 'cmd package install -r -S 8')
            self.assertEqual(size, 8)
            self.assertEqual(apk.read(size), b'original')
            return b'Success'

        self.phone.adb.shell.side_effect = install
        self.assertFalse((await self.tool('install', path=str(apk)))['isError'])
        self.assertTrue(opened[0].closed)

    async def test_stop_closes_the_pinned_apk_before_releasing_phone_input(self):
        await self.tool('connect')
        root = self.phone.config.home / 'Downloads/ce-browser'
        root.mkdir(parents=True)
        apk = root / 'test.apk'
        apk.write_bytes(b'original')
        entered = asyncio.Event()
        opened = []

        async def install(command, *, apk, size, timeout, before_dispatch):
            before_dispatch()
            opened.append(apk)
            entered.set()
            await asyncio.Future()

        self.phone.adb.shell.side_effect = install
        task = asyncio.create_task(self.tool('install', path=str(apk)))
        await entered.wait()
        self.controller.control.stop_agents('owner')
        task.cancel()
        await task
        self.assertTrue(opened[0].closed)
        self.assertFalse(self.phone.control.lock.locked())


class AdbTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = pathlib.Path(folder.name) / 'adb.sock'
        self.commands = []

    async def request(self, reader):
        request = await reader.readexactly(int(await reader.readexactly(4), 16))
        self.commands.append(request)
        return request

    async def test_shell_uses_the_bound_serial_and_reads_only_stdout(self):
        async def server(reader, writer):
            try:
                if await self.request(reader) == b'host:version':
                    writer.write(b'OKAY00040029')
                    await writer.drain()
                    return
                writer.write(b'OKAY')
                await writer.drain()
                await self.request(reader)
                writer.write(b'OKAY')
                await writer.drain()
                await reader.readexactly(5)
                writer.write(struct.pack('<BI', 1, 3) + b'out' + struct.pack('<BI', 2, 3) + b'err'
                             + struct.pack('<BI', 3, 1) + b'\x00')
                await writer.drain()
            finally:
                writer.close()

        async with await asyncio.start_unix_server(server, path=self.path):
            self.assertEqual(await Adb(self.path).shell('getprop'), b'out')
        self.assertEqual(self.commands, [b'host:version', b'host:transport:127.0.0.1:5555', b'shell,v2,raw:getprop'])

    async def test_display_recheck_runs_after_selecting_the_write_transport_and_before_sending_input(self):
        async def server(reader, writer):
            try:
                if await self.request(reader) == b'host:version':
                    writer.write(b'OKAY00040029')
                    await writer.drain()
                    return
                writer.write(b'OKAY')
                await writer.drain()
                command = await self.request(reader)
                writer.write(b'OKAY')
                await writer.drain()
                await reader.readexactly(5)
                payload = b'different panel' if command == b'shell,v2,raw:display-check' else b''
                writer.write(struct.pack('<BI', 1, len(payload)) + payload + struct.pack('<BI', 3, 1) + b'\x00')
                await writer.drain()
            except asyncio.IncompleteReadError:
                pass
            finally:
                writer.close()

        adb = Adb(self.path)

        async def verify():
            self.assertEqual(self.commands[-1], b'host:transport:127.0.0.1:5555')
            self.assertEqual(await adb.shell('display-check'), b'different panel')
            raise Refused('stale_view', 'Display changed.')

        async with await asyncio.start_unix_server(server, path=self.path):
            with self.assertRaisesRegex(Refused, 'Display changed.'):
                await adb.shell('input tap 1 2', before_write=verify)
        self.assertEqual(self.commands, [
            b'host:version', b'host:transport:127.0.0.1:5555',
            b'host:version', b'host:transport:127.0.0.1:5555', b'shell,v2,raw:display-check',
        ])
        self.assertIsNone(adb.writer)

    async def test_version_mismatch_does_not_access_or_restart_the_server(self):
        async def server(reader, writer):
            await self.request(reader)
            writer.write(b'OKAY00040028')
            await writer.drain()
            writer.close()

        async with await asyncio.start_unix_server(server, path=self.path):
            with self.assertRaisesRegex(Refused, 'unsupported protocol version'):
                await Adb(self.path).connect()
        self.assertEqual(self.commands, [b'host:version'])

    async def test_install_streams_exact_apk_bytes_and_closes_shell_stdin(self):
        incoming = []

        async def server(reader, writer):
            try:
                if await self.request(reader) == b'host:version':
                    writer.write(b'OKAY00040029')
                    await writer.drain()
                    return
                writer.write(b'OKAY')
                await writer.drain()
                await self.request(reader)
                writer.write(b'OKAY')
                await writer.drain()
                for _ in range(2):
                    kind, size = struct.unpack('<BI', await reader.readexactly(5))
                    incoming.append((kind, await reader.readexactly(size)))
                writer.write(struct.pack('<BI', 1, 7) + b'Success' + struct.pack('<BI', 3, 1) + b'\x00')
                await writer.drain()
            finally:
                writer.close()

        async with await asyncio.start_unix_server(server, path=self.path):
            out = await Adb(self.path).shell('cmd package install -r -S 8', apk=io.BytesIO(b'original'), size=8)
        self.assertEqual(out, b'Success')
        self.assertEqual(incoming, [(0, b'original'), (4, b'')])

    async def test_repeated_cancellation_closes_the_admitted_connection(self):
        seen, closed = asyncio.Event(), asyncio.Event()

        async def server(reader, writer):
            await self.request(reader)
            seen.set()
            await reader.read()
            writer.close()
            closed.set()

        async with await asyncio.start_unix_server(server, path=self.path):
            adb = Adb(self.path)
            active = asyncio.create_task(adb.connect())
            await seen.wait()
            adb.interrupt()
            active.cancel()
            active.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await active
            self.assertIsNone(adb.writer)
            await asyncio.wait_for(closed.wait(), 1)

    async def test_present_but_unreachable_socket_has_no_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / 'unreachable'
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(path))
            self.assertTrue(path.is_socket())
            with self.assertRaisesRegex(Refused, 'ADB socket is unavailable'):
                await Adb(path).connect()


if __name__ == '__main__':
    unittest.main()
