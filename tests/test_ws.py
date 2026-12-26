"""ce_ws, the one WebSocket implementation OM Browser's bridge and controller share: framing (masking,
fragmentation, control frames, large messages), the opening handshake, and both connection kinds
over real socket pairs in this process. Nothing of the machine is read."""
import asyncio
import base64
import os
import socket
import struct
import threading
import unittest
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path)
import ce_ws as ws


def client_frames(*frames):
    return b''.join(frames)


class FramingTests(unittest.TestCase):
    def test_the_accept_key_is_the_rfc_example(self):
        self.assertEqual(ws.accept_key('dGhlIHNhbXBsZSBub25jZQ=='), 's3pPLMBiTxaQ9kYGzzhZRbK+xOo=')

    def test_payload_lengths_use_7_16_and_64_bit_forms(self):
        for n, header in ((0, 2), (125, 2), (126, 4), (65535, 4), (65536, 10)):
            with self.subTest(n):
                data = ws.frame(ws.BINARY, b'x' * n)
                self.assertEqual(len(data), header + n)
                self.assertEqual(ws.Decoder(masked=False).feed(data), [(ws.BINARY, b'x' * n)])

    def test_a_client_frame_is_masked_and_decodes_to_the_same_bytes(self):
        payload = os.urandom(70000)
        data = ws.frame(ws.BINARY, payload, masked=True)
        self.assertTrue(data[1] & 0x80)
        self.assertNotIn(payload[:64], data)
        self.assertEqual(ws.Decoder(masked=True).feed(data), [(ws.BINARY, payload)])

    def test_the_mask_is_its_own_inverse(self):
        key = b'\x01\x02\x03\x04'
        for n in (0, 1, 3, 4, 5, 1000):
            payload = os.urandom(n)
            self.assertEqual(ws.mask(ws.mask(payload, key), key), payload)

    def test_fragments_reassemble_with_control_frames_between_them(self):
        text = ('héllo ' * 1000).encode()
        frames = ws.message_frames(ws.TEXT, text, masked=True, fragment=1000)
        self.assertGreater(len(frames), 3)
        stream = frames[0] + ws.frame(ws.PING, b'p', masked=True) + b''.join(frames[1:])
        events = ws.Decoder(masked=True).feed(stream)
        self.assertEqual(events, [(ws.PING, b'p'), (ws.TEXT, text)])

    def test_byte_by_byte_feeding_gives_the_same_events(self):
        stream = ws.frame(ws.TEXT, b'one', masked=True) + ws.frame(ws.PONG, b'', masked=True) \
            + ws.frame(ws.TEXT, b'two', masked=True)
        decoder, events = ws.Decoder(masked=True), []
        for i in range(len(stream)):
            events += decoder.feed(stream[i:i + 1])
        self.assertEqual(events, [(ws.TEXT, b'one'), (ws.PONG, b''), (ws.TEXT, b'two')])

    def test_protocol_violations_are_refused_with_their_close_code(self):
        cases = {
            'unmasked from a client': (ws.Decoder(masked=True), ws.frame(ws.TEXT, b'x'), ws.PROTOCOL_ERROR),
            'masked from a server': (ws.Decoder(masked=False), ws.frame(ws.TEXT, b'x', masked=True), ws.PROTOCOL_ERROR),
            'reserved bits': (ws.Decoder(masked=False), bytes([0xC1, 0]), ws.PROTOCOL_ERROR),
            'unknown opcode': (ws.Decoder(masked=False), bytes([0x83, 0]), ws.PROTOCOL_ERROR),
            'fragmented ping': (ws.Decoder(masked=False), ws.frame(ws.PING, b'x', fin=False), ws.PROTOCOL_ERROR),
            'oversized ping': (ws.Decoder(masked=False), ws.frame(ws.PING, b'x' * 126), ws.PROTOCOL_ERROR),
            'stray continuation': (ws.Decoder(masked=False), ws.frame(ws.CONT, b'x'), ws.PROTOCOL_ERROR),
            'new message mid-fragment': (ws.Decoder(masked=False), ws.frame(ws.TEXT, b'a', fin=False)
                                         + ws.frame(ws.TEXT, b'b'), ws.PROTOCOL_ERROR),
            'too large': (ws.Decoder(masked=False, max_message=10), ws.frame(ws.BINARY, b'x' * 11), ws.TOO_BIG),
        }
        for name, (decoder, data, code) in cases.items():
            with self.subTest(name):
                with self.assertRaises(ws.ProtocolError) as e:
                    decoder.feed(data)
                self.assertEqual(e.exception.code, code)

    def test_a_large_message_is_refused_from_its_header_before_the_payload_arrives(self):
        decoder = ws.Decoder(masked=False, max_message=1024)
        head = bytes([0x82, 127]) + struct.pack('>Q', 1 << 40)
        with self.assertRaises(ws.ProtocolError) as e:
            decoder.feed(head)
        self.assertEqual(e.exception.code, ws.TOO_BIG)

    def test_fragments_count_toward_the_limit_together(self):
        decoder = ws.Decoder(masked=False, max_message=10)
        decoder.feed(ws.frame(ws.TEXT, b'x' * 6, fin=False))
        with self.assertRaises(ws.ProtocolError):
            decoder.feed(ws.frame(ws.CONT, b'x' * 6))

    def test_close_frames_carry_a_code_and_a_reason_that_fits(self):
        body = ws.close_payload(ws.GOING_AWAY, 'é' * 200)
        self.assertLessEqual(len(body), 125)
        code, reason = ws.parse_close(body)
        self.assertEqual(code, ws.GOING_AWAY)
        self.assertTrue(set(reason) <= {'é'})
        self.assertEqual(ws.parse_close(b''), (ws.NO_STATUS, ''))
        for bad in (b'\x03', struct.pack('>H', 1005), struct.pack('>H', 999), struct.pack('>H', 1000) + b'\xff'):
            with self.subTest(bad):
                with self.assertRaises(ws.ProtocolError):
                    ws.parse_close(bad)


