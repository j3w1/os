"""Owner control and MCP reply ordering for the phone, using fake local transports."""
import asyncio
import json
from pathlib import Path
import socket
import struct
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import support  # noqa: F401

from ce_browser_ctl import Config, tools
from ce_browser_ctl.control import Session
from ce_browser_ctl.fold import DISPLAY_QUERY, FOLD, FoldSpec
from ce_browser_ctl.mcp import McpConnection
from ce_browser_ctl.server import Controller
from ce_browser_ctl.phone import NAME as DEV_PHONE
from test_browser_fold import display_listing, display_row

PNG = b'\x89PNG\r\n\x1a\n' + struct.pack('>I4sII', 13, b'IHDR', 12, 10)


def actor(name, kind='orca_agent'):
    return Session(name, SimpleNamespace(kind=kind, pid=123))


def phone_call(phone, action, **args):
    return {'name': 'browser_phone', 'arguments': {'action': action, 'phone': phone, **args}}


class FoldControlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        config = Config(state=root, home=root, phone=True,
                        fold=FoldSpec('198.51.100.33', 5900, '11111111-1111-4111-8111-111111111111'))
        self.owner = actor('owner', 'owner')
        self.fold_agent = actor('fold-agent')
        self.peer = SimpleNamespace(check=Mock())
        self.prompt = asyncio.Future()

        async def relay(request):
            if request['op'] == 'auth.request':
                self.prompt.set_result(request['request_id'])
            return {'ok': True, 'message_id': 1}

        self.ctl = Controller(config, broker=SimpleNamespace(call=AsyncMock()),
                              relay=SimpleNamespace(request=relay), log_fn=lambda _: None)
        self.ctl.desktop.clipboard_clear = AsyncMock(return_value={})
        self.fold = self.ctl.fold

        async def shell(command, *, before_dispatch, **options):
            before_dispatch()
            return display_listing(display_row()) if command == DISPLAY_QUERY else PNG

        self.fold.adb = SimpleNamespace(connect=AsyncMock(return_value=True), stop=Mock(), interrupt=Mock(),
                                        generation=Mock(return_value=object()), paired=Mock(return_value=False),
                                        remember_debugging_port=AsyncMock(),
                                        reachable=AsyncMock(return_value=True), forget_pairing=Mock(),
                                        shell=AsyncMock(side_effect=shell))
        self.dev_phone = self.ctl.phone
        self.dev_phone.ready = root / 'dev.ready'
        self.dev_phone.ready.touch()
        self.dev_phone.adb = SimpleNamespace(connect=AsyncMock(return_value=True), interrupt=Mock())
        self.addAsyncCleanup(self.fold.vnc.reset)

    async def tool(self, phone, action, *, session=None, **args):
        conn = SimpleNamespace(session=session or self.fold_agent, peer=self.peer)
        return await tools.call(self.ctl, conn, phone_call(phone, action, **args), action)

    async def control(self, action, *, session=None, peer=None, **fields):
        return await self.ctl.plain(session or self.owner, peer or self.peer,
                                    {'v': 1, 'op': 'control.' + action, **fields})

    async def test_scoped_stop_aborts_withheld_greeting_without_touching_browser_or_dev_phone(self):
        browser = self.ctl.control
        dev = self.dev_phone.control
        browser.acquire(actor('browser-agent'), 'browser work')
        self.assertFalse((await self.tool(DEV_PHONE, 'connect', session=actor('dev-agent')))['isError'])
        browser_lease, dev_lease = browser.lease, dev.lease
        browser_epoch, dev_epoch = browser.epoch, dev.epoch
        dev_connection = self.dev_phone.connected
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        local = await asyncio.open_unix_connection(sock=left)
        remote_reader, remote_writer = await asyncio.open_unix_connection(sock=right)
        self.addAsyncCleanup(local[1].wait_closed)
        self.addCleanup(local[1].close)
        self.addAsyncCleanup(remote_writer.wait_closed)
        self.addCleanup(remote_writer.close)
        greeting_started = asyncio.Event()

        async def dial(_address, _port, *, before_dispatch):
            before_dispatch()
            greeting_started.set()
            return local

        self.fold.vnc.dial = dial
        connect = asyncio.create_task(self.tool(FOLD, 'connect', route='vnc'))
        try:
            await asyncio.wait_for(greeting_started.wait(), 2)
            for kind in ('orca_agent', 'coding_worker', 'hermes', 'relay', 'root'):
                denied = await self.control('stop_agents', session=actor(kind, kind), phone=FOLD)
                self.assertFalse(denied['ok'])
            denied = await self.control('stop_agents', peer=SimpleNamespace(check=Mock(side_effect=ValueError)),
                                        phone=FOLD)
            self.assertEqual(denied['code'], 'peer_changed')
            for fields in ({'phone': 'phone'}, {'phone': DEV_PHONE}, {'phone': None}, {'target': FOLD}):
                self.assertFalse((await self.control('stop_agents', **fields))['ok'])
            self.assertFalse((await self.control('takeover', phone=FOLD))['ok'])
            self.assertFalse(connect.done())

            stopped = await self.control('stop_agents', phone=FOLD)
            self.assertTrue(stopped['ok'])
            self.assertEqual((stopped['phone'], stopped['mode']), (FOLD, 'stopped'))
            result = await asyncio.wait_for(connect, 2)
            self.assertTrue(result['isError'])
            self.assertNotIn('_meta', result)
            self.assertEqual(await asyncio.wait_for(remote_reader.read(1), 2), b'')
            self.ctl.broker.call.assert_not_awaited()
            self.assertIsNone(self.fold.control.lease)
            self.assertIsNone(self.fold.vnc.generation())

            denied = await self.control('resume', session=self.fold_agent, phone=FOLD)
            self.assertFalse(denied['ok'])
            self.assertEqual(self.fold.control.mode, 'stopped')
            resumed = await self.control('resume', phone=FOLD)
            self.assertTrue(resumed['ok'])
            self.assertEqual((resumed['phone'], resumed['mode']), (FOLD, 'agents'))
            self.assertEqual((browser.epoch, dev.epoch), (browser_epoch, dev_epoch))
            self.assertIs(browser.lease, browser_lease)
            self.assertIs(dev.lease, dev_lease)
            self.assertIs(self.dev_phone.connected, dev_connection)
        finally:
            connect.cancel()
            await asyncio.gather(connect, return_exceptions=True)

    async def test_browser_takeover_and_resume_preserve_fold_connection_and_pairing(self):
        self.assertFalse((await self.tool(FOLD, 'connect'))['isError'])
        self.assertFalse((await self.tool(DEV_PHONE, 'connect', session=actor('dev-agent')))['isError'])
        fold_control = self.fold.control
        fold_scope = (fold_control.lease, fold_control.epoch, self.fold.generation(), self.fold.connected)
        self.assertEqual((await self.control('takeover'))['mode'], 'owner')
        self.assertEqual(self.dev_phone.control.mode, 'owner')
        self.assertIsNone(self.dev_phone.control.lease)
        self.assertEqual((await self.control('resume'))['mode'], 'agents')
        self.assertEqual(self.dev_phone.control.mode, 'agents')
        self.assertEqual((fold_control.lease, fold_control.epoch, self.fold.generation(), self.fold.connected),
                         fold_scope)

        setup = asyncio.create_task(self.tool(FOLD, 'setup_adb'))
        try:
            request_id = await asyncio.wait_for(self.prompt, 2)
            wait = self.ctl.auth.waits[request_id]
            lease, epoch, generation = fold_control.lease, fold_control.epoch, self.fold.generation()
            self.assertEqual((await self.control('takeover'))['mode'], 'owner')
            self.assertEqual((await self.control('resume'))['mode'], 'agents')
            self.assertEqual(wait.state, 'pending')
            self.assertFalse(setup.done())
            self.assertIs(fold_control.lease, lease)
            self.assertEqual(fold_control.epoch, epoch)
            self.assertIs(self.fold.generation(), generation)
            self.ctl.session_closed(self.fold_agent)
            self.assertEqual(wait.state, 'cancelled')
        finally:
            setup.cancel()
            await asyncio.gather(setup, return_exceptions=True)

    async def test_global_stop_can_revoke_fold_after_it_resumed_separately(self):
        self.assertFalse((await self.tool(FOLD, 'connect'))['isError'])
        stopped = await self.control('stop_agents')
        self.assertTrue(stopped['ok'])
        self.assertIn(FOLD, stopped['note'])
        self.assertEqual(self.fold.control.mode, 'stopped')
        self.assertIsNone(self.fold.control.lease)
        self.assertEqual(self.dev_phone.control.mode, 'stopped')
        self.assertEqual((await self.control('resume', phone=FOLD))['mode'], 'agents')
        self.assertEqual(self.ctl.control.mode, 'stopped')
        self.assertEqual(self.dev_phone.control.mode, 'stopped')
        self.assertFalse((await self.tool(FOLD, 'connect'))['isError'])
        self.assertTrue((await self.control('stop_agents'))['ok'])
        self.assertEqual(self.fold.control.mode, 'stopped')
        self.assertIsNone(self.fold.control.lease)
        self.assertEqual((await self.control('resume'))['mode'], 'agents')
        self.assertEqual(self.fold.control.mode, 'stopped')

    async def test_stop_while_waiting_to_write_replaces_screenshot_and_start_advice(self):
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock())
        conn = McpConnection(self.ctl, self.fold_agent, self.peer, None, writer)

        async def request(action, **args):
            await conn._request({'id': action, 'method': 'tools/call', 'params': phone_call(FOLD, action, **args)})

        await request('connect')
        normal = json.loads(writer.write.call_args.args[0])['result']
        self.assertFalse(normal['isError'])
        self.assertTrue(json.loads(normal['content'][0]['text'])['connected'])

        for action, expected in (('screenshot', 'image'), ('connect', '_meta')):
            with self.subTest(action=action):
                queued = asyncio.Future()
                send = conn.send

                async def record_queue(message, **scope):
                    queued.set_result(message['result'])
                    await send(message, **scope)

                if action == 'connect':
                    self.fold.adb.connect.return_value = False
                writer.write.reset_mock()
                with patch.object(conn, 'send', side_effect=record_queue):
                    async with conn.write_lock:
                        reply = asyncio.create_task(request(action, route='adb'))
                        self.addCleanup(reply.cancel)
                        payload = await asyncio.wait_for(queued, 2)
                        if expected == 'image':
                            self.assertEqual(payload['content'][0]['type'], 'image')
                        else:
                            self.assertIn('ce/phone-start', payload['_meta'])
                        writer.write.assert_not_called()
                        self.assertTrue((await self.control('stop_agents', phone=FOLD))['ok'])
                        self.assertTrue((await self.control('resume', phone=FOLD))['ok'])
                    await asyncio.wait_for(reply, 2)
                writer.write.assert_called_once()
                result = json.loads(writer.write.call_args.args[0])['result']
                self.assertTrue(result['isError'])
                self.assertNotIn('_meta', result)
                self.assertEqual([part['type'] for part in result['content']], ['text'])
                self.assertEqual(json.loads(result['content'][0]['text'])['refused'], 'stopped')

    async def test_stopping_the_protected_setup_returns_interrupted_to_the_mcp_caller(self):
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock())
        conn = McpConnection(self.ctl, self.fold_agent, self.peer, None, writer)
        setup = asyncio.create_task(conn._request({'id': 'setup', 'method': 'tools/call',
                                                   'params': phone_call(FOLD, 'setup_adb')}))
        self.addCleanup(setup.cancel)
        await asyncio.wait_for(self.prompt, 2)
        self.assertTrue((await self.control('stop_agents', phone=FOLD))['ok'])
        await asyncio.wait_for(setup, 2)
        reply = json.loads(writer.write.call_args.args[0])
        self.assertEqual(reply['id'], 'setup')
        self.assertEqual(json.loads(reply['result']['content'][0]['text'])['refused'], 'phone_interrupted')


if __name__ == '__main__':
    unittest.main()
