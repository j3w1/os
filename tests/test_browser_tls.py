"""Private viewer TLS, mocked: fixture netlink bytes, temporary sockets and throwaway certificates.

No installed settings, certificate, /proc file or real netlink is read. The end-to-end tests use real TLS on a
temporary listener, with an injected kernel uid, and a fake UI receiving C3's authority and plaintext.
The tests prove the transport, not tailscaled's live forwarding or systemd's installed confinement.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextlib
import functools
import ipaddress
import json
import os
import pathlib
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

import support  # noqa: F401
from support import ROOT
import om_core
import om_browser_tls as T
import om_browser_certs as certs
import om_browser_instances as instances
from om_browser_ui import settings
from test_browser_ui import GATEWAY, setUpModule

TAILNET_HOST = f'{om_core.DEV_HOST}.tail0000.ts.net'
VIEWER_HOST = instances.UNIFIED_VIEWER_NAME
PROXY4 = T.Proxy(socket.AF_INET, '100.64.0.33', '100.64.0.10', 43210, 443)
PROXY6 = T.Proxy(socket.AF_INET6, 'fd7a:115c:a1e0::7', 'fd7a:115c:a1e0::1', 43211, 443)


def doc(**changes):
    out = {'schema_version': 1, 'owner_login': 'owner@example.com', 'origin': 'https://' + TAILNET_HOST,
           'port': 443, 'frame_ancestors': [], 'self_addresses': ['100.64.0.10'],
           'refused_peers': {GATEWAY: []}, 'names': [VIEWER_HOST]}
    return dict(out, **changes)


def diag_reply(peer, local, uid=0, *, state=1, inode=12345):
    """Fixture inet_diag_msg, with no use of the request packer or the parser under test."""
    source, destination = ipaddress.ip_address(peer[0]), ipaddress.ip_address(local[0])
    family = socket.AF_INET if source.version == 4 else socket.AF_INET6
    payload = bytes((family, state, 0, 0)) + struct.pack('!HH', peer[1], local[1])
    payload += source.packed + b'\0' * (16 - len(source.packed))
    payload += destination.packed + b'\0' * (16 - len(destination.packed))
    payload += struct.pack('=IIIIIIII', 0, 123, 456, 0, 0, 0, uid, inode)
    return struct.pack('=IHHII', 88, 20, 0, 1, 999) + payload


class PeerTests(unittest.TestCase):
    def test_exact_request_packing_is_not_a_dump(self):
        for peer, local, family, addresses in (
                (('127.0.0.1', 40000), ('127.0.0.1', 443), socket.AF_INET,
                 bytes.fromhex('7f000001' + '00' * 12 + '7f000001' + '00' * 12)),
                (('::1', 40000, 0, 0), ('::1', 443, 0, 0), socket.AF_INET6,
                 bytes.fromhex('00' * 15 + '01' + '00' * 15 + '01'))):
            with self.subTest(family=family):
                packet = T._diag_request(peer, local)
                self.assertEqual(struct.unpack('=IHHII', packet[:16]), (72, 20, 1, 1, 0))
                self.assertEqual(packet[16:20], bytes((family, 6, 0, 0)))
                self.assertEqual(packet[20:24], (2).to_bytes(4, sys.byteorder))
                self.assertEqual(packet[24:28], bytes.fromhex('9c4001bb'), 'peer is the connecting socket, not the accept')
                self.assertEqual(packet[28:60], addresses)
                self.assertEqual(packet[60:], b'\0' * 4 + b'\xff' * 8)

    def test_exact_connecting_socket_uid_from_ipv4_and_ipv6_fixture_replies(self):
        for peer, local in ((('127.0.0.1', 40000), ('127.0.0.1', 443)),
                            (('::1', 40001, 0, 0), ('::1', 443, 0, 0))):
            for uid in (0, 1000):
                with self.subTest(peer=peer, uid=uid):
                    exchange = Mock(return_value=diag_reply(peer, local, uid))
                    self.assertEqual(T.peer_uid(peer, local, exchange), uid)
                    exchange.assert_called_once_with(T._diag_request(peer, local))
                    with self.assertRaises(T.Refused):
                        T.peer_uid(peer, local, Mock(return_value=diag_reply(local, peer, 0)))

    def test_ipv6_addresses_and_mapped_ipv4_compare_exactly(self):
        peer, local = ('fd7a:115c:a1e0::1234', 40002), ('fd7a:115c:a1e0::1', 443)
        self.assertEqual(T.peer_uid(peer, local, Mock(return_value=diag_reply(peer, local))), 0)
        mapped = diag_reply(('::ffff:127.0.0.1', 40002), ('::ffff:127.0.0.1', 443))
        self.assertEqual(T.peer_uid(('127.0.0.1', 40002), ('127.0.0.1', 443), Mock(return_value=mapped)), 0)

    def test_missing_duplicate_malformed_or_failed_evidence_is_refused(self):
        peer, local = ('127.0.0.1', 40000), ('127.0.0.1', 443)
        good = diag_reply(peer, local)
        cases = [b'', good[:-1], good * 2, struct.pack('=IHHIIi', 20, 2, 0, 1, 0, -2)]  # NLMSG_ERROR/ENOENT
        for offset, replacement in ((4, b'\x03\0'), (6, b'\x02\0'), (8, (2).to_bytes(4, sys.byteorder)),
                                    (16, b'\x01'), (20, b'\0\0'), (24, b'\x08'), (40, b'\x08')):
            cases.append(good[:offset] + replacement + good[offset + len(replacement):])
        for data in cases:
            with self.subTest(data=data.hex()), self.assertRaises(T.Refused):
                T.peer_uid(peer, local, Mock(return_value=data))
        for failure in (PermissionError, TimeoutError, OSError):
            with self.subTest(failure=failure), self.assertRaises(T.Refused):
                T.peer_uid(peer, local, Mock(side_effect=failure))

    def test_timewait_root_uid_and_zero_inode_never_prove_a_live_peer(self):
        peer, local = ('127.0.0.1', 40000), ('127.0.0.1', 443)

        def fixture(state=1, inode=12345):
            reply = diag_reply(peer, local, 0, state=state, inode=inode)
            # Keep the previous table-reader seam usable by the reviewed baseline: the same
            # regression must expose its uid-0 timewait bug, not merely reject a new byte format.
            address = '%08X' % int.from_bytes(socket.inet_pton(socket.AF_INET, peer[0]), sys.byteorder)
            row = ('header\n0: ' + address + ':9C40 ' + address + ':01BB %02X 0:0 0:0 0 0 0 %d\n' % (state, inode))
            return Mock(side_effect=lambda request: reply if isinstance(request, bytes)
                        else row if request.endswith('/tcp') else 'header\n')

        self.assertEqual(T.peer_uid(peer, local, fixture()), 0, 'the fixture proves a live root socket')
        for state, inode in ((5, 0), (6, 0), (5, 12345), (6, 12345), (1, 0)):
            with self.subTest(state=state, inode=inode), self.assertRaises(T.Refused):
                T.peer_uid(peer, local, fixture(state, inode))

    def test_exchange_requires_a_kernel_sender_and_an_untruncated_datagram(self):
        with patch.object(T.socket, 'socket') as constructor:
            netlink = constructor.return_value.__enter__.return_value
            netlink.recvmsg.return_value = (b'reply', [], 0, (0, 0))
            self.assertEqual(T._diag_exchange(b'request'), b'reply')
            constructor.assert_called_once_with(socket.AF_NETLINK, socket.SOCK_RAW | socket.SOCK_CLOEXEC, 4)
            netlink.settimeout.assert_called_once_with(T.LOOKUP_TIMEOUT)
            netlink.connect.assert_called_once_with((0, 0))
            netlink.sendall.assert_called_once_with(b'request')
            for flags, sender in ((socket.MSG_TRUNC, (0, 0)), (0, (123, 0))):
                netlink.recvmsg.return_value = (b'reply', [], flags, sender)
                with self.assertRaises(ValueError):
                    T._diag_exchange(b'request')


class RetryTests(unittest.TestCase):
    def test_each_cause_logs_again_after_an_hour_with_a_mocked_clock(self):
        clock = Mock(return_value=0)
        warned = T.RateLimit(clock=clock)
        with self.assertLogs('om_browser_tls', level='WARNING') as logged:
            warned.warn('peer refused')
            warned.warn('peer refused')
            warned.warn('certificate unavailable')
            clock.return_value = 3599
            warned.warn('peer refused')
            clock.return_value = 3600
            warned.warn('peer refused')
            warned.warn('certificate unavailable')
        self.assertEqual(len(logged.output), 4)

    def test_failed_certificate_load_retries_without_any_file_change(self):
        clock = Mock(return_value=0)
        bad, good = Mock(), Mock()
        bad.load_cert_chain.side_effect = OSError('transient failure')
        pair = {'version': 'same', 'chain': '/fixture/chain', 'key': '/fixture/key'}
        certificates = T.Certificates(doc(), current=Mock(return_value=pair), clock=clock)
        with patch.object(certificates, '_stamp', return_value=('unchanged',)), \
                patch.object(certs, 'describe', return_value={'names': [VIEWER_HOST], 'days_left': 30}), \
                patch.object(T, 'context', side_effect=[bad, good]) as load:
            self.assertEqual(certificates.contexts(), {})
            clock.return_value = T.CERTIFICATE_RETRY - .01
            self.assertEqual(certificates.contexts(), {})
            self.assertEqual(load.call_count, 1)
            clock.return_value = T.CERTIFICATE_RETRY
            self.assertEqual(certificates.contexts(), {VIEWER_HOST: good})
            clock.return_value += T.CERTIFICATE_RETRY
            self.assertEqual(certificates.contexts(), {VIEWER_HOST: good})
            self.assertEqual(load.call_count, 2, 'a good context remains cached')


class ProxyTests(unittest.TestCase):
    def test_tcp4_tcp6_and_ignored_tlvs(self):
        for proxy in (PROXY4, PROXY6):
            self.assertEqual(T.parse_proxy_header(proxy.header()), proxy)
            self.assertEqual(T.parse_proxy_header(proxy.header('untrusted.example')), proxy)
        # A header of exactly 512 bytes is accepted, its TLV discarded.
        extra = struct.pack('!BH', 0xEE, 481) + b'x' * 481
        header = PROXY4.header()[:14] + struct.pack('!H', 496) + PROXY4.header()[16:] + extra
        self.assertEqual(len(header), 512)
        self.assertEqual(T.parse_proxy_header(header), PROXY4)

    def test_every_malformed_header_refuses(self):
        good = PROXY4.header()
        cases = {'short fixed header': good[:15], 'wrong signature': b'x' + good[1:],
                 'v1': good[:12] + b'\x11' + good[13:], 'LOCAL command': good[:12] + b'\x20' + good[13:],
                 'unknown command': good[:12] + b'\x22' + good[13:],
                 'UNSPEC': good[:13] + b'\x00' + good[14:], 'UDP': good[:13] + b'\x12' + good[14:],
                 'UNIX': good[:13] + b'\x31' + good[14:], 'short address': good[:14] + b'\0\x0b' + good[16:-1],
                 'over limit': good[:14] + struct.pack('!H', 497) + b'x' * 497,
                 'incomplete payload': good[:-1], 'extra bytes': good + b'x',
                 'short TLV': good[:14] + b'\0\x0d' + good[16:] + b'\x02',
                 'truncated TLV': good[:14] + b'\0\x0f' + good[16:] + b'\x02\0\x01'}
        for name, header in cases.items():
            with self.subTest(name), self.assertRaises(T.Refused):
                T.parse_proxy_header(header)

    def test_only_tailnet_sources(self):
        for family, addresses in ((socket.AF_INET, ('127.0.0.1', '192.168.99.3', '8.8.8.8', '100.63.255.255', '100.128.0.0')),
                                  (socket.AF_INET6, ('::1', '2001:db8::1', 'fd7a:115c:a1df::1', '::ffff:100.64.0.33'))):
            destination = PROXY4.destination if family == socket.AF_INET else PROXY6.destination
            for source in addresses:
                with self.subTest(source), self.assertRaisesRegex(T.Refused, 'not a Tailscale address'):
                    T.parse_proxy_header(T.Proxy(family, source, destination, 1000, 443).header())
        for source in ('100.64.0.0', '100.127.255.255'):
            self.assertEqual(T.parse_proxy_header(T.Proxy(socket.AF_INET, source, '100.64.0.10', 1, 443).header()).source,
                             source)


class ActivationTests(unittest.TestCase):
    def test_activated_name_selects_only_the_registry_address(self):
        for names in ('tls',):
            sockets = []
            for name in names.split(':'):
                sock = Mock(family=socket.AF_INET, type=socket.SOCK_STREAM)
                sock.getsockname.return_value = ('127.0.0.1', 443)
                sock.getsockopt.return_value = 1
                sockets.append(sock)
            env = {'LISTEN_PID': str(os.getpid()), 'LISTEN_FDS': '1', 'LISTEN_FDNAMES': names}
            with patch.object(T.socket, 'socket', side_effect=sockets):
                result = T.listen_sockets(env, start=30)
            self.assertEqual([instance.name for instance, _ in result],
                             ['main'])
            self.assertEqual(env, {})
            for sock in sockets:
                sock.set_inheritable.assert_called_once_with(False)

    def test_unknown_duplicate_or_swapped_socket_names_refuse_without_binding(self):
        for names in ('tls:tls', 'tls:unknown', 'tls', ''):
            env = {'LISTEN_PID': str(os.getpid()), 'LISTEN_FDS': '2', 'LISTEN_FDNAMES': names}
            with patch.object(T.socket, 'socket') as constructor, self.assertRaises(T.Refused):
                T.listen_sockets(env)
            constructor.assert_not_called()
        source_on_main = Mock(family=socket.AF_INET, type=socket.SOCK_STREAM)
        source_on_main.getsockname.return_value = ('127.0.0.1', 444)
        source_on_main.getsockopt.return_value = 1
        with patch.object(T.socket, 'socket', return_value=source_on_main), self.assertRaises(T.Refused):
            T.listen_sockets({'LISTEN_PID': str(os.getpid()), 'LISTEN_FDS': '1', 'LISTEN_FDNAMES': 'tls'})
        source_on_main.close.assert_called_once_with()

    def test_main_socket_bytes_stay_fixed(self):
        main = instances.render((ROOT / 'kit/templates/om-browser-tls.socket').read_text(), instances.MAIN)
        self.assertIn('ListenStream=127.0.0.1:443\nAccept=no\nNoDelay=yes\nFileDescriptorName=tls\n', main)

    def test_activation_is_required_and_validated_without_a_bind_fallback(self):
        for env in ({}, {'LISTEN_PID': '0', 'LISTEN_FDS': '1'},
                    {'LISTEN_PID': str(os.getpid()), 'LISTEN_FDS': '2'}):
            with self.subTest(env), patch.object(T.socket, 'socket') as constructor, self.assertRaises(T.Refused):
                T.listen_socket(env)
            constructor.assert_not_called()
        with socket.socket() as original:
            original.bind(('127.0.0.1', 0))
            original.listen()
            env = {'LISTEN_PID': str(os.getpid()), 'LISTEN_FDS': '1', 'LISTEN_FDNAMES': 'tls'}
            with patch.object(T, 'VIEWER_TLS_ADDRESS', original.getsockname()):
                got = T.listen_socket(env, start=os.dup(original.fileno()))
            self.addCleanup(got.close)
            self.assertEqual(got.getsockname(), original.getsockname())
            self.assertFalse(os.get_inheritable(got.fileno()))
            self.assertEqual(env, {})
            with self.assertRaises(T.Refused):
                T.listen_socket({'LISTEN_PID': str(os.getpid()), 'LISTEN_FDS': '1'}, start=os.dup(original.fileno()))
        with socket.socket() as unbound:
            with patch.object(T, 'VIEWER_TLS_ADDRESS', unbound.getsockname()), self.assertRaises(T.Refused):
                T.listen_socket({'LISTEN_PID': str(os.getpid()), 'LISTEN_FDS': '1'}, start=os.dup(unbound.fileno()))

    def test_refusal_exit_codes_match_systemds_restart_prevention(self):
        with patch.object(T.os, 'geteuid', return_value=1000):
            self.assertEqual(T.main(), T.NOT_ROOT)
        with patch.object(T.os, 'geteuid', return_value=0), patch.dict(os.environ, {}, clear=True):
            self.assertEqual(T.main(), T.NO_SOCKET)
        unit = (ROOT / 'kit/templates/om-browser-tls.service').read_text()
        self.assertIn('RestartPreventExitStatus=' + str(T.NOT_ROOT) + ' ' + str(T.NO_SOCKET), unit)

    def test_sd_notify_uses_only_the_injected_notify_socket(self):
        with tempfile.TemporaryDirectory() as d, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
            address = str(pathlib.Path(d) / 'notify')
            receiver.bind(address)
            receiver.settimeout(2)
            with patch.dict(os.environ, {'NOTIFY_SOCKET': address}):
                self.assertTrue(T.notify('READY=1'))
            self.assertEqual(receiver.recv(100), b'READY=1')
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(T.notify('READY=1'))


class RawSocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_main_listener_requires_root_proof_before_any_header_or_route_read(self):
        for instance in (instances.MAIN,):
            server = T.Terminator(doc(), lookup=Mock(return_value=1000))
            self.addCleanup(server.lookup_pool.shutdown, False)
            with patch.object(T, 'read_proxy_header', new_callable=AsyncMock) as read, \
                    patch.object(server, 'routes', side_effect=AssertionError('routes read before peer proof')) as routes:
                await server.connection(Mock(), instance)
            read.assert_not_awaited()
            routes.assert_not_called()

    async def test_an_unwrap_error_still_flushes_close_notify_and_shuts_down_writes(self):
        tls = object.__new__(T.TLS)
        tls.tls, tls.sock, tls.flush = Mock(), Mock(), AsyncMock()
        tls.plaintext, tls.input_finished = bytearray(), False
        tls.tls.read.side_effect = ssl.SSLWantReadError()
        tls.tls.unwrap.side_effect = ssl.SSLError('APPLICATION_DATA_AFTER_CLOSE_NOTIFY')
        await tls.write_eof()
        tls.flush.assert_awaited_once()
        tls.sock.shutdown.assert_called_once_with(socket.SHUT_WR)
        self.assertTrue(tls.input_finished)

    async def test_the_header_is_read_exactly_even_when_the_clienthello_arrives_with_it(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        left.setblocking(False)
        right.sendall(PROXY4.header() + b'CLIENTHELLO')
        self.assertEqual(await T.read_proxy_header(left), PROXY4)
        self.assertEqual(await asyncio.get_running_loop().sock_recv(left, 100), b'CLIENTHELLO')

    async def test_an_incomplete_header_has_a_deadline(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        left.setblocking(False)
        right.sendall(PROXY4.header()[:20])
        with patch.object(T, 'HEADER_TIMEOUT', .02), self.assertRaises(TimeoutError):
            await T.read_proxy_header(left)

    async def test_nonroot_missing_and_duplicate_peers_are_closed_unread_and_logged_once(self):
        for answer in (1000, T.Refused('peer socket not found; closed unread'),
                       T.Refused('peer socket ambiguous; closed unread')):
            server = T.Terminator(doc(), lookup=Mock(side_effect=answer) if isinstance(answer, Exception)
                                  else Mock(return_value=answer))
            with self.subTest(answer=str(answer)), patch.object(T, 'read_proxy_header', new_callable=AsyncMock) as read, \
                    self.assertLogs('om_browser_tls', level='WARNING') as logs:
                for _ in range(2):
                    sock = Mock()
                    await server.connection(sock)
                    sock.close.assert_called_once()
            self.assertEqual(len(logs.output), 1)
            read.assert_not_awaited()

    async def test_connection_cap_closes_excess_connections_unread(self):
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            server = T.Terminator(doc(), lookup=Mock(side_effect=AssertionError('read beyond cap')), limit=0)
            with patch.object(T, 'notify'), self.assertLogs('om_browser_tls', level='WARNING'):
                task = asyncio.create_task(server.serve(listener))
                try:
                    with socket.socket() as client:
                        client.setblocking(False)
                        await asyncio.get_running_loop().sock_connect(client, listener.getsockname())
                        self.assertEqual(await asyncio.wait_for(asyncio.get_running_loop().sock_recv(client, 1), 2), b'')
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            server.lookup.assert_not_called()


@unittest.skipIf(shutil.which('openssl') is None, 'openssl is absent; TLS tests need throwaway certificates')
class EndToEndTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.assets = tempfile.TemporaryDirectory()
        cls.pairs = {}
        for name, host in (('a', VIEWER_HOST), ('a-new', VIEWER_HOST)):
            key, chain = (pathlib.Path(cls.assets.name) / (name + suffix) for suffix in ('.key', '.crt'))
            # Distinct subjects let the client select each self-signed trust anchor even when
            # OpenSSL omits AKI; the rotated pair must differ despite sharing the same SAN.
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256', '-nodes',
                            '-keyout', str(key), '-out', str(chain), '-days', '2', '-subj', '/CN=' + name,
                            '-addext', 'subjectAltName=DNS:' + host], check=True, capture_output=True)
            cls.pairs[name] = chain.read_text(), key.read_text()

    @classmethod
    def tearDownClass(cls):
        cls.assets.cleanup()

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(certs, 'OWNER_UID', os.getuid()))
        self.stack.enter_context(patch.object(settings, 'OWNER_UID', os.getuid()))
        self.stack.enter_context(patch.dict(os.environ, {}, clear=True))
        self.store = self.root / 'certificates'
        certs.install('dev', *self.pairs['a'], root=self.store)
        self.seen = asyncio.Queue()
        self.ui_mode = 'echo'
        self.ui_tasks = set()
        self.ui = await asyncio.start_unix_server(self.ui_client, path=str(self.root / 'ui'))
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen()
        self.server = T.Terminator(doc(), self.root / 'ui', lookup=lambda peer, local: 0,
                                   current=functools.partial(certs.current, root=self.store))
        self.serving = asyncio.create_task(self.server.serve(self.listener))
        self.clients = []

    async def asyncTearDown(self):
        for writer in self.clients:
            writer.close()
            with contextlib.suppress(OSError, ssl.SSLError):
                await writer.wait_closed()
        self.serving.cancel()
        await asyncio.gather(self.serving, return_exceptions=True)
        self.listener.close()
        self.ui.close()
        await self.ui.wait_closed()
        for task in self.ui_tasks:
            task.cancel()
        await asyncio.gather(*self.ui_tasks, return_exceptions=True)

    async def ui_client(self, reader, writer):
        task = asyncio.current_task()
        self.ui_tasks.add(task)
        try:
            if self.ui_mode == 'identity':
                await self.app.connection(reader, writer)
                return
            head = await reader.readexactly(16)
            header = head + await reader.readexactly(struct.unpack('!H', head[14:16])[0])
            if self.ui_mode == 'queued-eof':
                first = await reader.readexactly(10)
                # Hold the UI's receive side while small device records fill the relay's BIO.
                await asyncio.sleep(.1)
                writer.write(b'UI REPLY')
                await writer.drain()
                writer.write_eof()
                await self.seen.put((header, first + await reader.read()))
                return
            if self.ui_mode == 'after-eof':
                payload = await reader.read()
                await self.seen.put((header, payload))
                writer.write(payload.upper())
                await writer.drain()
                writer.write_eof()
                return
            if self.ui_mode == 'eof-first':
                writer.write(b'UI EOF')
                await writer.drain()
                writer.write_eof()
                payload = await reader.read()
                await self.seen.put((header, payload))
                return
            if self.ui_mode == 'blocked-output':
                async def send():
                    for _ in range(32):
                        writer.write(b'x' * 65536)
                        await writer.drain()
                        self.ui_sent += 1
                sender = asyncio.create_task(send())
                try:
                    payload = await reader.readexactly(len(b'client control'))
                    await self.seen.put((header, payload))
                    await sender
                finally:
                    sender.cancel()
                    await asyncio.gather(sender, return_exceptions=True)
                return
            while payload := await reader.read(65536):
                await self.seen.put((header, payload))
                writer.write(payload.upper())
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            self.ui_tasks.discard(task)

    def client_context(self):
        # Trust only these throwaway certificates, never the machine's installed CA store.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cadata=self.pairs['a'][0] + self.pairs['a-new'][0])
        ctx.set_alpn_protocols(['h2', 'http/1.1'])
        return ctx

    async def connect(self, host=VIEWER_HOST, proxy=PROXY4, header=None, receive_buffer=None, context=None):
        raw = socket.socket()
        raw.setblocking(False)
        if receive_buffer:
            raw.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, receive_buffer)
        try:
            await asyncio.get_running_loop().sock_connect(raw, self.listener.getsockname())
            await asyncio.get_running_loop().sock_sendall(raw, proxy.header() if header is None else header)
            reader, writer = await asyncio.open_connection(sock=raw, ssl=context if context is not None else self.client_context(), server_hostname=host,
                                                          ssl_handshake_timeout=2)
        except BaseException:
            raw.close()
            raise
        self.clients.append(writer)
        return reader, writer

    async def exchange(self, host=VIEWER_HOST, proxy=PROXY4, payload=b'get / HTTP/1.1\r\n\r\n'):
        reader, writer = await self.connect(host, proxy)
        tls = writer.get_extra_info('ssl_object')
        self.assertEqual(tls.selected_alpn_protocol(), 'http/1.1')
        self.assertIn(tls.version(), ('TLSv1.2', 'TLSv1.3'))
        writer.write(payload)
        await writer.drain()
        self.assertEqual(await asyncio.wait_for(reader.readexactly(len(payload)), 2), payload.upper())
        header, plain = await asyncio.wait_for(self.seen.get(), 2)
        self.assertEqual(plain, payload)
        self.assertEqual(T.parse_proxy_header(header), proxy)
        offset = 28 if proxy.family == socket.AF_INET else 52
        authority = host.lower().encode()
        self.assertEqual(header[offset:], struct.pack('!BH', 2, len(authority)) + authority,
                         'exactly one authority, with no forwarded TLV')
        return tls.getpeercert(binary_form=True)

    async def test_private_name_ipv4_ipv6_plaintext_and_exactly_one_lowercase_authority(self):
        a = await self.exchange(VIEWER_HOST.upper())
        b = await self.exchange(VIEWER_HOST, PROXY6)
        self.assertEqual(a, ssl.PEM_cert_to_DER_cert(self.pairs['a'][0]))
        self.assertEqual(b, a)

    async def test_tls12_is_supported_and_the_only_alpn_offer_is_http11(self):
        ctx = self.client_context()
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        with patch.object(self, 'client_context', return_value=ctx):
            _, writer = await self.connect()
        self.assertEqual(writer.get_extra_info('ssl_object').version(), 'TLSv1.2')
        self.assertEqual(writer.get_extra_info('ssl_object').selected_alpn_protocol(), 'http/1.1')
        self.assertEqual(T.context().minimum_version, ssl.TLSVersion.TLSv1_2)

    async def test_tailscaled_tlvs_are_discarded_and_authority_comes_only_from_sni(self):
        reader, writer = await self.connect(VIEWER_HOST, header=PROXY4.header('forged.example'))
        writer.write(b'hello')
        await writer.drain()
        self.assertEqual(await asyncio.wait_for(reader.readexactly(5), 2), b'HELLO')
        header, _ = await asyncio.wait_for(self.seen.get(), 2)
        self.assertEqual(header, PROXY4.header(VIEWER_HOST))

    async def test_full_duplex_copy_handles_many_tls_records_with_backpressure(self):
        reader, writer = await self.connect()
        payload = bytes(range(256)) * 8192

        async def send():
            for offset in range(0, len(payload), 32768):
                writer.write(payload[offset:offset + 32768])
                await writer.drain()
        sender = asyncio.create_task(send())
        try:
            async with asyncio.timeout(5):
                self.assertEqual(await reader.readexactly(len(payload)), payload.upper())
                await sender
                received = bytearray()
                while len(received) < len(payload):
                    _, part = await self.seen.get()
                    received.extend(part)
                self.assertEqual(received, payload)
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)

    async def test_main_listener_never_routes_by_proxy_destination(self):
        reader, writer = await self.connect(VIEWER_HOST, proxy=T.Proxy(socket.AF_INET, '100.64.0.33', '100.64.0.10', 1, 8443))
        writer.write(b'main'); await writer.drain()
        self.assertEqual(await asyncio.wait_for(reader.readexactly(4), 2), b'MAIN')
        self.assertEqual((await self.seen.get())[1], b'main')

    async def test_a_blocked_output_does_not_block_plaintext_arriving_in_the_other_direction(self):
        self.ui_mode, self.ui_sent = 'blocked-output', 0
        original = self.server.connection

        async def small_send_buffer(sock):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            await original(sock)
        self.server.connection = small_send_buffer
        _, writer = await self.connect(receive_buffer=4096)
        # Let the unread output fill the bounded TLS/stream/kernel buffers, without reading it.
        async with asyncio.timeout(5):
            while not self.ui_sent:
                await asyncio.sleep(.01)
            previous = -1
            while previous != self.ui_sent:
                previous = self.ui_sent
                await asyncio.sleep(.05)
        self.assertLess(self.ui_sent, 32, 'UI output is held by backpressure')
        try:
            writer.write(b'client control')
            await writer.drain()
            _, plain = await asyncio.wait_for(self.seen.get(), 2)
            self.assertEqual(plain, b'client control', 'the reverse stream still makes progress')
        finally:
            writer.transport.abort()

    async def test_unknown_and_missing_sni_fail_the_handshake(self):
        for host in ('unknown.example', ''):
            with self.subTest(host=host), self.assertRaises((OSError, ssl.SSLError)):
                # An empty hostname sends no SNI (check_hostname must be off for this refusal test).
                ctx = self.client_context()
                ctx.check_hostname = False
                with patch.object(self, 'client_context', return_value=ctx):
                    await self.connect(host)
        self.assertTrue(self.seen.empty())

    async def test_a_missing_or_invalid_shared_certificate_closes_tls(self):
        (self.store / 'dev/current').unlink()
        with self.assertRaises((OSError, ssl.SSLError)):
            await self.connect()
        version = certs.install('dev', *self.pairs['a'], root=self.store)
        (version / certs.CHAIN).write_text('not a certificate')
        with self.assertRaises((OSError, ssl.SSLError)):
            await self.connect()
        certs.install('dev', *self.pairs['a'], root=self.store)
        (version / certs.KEY).write_text(self.pairs['a-new'][1])
        with self.assertRaises((OSError, ssl.SSLError)):
            await self.connect()
        certs.install('dev', *self.pairs['a'], root=self.store)
        await self.exchange()

    async def test_atomic_rotation_and_file_change_are_loaded_without_restart(self):
        first = await self.exchange()
        version = certs.install('dev', *self.pairs['a-new'], root=self.store)
        second = await self.exchange()
        self.assertNotEqual(first, second)
        self.assertEqual(second, ssl.PEM_cert_to_DER_cert(self.pairs['a-new'][0]))
        # Detect an in-place change too, even though the version link is the same.
        (version / certs.CHAIN).write_text(self.pairs['a'][0])
        (version / certs.KEY).write_text(self.pairs['a'][1])
        self.assertEqual(await self.exchange(), first)
        self.server.certificates.reload()
        self.assertEqual(await self.exchange(VIEWER_HOST), first)

    async def test_unusable_settings_refuse_every_connection(self):
        for fixed in (doc(owner_login=None), doc(self_addresses=[]), doc(refused_peers={})):
            self.server.certificates.source = settings.Source(fixed=fixed)
            with self.subTest(fixed=fixed), self.assertRaises((OSError, ssl.SSLError)):
                await self.connect()
        self.server.certificates.source = settings.Source(path=self.root / 'missing-settings')
        with self.assertRaises((OSError, ssl.SSLError)):
            await self.connect()
        self.assertTrue(self.seen.empty())

    async def test_settings_are_reread_when_the_file_changes(self):
        path = self.root / 'settings.json'
        path.write_text(settings.render(doc()))
        self.server.certificates.source = settings.Source(path=path)
        await self.exchange(VIEWER_HOST)
        path.write_text(settings.render(doc(names=[])))
        with self.assertRaises((OSError, ssl.SSLError)):
            await self.connect(VIEWER_HOST)
        path.write_text(settings.render(doc()))
        await self.exchange()
        path.write_text('invalid settings')
        with self.assertRaises((OSError, ssl.SSLError)):
            await self.connect()

    async def test_ui_unavailable_closes_the_tls_connection(self):
        self.server.ui_socket = self.root / 'missing-ui'
        reader, writer = await self.connect()
        self.assertEqual(await asyncio.wait_for(reader.read(1), 2), b'')
        self.assertTrue(self.seen.empty())

    async def bio_client(self):
        """A client whose first send coalesces PROXY and ClientHello; also exposes TLS half-closes."""
        raw = socket.socket()
        raw.setblocking(False)
        self.addCleanup(raw.close)
        loop = asyncio.get_running_loop()
        await loop.sock_connect(raw, self.listener.getsockname())
        incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        client = self.client_context().wrap_bio(incoming, outgoing, server_hostname=VIEWER_HOST)
        with self.assertRaises(ssl.SSLWantReadError):
            client.do_handshake()
        await loop.sock_sendall(raw, PROXY4.header() + outgoing.read())

        async def flush():
            while outgoing.pending:
                await loop.sock_sendall(raw, outgoing.read())

        async def drive(method):
            async with asyncio.timeout(2):
                while True:
                    try:
                        value = method()
                    except ssl.SSLWantReadError:
                        await flush()
                        data = await loop.sock_recv(raw, 65536)
                        incoming.write(data) if data else incoming.write_eof()
                    except ssl.SSLZeroReturnError:
                        return b''
                    else:
                        await flush()
                        return value
        await drive(client.do_handshake)
        return raw, client, flush, drive

    async def test_proxy_and_clienthello_in_one_write_keep_tls_bytes_and_plaintext(self):
        _, client, flush, drive = await self.bio_client()
        client.write(b'coalesced hello')
        await flush()
        self.assertEqual(await drive(lambda: client.read(100)), b'COALESCED HELLO')
        _, plain = await asyncio.wait_for(self.seen.get(), 2)
        self.assertEqual(plain, b'coalesced hello')

    async def test_client_half_close_delivers_final_ui_plaintext(self):
        self.ui_mode = 'after-eof'
        raw, client, flush, drive = await self.bio_client()
        client.write(b'after client eof')
        with self.assertRaises(ssl.SSLWantReadError):
            client.unwrap()
        await flush()
        raw.shutdown(socket.SHUT_WR)
        self.assertEqual(await drive(lambda: client.read(100)), b'AFTER CLIENT EOF')
        self.assertEqual(await drive(lambda: client.read(100)), b'')
        _, plain = await asyncio.wait_for(self.seen.get(), 2)
        self.assertEqual(plain, b'after client eof')

    async def test_ui_half_close_keeps_accepting_client_plaintext(self):
        self.ui_mode = 'eof-first'
        raw, client, flush, drive = await self.bio_client()
        self.assertEqual(await drive(lambda: client.read(100)), b'UI EOF')
        self.assertEqual(await drive(lambda: client.read(100)), b'')
        client.write(b'after ui eof')
        with contextlib.suppress(ssl.SSLWantReadError):
            client.unwrap()
        await flush()
        raw.shutdown(socket.SHUT_WR)
        _, plain = await asyncio.wait_for(self.seen.get(), 2)
        self.assertEqual(plain, b'after ui eof')

    async def test_ui_eof_with_small_queued_records_sends_a_clean_close_and_delivers_every_byte(self):
        self.ui_mode = 'queued-eof'
        for record in (1024, 4096):
            with self.subTest(record=record):
                raw, client, flush, drive = await self.bio_client()
                for _ in range(1024 * 1024 // record):
                    client.write(b'x' * record)
                await flush()
                self.assertEqual(await drive(lambda: client.read(100)), b'UI REPLY')
                self.assertEqual(await drive(lambda: client.read(100)), b'', 'clean TLS close_notify, never a reset')
                with contextlib.suppress(ssl.SSLWantReadError):
                    client.unwrap()
                await flush()
                raw.shutdown(socket.SHUT_WR)
                _, plain = await asyncio.wait_for(self.seen.get(), 2)
                self.assertEqual(plain, b'x' * (1024 * 1024))

    async def test_a_peer_ignoring_close_notify_cannot_hold_a_slot_after_ui_eof(self):
        self.ui_mode = 'eof-first'
        with patch.object(T, 'TLS_CLOSE_TIMEOUT', .02):
            _, client, _, drive = await self.bio_client()
            self.assertEqual(await drive(lambda: client.read(100)), b'UI EOF')
            self.assertEqual(await drive(lambda: client.read(100)), b'')
            # Intentionally neither reply with close_notify nor close the device socket.
            async with asyncio.timeout(1):
                while self.server.sources:
                    await asyncio.sleep(.001)
            self.assertEqual(self.server.sources, {})

    async def assert_refused_peer_flood_is_bounded(self):
        reader, writer = await self.connect()
        release = threading.Event()
        started, names = [], set()

        def blocked_lookup(peer, local):
            started.append(threading.get_ident())
            names.add(threading.current_thread().name.rsplit('_', 1)[0])
            release.wait(3)
            return 1000

        self.server.lookup = blocked_lookup
        flood = []
        try:
            for _ in range(40):
                raw = socket.socket()
                flood.append(raw)
                raw.setblocking(False)
                await asyncio.get_running_loop().sock_connect(raw, self.listener.getsockname())
            async with asyncio.timeout(2):
                while len(started) < T.LOOKUP_CONCURRENCY:
                    await asyncio.sleep(.001)
            self.assertEqual(len(started), T.LOOKUP_CONCURRENCY)
            self.assertFalse(release.is_set(), 'the uid proofs are deliberately still blocked')
            for _ in range(5):
                writer.write(b'ping')
                await writer.drain()
                self.assertEqual(await asyncio.wait_for(reader.readexactly(4), .5), b'PING')
            self.assertEqual(len(started), T.LOOKUP_CONCURRENCY, 'no extra lookup worker was admitted')
            self.assertEqual(names, {'om-browser-tls-uid'}, 'the proofs run on their own pool')
        finally:
            release.set()
            for raw in flood:
                raw.close()

    async def test_refused_peer_flood_uses_bounded_threads_and_does_not_block_an_established_stream(self):
        await self.assert_refused_peer_flood_is_bounded()

    async def test_uid_proofs_keep_their_bound_when_the_default_executor_is_small(self):
        # asyncio's default executor is shared and follows the CPU count: six threads on a two-CPU CI runner, where
        # proofs run on it could never reach LOOKUP_CONCURRENCY. Starve it; the proofs' own pool must not care.
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        await self.assert_refused_peer_flood_is_bounded()

    async def test_nonowner_idle_or_refused_connections_never_hold_the_owners_slots(self):
        from om_browser_ui import server as ui
        from test_browser_ui import OWNER_NODE, read_response, request_bytes
        tagged = '100.64.0.47'
        self.app = ui.App(Mock(), doc(), transport='proxy', local_addresses=lambda: [],
                          whois=lambda client: dict(OWNER_NODE, login='tagged-devices', tags=['tag:ci'])
                          if client == tagged else dict(OWNER_NODE))
        self.ui_mode = 'identity'
        self.server.limit, self.server.source_limit = 8, 2  # deliberately scaled; production caps are tested below

        async def owner_ok():
            for host in (VIEWER_HOST,):
                reader, writer = await self.connect(host)
                writer.write(request_bytes('GET', '/', host=host, login=None, forwarded_for=None))
                await writer.drain()
                self.assertEqual((await asyncio.wait_for(read_response(reader), 2))[0], 200)
                writer.close()
                await writer.wait_closed()

        async def drained():
            async with asyncio.timeout(2):
                while self.server.sources:
                    await asyncio.sleep(.001)

        with patch.object(ui, 'PEER_UID', os.getuid()):
            for source in ('100.64.0.10', tagged):
                proxy = T.Proxy(socket.AF_INET, source, '100.64.0.10', 43210, 443)
                with self.subTest(source=source, mode='idle'):
                    # Held: a deadline that cannot run out while the refusals and the owner are checked (a 100 ms
                    # one could expire mid-probe on a loaded runner and free a slot early).
                    with patch.object(ui, 'FIRST_HEAD_TIMEOUT', 30):
                        held = [await self.connect(proxy=proxy) for _ in range(2)]
                        for _ in range(4):
                            with self.assertRaises((OSError, ssl.SSLError)):
                                await self.connect(proxy=proxy)
                        self.assertEqual(self.server.sources[source], 2)
                        await owner_ok()
                        for _, writer in held:
                            writer.close()
                        await drained()
                    # Expired: idle connections the server itself ends at the first-head deadline, freeing the slots.
                    with patch.object(ui, 'FIRST_HEAD_TIMEOUT', .1):
                        idle = [await self.connect(proxy=proxy) for _ in range(2)]
                        for reader, _ in idle:
                            self.assertEqual(await asyncio.wait_for(reader.read(1), 2), b'')
                        await drained()
                with self.subTest(source=source, mode='refused keepalive'):
                    for _ in range(10):
                        reader, writer = await self.connect(proxy=proxy)
                        writer.write(request_bytes('GET', '/', host=VIEWER_HOST, login=None, forwarded_for=None))
                        await writer.drain()
                        status, headers, _ = await asyncio.wait_for(read_response(reader), 2)
                        self.assertEqual(status, 403)
                        self.assertEqual(headers.get('connection'), ['close'])
                        self.assertEqual(await asyncio.wait_for(reader.read(1), 2), b'')
                        writer.close()
                        await writer.wait_closed()
                    await owner_ok()

    async def assert_dual_stack_kit_capacity(self, *, handshake):
        from om_browser_ui import server as ui
        from test_browser_ui import OWNER_NODE, read_response, request_bytes
        nodes = [(T.Proxy(socket.AF_INET, '100.64.0.' + str(n), PROXY4.destination, 43210, 443),
                  T.Proxy(socket.AF_INET6, 'fd7a:115c:a1e0::' + str(n), PROXY6.destination, 43211, 443))
                 for n in (1, 2, 3)]
        config = doc(self_addresses=[p.source for p in nodes[0]],
                     refused_peers={name: [p.source for p in node]
                                    for name, node in zip((GATEWAY, 'fixture-peer'), nodes[1:])})
        self.server.certificates.source = settings.Source(fixed=config)
        self.app = ui.App(Mock(), config, transport='proxy', local_addresses=lambda: [],
                          whois=lambda client: dict(OWNER_NODE))
        self.ui_mode = 'identity'
        client_context = self.client_context()
        preparing = asyncio.Semaphore(8)
        held = []

        async def hold_tls(proxy):
            async with preparing:
                _, writer = await self.connect(proxy=proxy, context=client_context)
                held.append(writer)

        connection = self.app.connection
        read_request = ui.web.read_request
        ready = asyncio.Event()
        reading = 0
        expected = {proxy.source: T.SOURCE_CONNECTION_LIMIT for node in nodes for proxy in node}

        async def staged_connection(reader, writer):
            await ready.wait()
            await connection(reader, writer)

        async def reading_head(*args, **kwargs):
            nonlocal reading
            reading += 1
            return await read_request(*args, **kwargs)

        # Gate only fixture UI dispatch during setup. Otherwise early sockets spend their HTTP-head
        # deadlines while later TLS clients are still being scheduled. Start ALL real handlers and
        # their unchanged production deadlines together, before checking that the owner has room.
        self.app.connection = staged_connection
        try:
            with patch.object(ui, 'PEER_UID', os.getuid()):
                started = asyncio.get_running_loop().time()
                if handshake:
                    async with asyncio.TaskGroup() as group:
                        for node in nodes:
                            for proxy in node:
                                for _ in range(T.SOURCE_CONNECTION_LIMIT):
                                    group.create_task(hold_tls(proxy))
                else:
                    for node in nodes:
                        for proxy in node:
                            for _ in range(T.SOURCE_CONNECTION_LIMIT):
                                raw = socket.socket()
                                held.append(raw)
                                raw.setblocking(False)
                                await asyncio.get_running_loop().sock_connect(raw, self.listener.getsockname())
                                await asyncio.get_running_loop().sock_sendall(raw, proxy.header())
                try:
                    async with asyncio.timeout(5):
                        while any(self.server.sources.get(source) != count for source, count in expected.items()):
                            await asyncio.sleep(.001)
                        if handshake:
                            while len(self.ui_tasks) < sum(expected.values()):
                                await asyncio.sleep(.001)
                except TimeoutError:
                    self.fail('capacity fixture not ready after %.3fs: expected=%r actual=%r ui=%d' %
                              (asyncio.get_running_loop().time() - started, expected,
                               self.server.sources, len(self.ui_tasks)))
                with patch.object(ui.web, 'read_request', reading_head):
                    ready.set()
                    if handshake:
                        async with asyncio.timeout(5):
                            while reading < sum(expected.values()):
                                await asyncio.sleep(.001)
                    # Keep both sets of owner probes. The two-node subset now also faces the third
                    # node's 64 occupied slots: all six addresses stay full throughout both checks.
                    for index in (2, 3):
                        for host in (VIEWER_HOST,):
                            for owner in (PROXY4, PROXY6):
                                with self.subTest(nodes=index, host=host, owner=owner.source, handshake=handshake):
                                    reader, writer = await self.connect(host, owner, context=client_context)
                                    writer.write(request_bytes('GET', '/', host=host, login=None, forwarded_for=None))
                                    await writer.drain()
                                    self.assertEqual((await asyncio.wait_for(read_response(reader), 2))[0], 200)
                                    writer.close()
                                    await writer.wait_closed()
                        self.assertTrue(all(self.server.sources.get(source) == count for source, count in expected.items()),
                                        'the non-owner slots are still held while both owner names are served')
                self.assertEqual(self.server.source_limit, 32)
                self.assertGreaterEqual(self.server.limit - sum(expected.values()), 832,
                                        'six refused addresses leave at least 832 other connection slots')
        finally:
            ready.set()
            for client in held:
                client.close()
            if handshake:
                await asyncio.gather(*(writer.wait_closed() for writer in held), return_exceptions=True)
            async with asyncio.timeout(5):
                while self.server.sources or self.ui_tasks:
                    await asyncio.sleep(.001)

    async def test_dual_stack_kit_nodes_leave_owner_room_before_tls_at_production_limits(self):
        await self.assert_dual_stack_kit_capacity(handshake=False)

    async def test_dual_stack_kit_nodes_leave_owner_room_in_the_ui_at_production_limits(self):
        await self.assert_dual_stack_kit_capacity(handshake=True)

    async def test_handshakes_have_a_deadline(self):
        with patch.object(T, 'HANDSHAKE_TIMEOUT', .02), socket.socket() as raw:
            raw.setblocking(False)
            loop = asyncio.get_running_loop()
            await loop.sock_connect(raw, self.listener.getsockname())
            await loop.sock_sendall(raw, PROXY4.header())
            self.assertEqual(await asyncio.wait_for(loop.sock_recv(raw, 1), 2), b'')
            self.assertEqual(self.server.sources, {}, 'a failed handshake releases its counted PROXY source')


class RestartMapTests(unittest.TestCase):
    """#390: every kit module the terminator can load, eagerly or through a per-connection lazy import, names
    om-browser-tls.service in the release restart map, so a release never leaves it mixing old and new code."""

    def test_every_module_the_terminator_can_load_restarts_it(self):
        import ast
        import om_release as rel
        lib = ROOT / 'kit/lib'
        kit = {p.stem for p in lib.glob('*.py')} | {p.name for p in lib.iterdir() if p.is_dir()}
        lazy = set()
        for node in ast.walk(ast.parse((lib / 'om_browser_tls.py').read_text())):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for inner in ast.walk(node):
                    if isinstance(inner, ast.Import):
                        lazy |= {a.name for a in inner.names if a.name.split('.')[0] in kit}
                    elif isinstance(inner, ast.ImportFrom) and inner.module and not inner.level \
                            and inner.module.split('.')[0] in kit:
                        lazy.add(inner.module)
        self.assertFalse({'om_browser_viewer'} & lazy, lazy)
        # A clean interpreter sees the real graph: the entry point's eager imports plus every lazy import.
        code = '''import importlib, json, pathlib, sys
sys.path.insert(0, sys.argv[1])
for name in ['om_browser_tls', *sys.argv[2:]]:
    importlib.import_module(name)
root = pathlib.Path(sys.argv[1]).resolve()
print(json.dumps(sorted(str(pathlib.Path(m.__file__).resolve().relative_to(root)) for m in list(sys.modules.values())
                        if getattr(m, '__file__', None) and pathlib.Path(m.__file__).resolve().is_relative_to(root))))
'''
        result = subprocess.run([sys.executable, '-I', '-c', code, str(lib), *sorted(lazy)],
                                check=True, capture_output=True, text=True, env={})
        loaded = ['lib/' + path for path in json.loads(result.stdout)]
        self.assertIn('lib/om_browser_certs.py', loaded)
        for path in ['bin/om-browser-tls', 'templates/om-browser-tls.service', *loaded]:
            with self.subTest(path=path):
                self.assertIn('om-browser-tls.service', rel.browser_loaded([path]).get(path, ()))


if __name__ == '__main__':
    unittest.main()