class HandshakeTests(unittest.TestCase):
    def request(self, **headers):
        base = {'Host': 'localhost', 'Upgrade': 'websocket', 'Connection': 'keep-alive, Upgrade',
                'Sec-WebSocket-Key': base64.b64encode(b'0123456789abcdef').decode(), 'Sec-WebSocket-Version': '13'}
        base.update(headers)
        return ('GET /devtools/browser HTTP/1.1\r\n' + ''.join(k + ': ' + v + '\r\n' for k, v in base.items()
                                                              if v is not None) + '\r\n').encode()

    def test_a_valid_upgrade_is_answered_with_101_and_its_target(self):
        response, target = ws.server_handshake(self.request())
        self.assertEqual(target, '/devtools/browser')
        self.assertTrue(response.startswith(b'HTTP/1.1 101 '))
        self.assertIn(ws.accept_key(base64.b64encode(b'0123456789abcdef').decode()).encode(), response)

    def test_bad_requests_are_refused_with_a_status(self):
        for headers, status in (({'Upgrade': None}, 400), ({'Connection': 'close'}, 400),
                                ({'Sec-WebSocket-Version': '8'}, 426), ({'Sec-WebSocket-Key': 'short'}, 400)):
            with self.subTest(headers):
                with self.assertRaises(ws.HandshakeError) as e:
                    ws.server_handshake(self.request(**headers))
                self.assertEqual(e.exception.status, status)
        with self.assertRaises(ws.HandshakeError):
            ws.server_handshake(b'POST / HTTP/1.1\r\n\r\n')

    def test_the_client_checks_the_accept_key_and_reports_a_refusal_with_its_body(self):
        request, key = ws.client_request('/devtools/browser')
        response, _ = ws.server_handshake(request)
        ws.check_response(response[:-4] + b'\r\n\r\n', key)
        with self.assertRaises(ws.HandshakeError):
            ws.check_response(response, base64.b64encode(b'fedcba9876543210').decode())
        refusal = ws.http_response(409, 'one client at a time')
        head, _, body = refusal.partition(b'\r\n\r\n')
        with self.assertRaises(ws.HandshakeError) as e:
            ws.check_response(head + b'\r\n\r\n', key, body)
        self.assertEqual(e.exception.status, 409)
        self.assertIn('one client at a time', str(e.exception))


