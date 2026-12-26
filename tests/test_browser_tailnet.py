"""Exercise the Tailnet dial handshake against a fake Unix socket."""
import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import support  # noqa: F401

from ce_browser_ctl.tailnet import TailnetDialTimeout, TailnetTargetRefused, open_tailnet, ping_tailnet


ADDRESS = '198.51.100.20'
PORT = 5555
WAIT = 3
UPGRADE = (b'HTTP/1.1 101 Switching Protocols\r\n'
           b'cOnNeCtIoN: keep-alive, UpGrAdE\r\n'
           b'uPgRaDe: TS-DIAL\r\n')


async def close_writer(writer):
    writer.close()
    await asyncio.wait_for(writer.wait_closed(), WAIT)


class TailnetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'tailscaled.sock'
        self.connections = asyncio.Queue()
        server = await asyncio.start_unix_server(self.accept, self.path)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)

    def accept(self, reader, writer):
        self.addAsyncCleanup(close_writer, writer)
        self.connections.put_nowait((reader, writer))

    async def close_dial(self, dial):
        dial.cancel()
        result, = await asyncio.gather(dial, return_exceptions=True)
        if isinstance(result, tuple):
            await close_writer(result[1])

    async def start_dial(self, *, timeout=WAIT):
        dial = asyncio.create_task(open_tailnet(ADDRESS, PORT, path=self.path, timeout=timeout))
        self.addAsyncCleanup(self.close_dial, dial)
        reader, writer = await asyncio.wait_for(self.connections.get(), WAIT)
        request = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), WAIT)
        return dial, reader, writer, request

    async def test_upgrade_preserves_binary_data_and_allows_writes(self):
        dial, peer, daemon, request = await self.start_dial()
        self.assertEqual(request, (
            b'POST /localapi/v0/dial HTTP/1.1\r\n'
            b'Host: local-tailscaled.sock\r\n'
            b'Connection: upgrade\r\n'
            b'Upgrade: ts-dial\r\n'
            b'Dial-Host: 198.51.100.20\r\n'
            b'Dial-Port: 5555\r\n'
            b'Dial-Network: tcp\r\n'
            b'Content-Length: 0\r\n\r\n'
        ))
        payload = b'\x00\xff\r\n\r\n' * 2048
        daemon.write(UPGRADE + b'\r\n' + payload)
        reader, writer = await asyncio.wait_for(dial, WAIT)
        self.assertEqual(await asyncio.wait_for(reader.readexactly(len(payload)), WAIT), payload)
        writer.write(b'host:version')
        self.assertEqual(await asyncio.wait_for(peer.readexactly(12), WAIT), b'host:version')

    async def test_ping_uses_the_configured_tailnet_peer_and_accepts_only_its_reply(self):
        for payload, expected in (
            (b'{"IP":"198.51.100.20","NodeIP":"198.51.100.20","LatencySeconds":0.0352}', 35.2),
            (b'{"IP":"198.51.100.20","Err":"timeout","LatencySeconds":0}', None),
            (b'{"IP":"198.51.100.20","NodeIP":"198.51.100.21","LatencySeconds":0.03}', None),
            (b'{"IP":"198.51.100.20","LatencySeconds":true}', None),
            (b'{"IP":"198.51.100.20","LatencySeconds":1e999}', None),
        ):
            with self.subTest(payload=payload):
                check = Mock()
                ping = asyncio.create_task(ping_tailnet(ADDRESS, path=self.path, before_dispatch=check))
                peer, daemon = await asyncio.wait_for(self.connections.get(), WAIT)
                self.assertEqual(await asyncio.wait_for(peer.readuntil(b'\r\n\r\n'), WAIT), (
                    b'POST /localapi/v0/ping?ip=198.51.100.20&type=TSMP HTTP/1.1\r\n'
                    b'Host: local-tailscaled.sock\r\nConnection: close\r\nContent-Length: 0\r\n\r\n'
                ))
                check.assert_called_once_with()
                daemon.write(b'HTTP/1.1 200 OK\r\nContent-Length: '
                             + str(len(payload)).encode() + b'\r\n\r\n' + payload)
                self.assertEqual(await asyncio.wait_for(ping, WAIT), expected)
                self.assertEqual(await asyncio.wait_for(peer.read(1), WAIT), b'')

    async def test_revoked_authority_aborts_the_local_socket_without_dispatch(self):
        entered, release = asyncio.Event(), asyncio.Event()
        writer = Mock(drain=AsyncMock())
        revoked = RuntimeError('fixture authority retired')
        current = True

        async def connect(*_args, **_kwargs):
            entered.set()
            await release.wait()
            return asyncio.StreamReader(), writer

        def check():
            if not current:
                raise revoked

        with patch('ce_browser_ctl.tailnet.asyncio.open_unix_connection', side_effect=connect):
            dial = asyncio.create_task(open_tailnet(ADDRESS, PORT, path=self.path, before_dispatch=check))
            self.addAsyncCleanup(self.close_dial, dial)
            try:
                await asyncio.wait_for(entered.wait(), WAIT)
                current = False
            finally:
                release.set()
            with self.assertRaises(RuntimeError) as failure:
                await asyncio.wait_for(dial, WAIT)
        self.assertIs(failure.exception, revoked)
        writer.write.assert_not_called()
        writer.drain.assert_not_awaited()
        writer.transport.abort.assert_called_once_with()

    async def test_nonupgrade_and_malformed_responses_close_the_socket(self):
        for head in (
            UPGRADE.replace(b'101 Switching Protocols', b'200 OK'),
            b'HTTP/1.1 200 OK\r\nDial-Self: true\r\nDial-Addr: 192.0.2.1:5555\r\n',
            UPGRADE + b'Dial-Self: true\r\n',
            UPGRADE.replace(b'101 ', b'1010 '),
            UPGRADE.replace(b'HTTP/1.1', b'HTTP/1.0'),
            UPGRADE.replace(b'UpGrAdE\r\n', b'not-upgrade\r\n'),
            UPGRADE.replace(b'uPgRaDe: TS-DIAL\r\n', b''),
            UPGRADE.replace(b'TS-DIAL', b'other'),
            UPGRADE + b'Upgrade: other\r\n',
            UPGRADE + b'Malformed header\r\n',
            UPGRADE + b'Invalid : value\r\n',
            UPGRADE + b'Extra: invalid\x00value\r\n',
        ):
            with self.subTest(response=head):
                dial, peer, daemon, _ = await self.start_dial()
                daemon.write(head + b'\r\n')
                with self.assertRaises(OSError) as raised:
                    await asyncio.wait_for(dial, WAIT)
                self.assertNotIsInstance(raised.exception, TimeoutError)
                self.assertEqual(await asyncio.wait_for(peer.read(1), WAIT), b'')

    async def test_oversize_head_closes_even_without_a_terminator(self):
        dial, peer, daemon, _ = await self.start_dial()
        daemon.write(UPGRADE + b'Extra: ' + b'x' * 16384)
        with self.assertRaises(OSError) as raised:
            await asyncio.wait_for(dial, WAIT)
        self.assertNotIsInstance(raised.exception, TimeoutError)
        self.assertEqual(await asyncio.wait_for(peer.read(1), WAIT), b'')

    async def test_gateway_failure_distinguishes_refusal_from_timeout_without_echoing_its_body(self):
        for ending, error_type in ((b'connect: connection refused', ConnectionRefusedError),
                                   (b'i/o timeout', TailnetDialTimeout)):
            with self.subTest(error_type=error_type):
                dial, peer, daemon, _ = await self.start_dial()
                body = f'synthetic private dial detail: dial tcp {ADDRESS}:{PORT}: '.encode() + ending + b'\n'
                daemon.write(b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: '
                             + str(len(body)).encode() + b'\r\n\r\n' + body)
                with self.assertRaises(error_type) as failed:
                    await asyncio.wait_for(dial, WAIT)
                self.assertNotIn('synthetic private dial detail', str(failed.exception))
                self.assertEqual(await asyncio.wait_for(peer.read(1), WAIT), b'')

    async def test_local_socket_timeout_does_not_claim_the_remote_port_timed_out(self):
        with patch('ce_browser_ctl.tailnet.asyncio.open_unix_connection', side_effect=TimeoutError):
            with self.assertRaises(TimeoutError) as failed:
                await open_tailnet(ADDRESS, PORT, path=self.path)
        self.assertNotIsInstance(failed.exception, TailnetDialTimeout)

    async def test_gateway_refusal_of_exact_target_has_its_own_error_type(self):
        dial, _, daemon, _ = await self.start_dial()
        body = f'dial tcp {ADDRESS}:{PORT}: connect: connection refused\n'.encode()
        daemon.write(b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: '
                     + str(len(body)).encode() + b'\r\n\r\n' + body)
        with self.assertRaises(TailnetTargetRefused):
            await asyncio.wait_for(dial, WAIT)

    async def test_local_socket_refusal_does_not_claim_the_fold_refused_the_port(self):
        with patch('ce_browser_ctl.tailnet.asyncio.open_unix_connection', side_effect=ConnectionRefusedError):
            with self.assertRaises(ConnectionRefusedError) as failed:
                await open_tailnet(ADDRESS, PORT, path=self.path)
        self.assertNotIsInstance(failed.exception, TailnetTargetRefused)

    async def test_gateway_resolve_error_does_not_claim_the_remote_port_timed_out(self):
        dial, peer, daemon, _ = await self.start_dial()
        body = b'dial tcp: lookup fixture: i/o timeout\n'
        daemon.write(b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body)
        with self.assertRaises(OSError) as failed:
            await dial
        self.assertNotIsInstance(failed.exception, TailnetDialTimeout)
        self.assertEqual(await asyncio.wait_for(peer.read(1), WAIT), b'')

    async def test_unrelated_timeout_on_the_next_line_is_not_a_target_dial_timeout(self):
        dial, peer, daemon, _ = await self.start_dial()
        body = f'dial tcp {ADDRESS}:{PORT}: no route to host\nlocal API read: i/o timeout\n'.encode()
        daemon.write(b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body)
        with self.assertRaises(OSError) as failed:
            await dial
        self.assertNotIsInstance(failed.exception, TailnetDialTimeout)
        self.assertEqual(await asyncio.wait_for(peer.read(1), WAIT), b'')

    async def test_eof_during_response_closes_the_socket(self):
        dial, peer, daemon, _ = await self.start_dial()
        daemon.write(UPGRADE)
        daemon.write_eof()
        with self.assertRaises(asyncio.IncompleteReadError):
            await asyncio.wait_for(dial, WAIT)
        self.assertEqual(await asyncio.wait_for(peer.read(1), WAIT), b'')

    async def test_response_timeout_closes_the_socket(self):
        dial, peer, _, _ = await self.start_dial(timeout=0.5)
        done, _ = await asyncio.wait({dial}, timeout=WAIT)
        self.assertIn(dial, done)
        with self.assertRaises(TimeoutError):
            dial.result()
        self.assertEqual(await asyncio.wait_for(peer.read(1), WAIT), b'')

    async def test_cancellation_closes_the_socket_while_response_is_withheld(self):
        dial, peer, _, _ = await self.start_dial()
        dial.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(dial, WAIT)
        self.assertEqual(await asyncio.wait_for(peer.read(1), WAIT), b'')

    async def test_invalid_destination_fails_before_connecting(self):
        with patch('ce_browser_ctl.tailnet.asyncio.open_unix_connection', new_callable=AsyncMock) as connect:
            for address, port in (
                ('fold.example', PORT), ('::1', PORT), ('127.0.0.1', PORT),
                ('100.63.255.255', PORT), ('100.128.0.0', PORT),
                (ADDRESS + '\r\nExtra: value', PORT),
                (ADDRESS, 0), (ADDRESS, -1), (ADDRESS, 65536), (ADDRESS, True), (ADDRESS, str(PORT)),
            ):
                with self.subTest(address=address, port=port), self.assertRaises(OSError):
                    await open_tailnet(address, port, path=self.path)
            connect.assert_not_called()


if __name__ == '__main__':
    unittest.main()