class BlockingConnectionTests(unittest.TestCase):
    """A blocking server and client over a socket pair, each on its own side."""

    def pair(self):
        a, b = socket.socketpair()
        result = {}

        def serve():
            result['server'] = ws.accept(a)
        t = threading.Thread(target=serve)
        t.start()
        request, key = ws.client_request('/x')
        b.sendall(request)
        head = b''
        while b'\r\n\r\n' not in head:
            head += b.recv(1)
        ws.check_response(head, key)
        t.join(5)
        server, target = result['server']
        self.assertEqual(target, '/x')
        client = ws.Connection(b, client=True)
        self.addCleanup(server._shut)
        self.addCleanup(client._shut)
        return server, client

    def test_messages_cross_both_ways_with_pings_answered(self):
        server, client = self.pair()
        client.send('hello')
        self.assertEqual(server.recv(timeout=5), 'hello')
        server.send(b'\x00\x01')
        self.assertEqual(client.recv(timeout=5), b'\x00\x01')
        client.ping(b'are you there')
        server.send('after the ping')
        client.send('x')
        self.assertEqual(server.recv(timeout=5), 'x')        # the ping was answered on the way
        self.assertEqual(client.recv(timeout=5), 'after the ping')
        server.send('after the pong')
        self.assertEqual(client.recv(timeout=5), 'after the pong')
        self.assertEqual(client.state.last_pong, b'are you there')
        client.close()
        self.assertIsNone(server.recv(timeout=5))
        self.assertEqual(server.close_code, ws.NORMAL)

    def test_a_large_fragmented_message_arrives_whole(self):
        server, client = self.pair()
        payload = 'x' * (3 * 1024 * 1024)
        t = threading.Thread(target=lambda: client.send(payload, fragment=65536))
        t.start()
        self.assertEqual(server.recv(timeout=10), payload)
        t.join(5)
        server.close(timeout=0.1)

    def test_a_timeout_says_so(self):
        server, client = self.pair()
        with self.assertRaises(TimeoutError):
            server.recv(timeout=0.05)
        server.close(timeout=0.1)

    def test_invalid_utf8_text_closes_with_1007(self):
        server, client = self.pair()
        client.sock.sendall(ws.frame(ws.TEXT, b'\xff\xfe', masked=True))
        with self.assertRaises(ws.ProtocolError) as e:
            server.recv(timeout=5)
        self.assertEqual(e.exception.code, ws.INVALID_DATA)
        self.assertIsNone(client.recv(timeout=5))
        self.assertEqual(client.close_code, ws.INVALID_DATA)

    def test_a_connection_that_just_ends_is_abnormal(self):
        server, client = self.pair()
        client.sock.close()
        self.assertIsNone(server.recv(timeout=5))
        self.assertEqual(server.close_code, ws.ABNORMAL)


class AsyncConnectionTests(unittest.IsolatedAsyncioTestCase):
    """The asyncio side over a Unix socket: server_accept, refuse and connect_unix_async."""

    async def asyncSetUp(self):
        import tempfile
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, 's.sock')
        self.accepted, self.received = asyncio.Queue(), asyncio.Queue()

        async def handle(reader, writer):
            if getattr(self, 'busy', False):
                await ws.refuse(reader, writer, 409, 'busy')
                return
            conn, target = await ws.server_accept(reader, writer)
            await self.accepted.put((conn, target))
            while (message := await conn.recv()) is not None:
                await self.received.put(message)
            await self.received.put(('closed', conn.close_code))
        self.server = await asyncio.start_unix_server(handle, path=self.path)

    async def asyncTearDown(self):
        self.server.close()
        self.dir.cleanup()

    async def test_echo_with_fragments_and_a_close(self):
        client = await ws.connect_unix_async(self.path, '/devtools/browser')
        server, target = await self.accepted.get()
        self.assertEqual(target, '/devtools/browser')
        await client.send('a' * 100000, fragment=4096)
        self.assertEqual(await self.received.get(), 'a' * 100000)
        await server.send_text_bytes('ünïcode'.encode())
        self.assertEqual(await client.recv(), 'ünïcode')
        await client.close(ws.GOING_AWAY, 'bye')
        self.assertTrue(client.closed)
        self.assertEqual(await self.received.get(), ('closed', ws.GOING_AWAY))

    async def test_closing_while_another_coroutine_reads_lets_that_reader_finish_the_handshake(self):
        """The bridge closes a client from its stop path while the client's handler waits in recv(): only
        one coroutine may read a stream, so close() must not read too (a RuntimeError before 4.x A1)."""
        client = await ws.connect_unix_async(self.path, '/z')
        server, _ = await self.accepted.get()

        async def echo_close():
            self.assertIsNone(await client.recv())
        echo = asyncio.ensure_future(echo_close())
        await asyncio.sleep(0.05)                 # the server's handle() is now waiting in recv()
        await asyncio.wait_for(server.close(ws.GOING_AWAY, 'stopping'), 5)
        self.assertTrue(server.closed)
        await asyncio.wait_for(echo, 5)
        self.assertEqual(client.close_code, ws.GOING_AWAY)
        self.assertEqual(await self.received.get(), ('closed', ws.GOING_AWAY))

    async def test_the_last_wait_for_the_buffer_is_bounded_and_leaves_the_stream_closable(self):
        """DELTAB-15 and DELTAB-16: with a little left unsent to a peer that stopped reading (below the high-water
        mark, so the close frame's drain returns), close() ends in _shut(), whose wait for the buffer is bounded. Its
        timeout leaves the stream's own close future alone, so a later wait_closed() (the UI's relay) ends normally
        instead of raising CancelledError."""
        client = await ws.connect_unix_async(self.path, '/stalled')       # it never reads
        server, _ = await self.accepted.get()
        transport = server.writer.transport
        for _ in range(100000):
            if transport.get_write_buffer_size() > 0:
                break
            transport.write(b'x' * 8192)
            await asyncio.sleep(0)
        self.assertGreater(transport.get_write_buffer_size(), 0)
        self.assertLess(transport.get_write_buffer_size(), transport.get_write_buffer_limits()[1], 'below high water')
        loop = asyncio.get_running_loop()
        began = loop.time()
        try:
            with patch.object(ws, 'SHUT_TIMEOUT', 0.5):
                await asyncio.wait_for(server.close(ws.GOING_AWAY, 'stopping', timeout=0.3), 10)
            self.assertLess(loop.time() - began, 0.3 + 0.5 + 1)
            self.assertTrue(server.closed)
            self.assertIsNone(await asyncio.wait_for(server.writer.wait_closed(), 2))
        finally:
            client.writer.transport.abort()

    async def test_closing_a_peer_that_stopped_reading_is_bounded_and_drops_it(self):
        """HOST-4: a peer that stops reading fills its socket and then this side's buffer, so the close frame never
        drains. close() gives up after its timeout and drops the connection, and a sender waiting in drain() ends."""
        client = await ws.connect_unix_async(self.path, '/stalled')       # it never reads again
        server, _ = await self.accepted.get()
        big = b'x' * (4 * 1024 * 1024)

        async def flood():
            try:
                while True:
                    await server.send_text_bytes(big)
            except (ConnectionError, OSError):
                return 'dropped'
        sender = asyncio.ensure_future(flood())
        for _ in range(250):
            await asyncio.sleep(0.02)
            if server.writer.transport.get_write_buffer_size() > 0:
                break
        self.assertGreater(server.writer.transport.get_write_buffer_size(), 0, 'the sender waits in drain()')
        self.assertFalse(sender.done())
        loop = asyncio.get_running_loop()
        began = loop.time()
        try:
            await asyncio.wait_for(server.close(ws.GOING_AWAY, 'stopping', timeout=0.5), 10)
            self.assertLess(loop.time() - began, 0.5 + ws.SHUT_TIMEOUT + 1)
            self.assertTrue(server.closed)
            self.assertEqual(await asyncio.wait_for(sender, 5), 'dropped')
        finally:
            sender.cancel()
            client.writer.transport.abort()

    async def test_a_refused_client_gets_the_status_and_body(self):
        self.busy = True
        with self.assertRaises(ws.HandshakeError) as e:
            await ws.connect_unix_async(self.path)
        self.assertEqual(e.exception.status, 409)
        self.assertIn('busy', str(e.exception))

    async def test_a_blocking_client_talks_to_the_async_server(self):
        client = await asyncio.to_thread(ws.connect_unix, self.path, '/y')
        server, target = await self.accepted.get()
        self.assertEqual(target, '/y')
        await server.send('from async')
        self.assertEqual(await asyncio.to_thread(client.recv, 5), 'from async')
        await asyncio.to_thread(client.send, 'from blocking')
        self.assertEqual(await self.received.get(), 'from blocking')
        await asyncio.to_thread(client.close)
        self.assertEqual(await self.received.get(), ('closed', ws.NORMAL))


if __name__ == '__main__':
    unittest.main()
