"""The private UI's PROXY v2 transport, mocked: no tailscale, systemd or machine settings are read."""
import asyncio
from dataclasses import replace
import json
import ipaddress
import os
import re
import socket
import struct
import unittest
from unittest.mock import patch

import support  # noqa: F401
import om_ws
import om_browser_instances as instances
from om_browser_ui import server, settings as ui_settings, web
from test_browser_ui import (GATEWAY, Harness, HOST, ORIGIN, OWNER_NODE, PEER, SETTINGS,
                             read_response, request_bytes, setUpModule)

NAME = ui_settings.PRIVATE_NAMES[0]
PRIVATE_ORIGIN = 'https://' + NAME
SIGNATURE = b'\r\n\r\n\0\r\nQUIT\n'


def tlv(kind, value):
    return struct.pack('>BH', kind, len(value)) + value


def preface(payload, *, version_command=0x21, family=0x11, length=None, signature=SIGNATURE):
    return signature + bytes([version_command, family]) + struct.pack('>H', len(payload) if length is None else length) + payload


def proxy_frame(source=PEER, authority=NAME, *, tlvs=None):
    ip = ipaddress.ip_address(source)
    destination = ipaddress.ip_address('100.64.0.10' if ip.version == 4 else 'fd7a:115c:a1e0::1')
    payload = ip.packed + destination.packed + struct.pack('>HH', 53210, 443)
    payload += tlv(0x02, authority.encode('ascii')) if tlvs is None else tlvs
    return preface(payload, family=0x11 if ip.version == 4 else 0x21)


def reader_for(data, *, eof=True):
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    if eof:
        reader.feed_eof()
    return reader


class ProxyParserTests(unittest.IsolatedAsyncioTestCase):
    async def test_tcp4_tcp6_and_mapped_ipv6_sources_are_normalised(self):
        for source, expected in ((PEER, PEER), ('fd7a:115c:a1e0::abcd', 'fd7a:115c:a1e0::abcd'),
                                 ('::ffff:' + PEER, PEER)):
            with self.subTest(source=source):
                client, authority = await server.read_proxy(reader_for(proxy_frame(source)))
                self.assertEqual(str(client), expected)
                self.assertEqual(authority, NAME)

    async def test_the_longest_authority_is_accepted(self):
        host = ('a' * 63 + '.') * 3 + 'b' * 61
        self.assertEqual(len(host), 253)
        self.assertEqual((await server.read_proxy(reader_for(proxy_frame(authority=host))))[1], host)

    async def test_every_unsupported_or_incomplete_preface_is_refused(self):
        valid = proxy_frame()
        addresses = valid[16:28]
        cases = [
            ('bad signature', preface(valid[16:], signature=b'x' * 12)),
            ('bad version', preface(valid[16:], version_command=0x11)),
            ('bad command', preface(valid[16:], version_command=0x20)),  # LOCAL
            ('bad command', preface(valid[16:], version_command=0x22)),
            ('oversize', preface(b'', length=497)),
            ('truncated', valid[:15]),
            ('truncated', valid[:-1]),
            ('truncated', preface(addresses[:-1])),
            ('truncated', preface(addresses + b'\x02\x00')),
            ('truncated', preface(addresses + b'\x02\x00\x05xx')),
            ('missing authority', proxy_frame(tlvs=b'')),
            ('duplicate authority', proxy_frame(tlvs=tlv(2, NAME.encode()) * 2)),
            ('unexpected TLV', proxy_frame(tlvs=tlv(1, b'http/1.1'))),
            ('unexpected TLV', proxy_frame(tlvs=tlv(2, NAME.encode()) + tlv(4, b''))),
        ]
        cases += [('bad family', preface(valid[16:], family=f)) for f in (0, 0x01, 0x10, 0x12, 0x20, 0x22, 0x31, 0xff)]
        cases += [('invalid authority', proxy_frame(tlvs=tlv(2, host))) for host in
                  (b'', b'LOCALHOST', f'Browser.{NAME}'.encode('ascii'), b'localhost', b'a..b', b'-a.b', b'a-.b',
                   b'a.b.', b'a.b:443', b'a.b/x', b'a.b\0', b'a.\xff', b'a.b\r\n', b'a' * 64 + b'.b',
                   (b'a' * 63 + b'.') * 3 + b'b' * 62)]
        for cause, data in cases:
            with self.subTest(cause=cause, data=data[:16]):
                with self.assertRaises(server.ProxyError) as caught:
                    await server.read_proxy(reader_for(data))
                self.assertEqual(caught.exception.cause, cause)

    async def test_an_unfinished_header_has_one_deadline(self):
        self.assertEqual(server.PROXY_TIMEOUT, 5)
        for data in (b'', SIGNATURE, proxy_frame()[:-1]):
            with self.subTest(partial=len(data)), patch.object(server, 'PROXY_TIMEOUT', 0.02):
                with self.assertRaises(server.ProxyError) as caught:
                    await server.read_proxy(reader_for(data, eof=False))
                self.assertEqual(caught.exception.cause, 'timeout')

    async def test_no_http_byte_after_the_preface_is_consumed(self):
        http = request_bytes('POST', '/api/control/takeover', login=None, forwarded_for=None, host=NAME, body=b'hello')
        reader = reader_for(proxy_frame() + http)
        await server.read_proxy(reader)
        request = await web.read_request(reader)
        self.assertEqual(request.raw_head, http[:-5])
        self.assertEqual(request.path, '/api/control/takeover')
        self.assertEqual(b''.join([chunk async for chunk in request.chunks()]), b'hello')

    async def test_a_fragmented_preface_is_read_exactly(self):
        reader = reader_for(b'', eof=False)
        pending = asyncio.create_task(server.read_proxy(reader))
        frame = proxy_frame()
        for part in (frame[:7], frame[7:16], frame[16:29], frame[29:] + b'GET / HTTP/1.1\r\n'):
            reader.feed_data(part)
            await asyncio.sleep(0)
        self.assertEqual(str((await pending)[0]), PEER)
        self.assertEqual(await reader.readline(), b'GET / HTTP/1.1\r\n')


class ProxyHarness(Harness):
    settings = dict(SETTINGS, names=[NAME])
    transport = 'proxy'

    async def asyncSetUp(self):
        self.node = dict(OWNER_NODE)
        self.whois_clients = []
        await super().asyncSetUp()

    def fake_whois(self, client):
        self.whois_clients.append(client)
        return self.node

    async def raw(self, data, *, source=PEER, authority=NAME):
        return await super().raw(proxy_frame(source, authority) + data)

    async def call(self, method, path, *, host=NAME, source=PEER, authority=NAME, **options):
        return await self.raw(request_bytes(method, path, host=host, login=None, forwarded_for=None, **options),
                              source=source, authority=authority)

    async def session(self, *, host=NAME, authority=NAME):
        status, headers, body = await self.call('GET', '/', host=host, authority=authority)
        self.assertEqual(status, 200)
        return headers['set-cookie'][0].split(';')[0], re.search(rb'name="om-csrf" content="([^"]+)"', body).group(1).decode()

    async def websocket(self, path, *, cookie, origin=PRIVATE_ORIGIN, host=NAME, authority=NAME):
        reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
        request, key = om_ws.client_request(path, host)
        extra = ('Origin: ' + origin + '\r\nCookie: ' + cookie + '\r\n').encode()
        writer.write(proxy_frame(authority=authority) + request[:-2] + extra + b'\r\n')
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 5)
        status = int(head.split(b' ')[1])
        if status != 101:
            writer.close()
            await writer.wait_closed()
            return status, None, head
        om_ws.check_response(head, key)
        ws = om_ws.AsyncConnection(reader, writer, client=True)
        self.sockets.append(ws)
        return 101, ws, head


class ProxyConnectionTests(ProxyHarness):
    async def test_ui_queues_the_dual_stack_kits_connection_burst(self):
        async with asyncio.timeout(2):
            while not any('ui: serving' in line for line in self.log.lines):
                await asyncio.sleep(.001)
        pending = []
        try:
            # Do not yield: the UI cannot accept until the entire burst is queued. asyncio's
            # default backlog of 100 would refuse part of these six addresses x 32 arrivals.
            for _ in range(6 * 32):
                raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                pending.append(raw)
                raw.setblocking(False)
                raw.connect(str(self.sock_path))
        finally:
            for raw in pending:
                raw.close()

    async def test_first_head_expiry_still_logs_a_refusal_at_warning_level(self):
        with patch.object(server, 'FIRST_HEAD_TIMEOUT', .02), self.assertLogs('om_browser_ui', level='WARNING') as logged:
            reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
            try:
                writer.write(proxy_frame())
                await writer.drain()
                self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'')
            finally:
                writer.close()
                await writer.wait_closed()
        self.assertEqual(len(logged.records), 1)
        self.assertEqual(logged.records[0].levelname, 'WARNING')
        self.assertIn('refused a proxy connection from ' + PEER + ' (request head timeout)', logged.output[0])

    async def test_owner_keepalive_expiries_leave_the_kits_refusal_logs_available(self):
        async def expire(source):
            reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
            try:
                writer.write(proxy_frame(source) + request_bytes('GET', '/', host=NAME, login=None, forwarded_for=None))
                await writer.drain()
                self.assertEqual((await asyncio.wait_for(read_response(reader), 2))[0], 200)
                self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
            finally:
                writer.close()
                await writer.wait_closed()

        with patch.object(server, 'KEEPALIVE_HEAD_TIMEOUT', .02), self.assertLogs('om_browser_ui', level='WARNING') as logged:
            # More distinct owner addresses than the lifetime refusal-log budget. None of these
            # normal keep-alive closes may consume the slots PoD#2's self/gateway warnings need.
            await asyncio.gather(*(expire('100.101.102.' + str(n)) for n in range(10, 80)))
            for source in (SETTINGS['self_addresses'][0], SETTINGS['refused_peers'][GATEWAY][0]):
                self.assertEqual((await self.call('GET', '/', source=source))[0], 403)
        self.assertEqual(len(logged.records), 2)
        self.assertTrue(all(record.levelname == 'WARNING' for record in logged.records))
        self.assertIn('refused a request that came from this machine', logged.output[0])
        self.assertIn(f'refused a request that came from {GATEWAY}', logged.output[1])

    async def test_first_request_heads_have_a_deadline_even_when_partly_sent(self):
        self.assertEqual(server.FIRST_HEAD_TIMEOUT, 10)
        for partial in (b'', b'GET / HTTP/1.1\r\nHost: '):
            with self.subTest(partial=partial), patch.object(server, 'FIRST_HEAD_TIMEOUT', .02):
                reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
                try:
                    writer.write(proxy_frame() + partial)
                    await writer.drain()
                    self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'')
                finally:
                    writer.close()
                    await writer.wait_closed()
        self.assertEqual(self.whois_clients, [])

    async def test_each_keepalive_head_has_a_deadline(self):
        self.assertEqual(server.KEEPALIVE_HEAD_TIMEOUT, 60)
        for partial in (b'', b'GET /files HTTP/1.1\r\n'):
            with self.subTest(partial=partial), patch.object(server, 'KEEPALIVE_HEAD_TIMEOUT', .02):
                reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
                try:
                    writer.write(proxy_frame() + request_bytes('GET', '/', host=NAME, login=None, forwarded_for=None))
                    await writer.drain()
                    self.assertEqual((await asyncio.wait_for(read_response(reader), 1))[0], 200)
                    writer.write(partial)
                    await writer.drain()
                    self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'')
                finally:
                    writer.close()
                    await writer.wait_closed()

    async def test_a_body_being_read_is_exempt_from_head_deadlines(self):
        cookie, csrf = await self.session()
        reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
        body = b'{"confirm":false}'
        request = request_bytes('POST', '/api/control/takeover', host=NAME, login=None, forwarded_for=None,
                                cookie=cookie, csrf=csrf, origin=PRIVATE_ORIGIN, body=body, content_type='application/json')
        with patch.object(server, 'FIRST_HEAD_TIMEOUT', .01), patch.object(server, 'KEEPALIVE_HEAD_TIMEOUT', .01):
            try:
                writer.write(proxy_frame() + request[:-1])
                await writer.drain()
                reply = asyncio.create_task(read_response(reader))
                await asyncio.sleep(.04)
                self.assertFalse(reply.done(), 'reading the body has no request-head timer')
                writer.write(request[-1:])
                await writer.drain()
                self.assertEqual((await asyncio.wait_for(reply, 1))[0], 200)
            finally:
                writer.close()
                await writer.wait_closed()

    async def test_upgraded_websockets_are_exempt_from_head_deadlines(self):
        cookie, _ = await self.session()
        with patch.object(server, 'FIRST_HEAD_TIMEOUT', .01), patch.object(server, 'KEEPALIVE_HEAD_TIMEOUT', .01):
            for path in ('/ws/vnc', '/ws/events', '/ws/presence'):
                status, ws, _ = await self.websocket(path, cookie=cookie)
                self.assertEqual(status, 101)
                if path == '/ws/presence':
                    await ws.send(json.dumps({'seq': 1, 'event': 'hello', 'visible': True, 'focused': True}))
                first = await asyncio.wait_for(ws.recv(), 1)
                await asyncio.sleep(.04)
                if path == '/ws/vnc':
                    self.assertEqual(first, b'RFB 003.008\n')
                    await ws.send(first)
                    self.assertEqual(await asyncio.wait_for(ws.recv(), 1), b'\x01\x01')
                elif path == '/ws/events':
                    await self.facade.queue.put({'type': 'changed'})
                    self.assertIn('"type":"changed"', await asyncio.wait_for(ws.recv(), 1))
                else:
                    self.assertTrue(json.loads(first)['ok'])
                    await ws.send(json.dumps({'seq': 2, 'event': 'heartbeat', 'visible': True, 'focused': True}))
                    self.assertTrue(json.loads(await asyncio.wait_for(ws.recv(), 1))['ok'])
                await ws.close(timeout=1)

    async def test_the_first_http_request_is_served_intact_and_keep_alive_keeps_the_preface(self):
        reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
        try:
            request = request_bytes('GET', '/files', host=NAME, login=None, forwarded_for=None)
            writer.write(proxy_frame() + request + request)
            await writer.drain()
            first, second = [await asyncio.wait_for(read_response(reader), 5) for _ in range(2)]
            self.assertEqual([first[0], second[0]], [200, 200])
            self.assertIn(b'om-csrf', first[2])
            self.assertEqual(self.whois_clients, [PEER], 'whois is reused on the next HTTP request')
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_interleaved_connections_keep_their_own_authority(self):
        connections = [await asyncio.open_unix_connection(str(self.sock_path)) for _ in range(2)]
        try:
            requests = [request_bytes('GET', '/', host=host, login=None, forwarded_for=None) for host in (NAME, HOST)]
            for (_, writer), host, request in zip(connections, (NAME, HOST), requests):
                writer.write(proxy_frame(authority=host) + request[:10])
                await writer.drain()
            for (_, writer), request in zip(connections, requests):
                writer.write(request[10:])
                await writer.drain()
            replies = await asyncio.gather(*(asyncio.wait_for(read_response(reader), 5) for reader, _ in connections))
            for host, (status, headers, _) in zip((NAME, HOST), replies):
                self.assertEqual(status, 200 if host == NAME else 403)
                if host == NAME:
                    self.assertIn('wss://' + host + ';', headers['content-security-policy'][0])
        finally:
            for _, writer in connections:
                writer.close()
                await writer.wait_closed()

    async def test_a_non_root_peer_is_closed_before_its_preface_is_read(self):
        with patch.object(server, 'PEER_UID', os.getuid() + 1):
            reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
            try:
                answer = await asyncio.wait_for(reader.read(), 5)
            except ConnectionResetError:
                answer = b''
            finally:
                writer.close()
                await writer.wait_closed()
        self.assertEqual(answer, b'')
        self.assertEqual(self.whois_clients, [])
        self.assertTrue(any('refused a connection from uid' in line for line in self.log.lines))

    async def test_bad_prefaces_close_unanswered_and_log_once_per_cause(self):
        for _ in range(2):
            reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
            writer.write(b'x' * 16)
            await writer.drain()
            self.assertEqual(await asyncio.wait_for(reader.read(), 5), b'')
            writer.close()
            await writer.wait_closed()
        self.assertEqual(sum('bad signature' in line for line in self.log.lines), 1)
        self.assertEqual(self.whois_clients, [])

    async def test_the_slow_preface_closes_unanswered(self):
        with patch.object(server, 'PROXY_TIMEOUT', 0.02):
            reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
            writer.write(SIGNATURE)
            await writer.drain()
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
            writer.close()
            await writer.wait_closed()
        self.assertEqual(sum('(timeout)' in line for line in self.log.lines), 1)
        self.assertEqual(self.whois_clients, [])

    async def test_a_truncated_preface_closes_unanswered(self):
        reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
        writer.write(proxy_frame()[:-1])
        await writer.drain()
        writer.write_eof()
        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
        writer.close()
        await writer.wait_closed()
        self.assertEqual(sum('(truncated)' in line for line in self.log.lines), 1)


class ProxyIdentityTests(ProxyHarness):
    async def test_every_identity_refusal_closes_without_waiting_for_a_body_or_another_request(self):
        cases = [
            ('self', '100.64.0.10', NAME, NAME, OWNER_NODE),
            ('login', PEER, NAME, NAME, dict(OWNER_NODE, login='another@example.com')),
            ('host', PEER, HOST, NAME, OWNER_NODE),
            ('authority', PEER, 'unknown.example', 'unknown.example', OWNER_NODE),
            ('tagged', PEER, NAME, NAME, dict(OWNER_NODE, tags=['tag:ci'])),
            ('kit', PEER, NAME, NAME, dict(OWNER_NODE, hostname=GATEWAY)),
            ('failed whois', PEER, NAME, NAME, None),
        ]
        for index, (cause, source, host, authority, node) in enumerate(cases):
            with self.subTest(cause=cause):
                self.node = node
                # Each connection has a fresh address so the whois cache cannot mask a change.
                source = source if cause == 'self' else '100.64.10.' + str(10 + index)
                reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
                try:
                    request = request_bytes('GET', '/', host=host, login=None, forwarded_for=None,
                                            headers=[('Content-Length', '1024')])
                    writer.write(proxy_frame(source, authority) + request)  # no body will ever arrive
                    await writer.drain()
                    status, headers, body = await asyncio.wait_for(read_response(reader), 1)
                    self.assertEqual((status, body), (403, b'Forbidden\n'))
                    self.assertEqual(headers.get('connection'), ['close'])
                    self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'')
                finally:
                    writer.close()
                    await writer.wait_closed()
        self.assertTrue(any('from this machine' in line for line in self.log.lines), 'PoD#2 journal refusal remains')

    async def test_forwarded_headers_from_the_device_are_forbidden(self):
        for name in ('Tailscale-User-Login', 'X-Forwarded-For', 'x-forwarded-host', 'X-Forwarded-Proto', 'Tailscale-Anything'):
            for repeated in (False, True):
                with self.subTest(name=name, repeated=repeated):
                    headers = [(name, 'device-supplied-identity')] * (2 if repeated else 1)
                    status, reply, body = await self.call('GET', '/', headers=headers)
                    self.assertEqual(status, 403)
                    self.assertEqual(body, b'Forbidden\n')
                    self.assertNotIn('set-cookie', reply)
                    self.assertEqual(reply['strict-transport-security'], ['max-age=31536000'])
        self.assertEqual(self.whois_clients, [])
        self.assertEqual(sum('(forwarded header)' in line for line in self.log.lines), 1)
        self.assertNotIn('device-supplied-identity', '\n'.join(self.log.lines))

    async def test_host_and_authority_must_match_a_configured_origin(self):
        cases = [(HOST, NAME), (NAME, HOST), (NAME + ':443', NAME), ('unknown.example', 'unknown.example')]
        for host, authority in cases:
            with self.subTest(host=host, authority=authority):
                status, headers, _ = await self.call('GET', '/', host=host, authority=authority)
                self.assertEqual(status, 403)
                self.assertNotIn('set-cookie', headers)
        self.assertEqual((await self.call('GET', '/', host=NAME.upper()))[0], 200)
        self.assertEqual((await self.call('GET', '/', host=HOST, authority=HOST))[0], 403)
        self.assertEqual(sum('(host differs from authority)' in line for line in self.log.lines), 1)
        self.assertEqual(sum('(unknown authority)' in line for line in self.log.lines), 1)

    async def test_the_configured_addresses_and_loopback_are_refused_before_whois(self):
        for source in ('100.64.0.10', '100.64.0.16', 'fd7a:115c:a1e0::1', '127.2.3.4', '::1', '::ffff:100.64.0.10'):
            with self.subTest(source=source):
                status, headers, _ = await self.call('GET', '/', source=source)
                self.assertEqual(status, 403)
                self.assertNotIn('set-cookie', headers)
        self.assertEqual(self.whois_clients, [])
        logs = '\n'.join(self.log.lines)
        self.assertIn('from this machine', logs)
        self.assertIn(f'from {GATEWAY}', logs)

    async def test_another_login_is_refused_before_host_check(self):
        self.node = dict(OWNER_NODE, login='another@example.com')
        status, _, _ = await self.call('GET', '/', host='different.example')
        self.assertEqual(status, 403)
        logs = '\n'.join(self.log.lines)
        self.assertIn('(not the owner)', logs)
        self.assertNotIn('(host differs from authority)', logs)

    async def test_a_tagged_owner_node_is_refused_after_host_check(self):
        self.node = dict(OWNER_NODE, tags=['tag:server'])
        self.assertEqual((await self.call('GET', '/'))[0], 403)
        self.assertTrue(any('a tagged node or not the owner' in line for line in self.log.lines))

    async def test_whois_refuses_each_kit_machine_even_with_a_new_address(self):
        for index, machine in enumerate(ui_settings.KIT_MACHINES):
            for suffix in ('', '-1'):
                self.node = dict(OWNER_NODE, name=machine + suffix + '.tail0000.ts.net.', hostname=machine)
                source = '100.64.10.' + str(index * 2 + 10 + bool(suffix))
                with self.subTest(machine=machine, suffix=suffix):
                    status, headers, _ = await self.call('GET', '/', source=source)
                    self.assertEqual(status, 403)
                    self.assertNotIn('set-cookie', headers)
        self.assertEqual(len(self.whois_clients), 4)

    async def test_a_missing_login_or_failed_whois_fails_closed(self):
        self.node = None
        self.assertEqual((await self.call('GET', '/'))[0], 403)
        self.node = dict(OWNER_NODE, login='')
        self.assertEqual((await self.call('GET', '/', source='100.64.0.42'))[0], 403)

    async def test_whois_identity_is_required_even_for_an_existing_session(self):
        cookie, csrf = await self.session()
        self.node = dict(OWNER_NODE, login='another@example.com')
        status, _, _ = await self.call('GET', '/api/status', cookie=cookie, csrf=csrf, source='100.64.0.43')
        self.assertEqual(status, 403)
        self.assertEqual(self.facade.calls, [])


class ProxyIframeTests(ProxyHarness):
    settings = dict(ProxyHarness.settings, frame_ancestors=[ORIGIN])

    async def test_an_allowed_same_site_frame_reuses_the_named_origins_session(self):
        ancestor = f'https://fixture.{NAME}'
        settings = dict(self.settings, frame_ancestors=[ancestor])
        with patch.object(ui_settings.Source, 'current', return_value=settings):
            cookie, csrf = await self.session()
            status, headers, body = await self.call('GET', '/', cookie=cookie, headers=[
                ('Sec-Fetch-Site', 'same-site'), ('Sec-Fetch-Mode', 'navigate'),
                ('Sec-Fetch-Dest', 'iframe'), ('Referer', ancestor + '/')])
        self.assertEqual(status, 200)
        self.assertIn(csrf.encode(), body)
        self.assertIn('frame-ancestors ' + ancestor, headers['content-security-policy'][0])
        self.assertNotIn('set-cookie', headers)

    async def test_same_site_iframe_can_start_a_session_only_on_the_tsnet_origin(self):
        for host, expected in ((HOST, 200), (NAME, 403)):
            doc = dict(self.settings, names=[] if host == HOST else [NAME])
            with patch.object(ui_settings.Source, 'current', return_value=doc):
                status, headers, _ = await self.call('GET', '/', host=host, authority=host,
                    headers=[('Sec-Fetch-Site', 'same-site'), ('Sec-Fetch-Dest', 'iframe')])
            self.assertEqual(status, expected)
            self.assertEqual('set-cookie' in headers, expected == 200)


class ProxyOriginTests(ProxyHarness):
    """Exercise session and origin checks across a switch between the two settings modes."""

    def settings_for_authority(self, authority):
        doc = dict(self.settings, names=[] if authority == HOST else [NAME])
        return patch.object(ui_settings.Source, 'current', return_value=doc)

    async def call(self, method, path, *, authority=NAME, **options):
        with self.settings_for_authority(authority):
            return await super().call(method, path, authority=authority, **options)

    async def websocket(self, path, *, authority=NAME, **options):
        with self.settings_for_authority(authority):
            return await super().websocket(path, authority=authority, **options)

    async def test_cookies_and_csrf_tokens_never_cross_origins_in_either_direction(self):
        sessions = {host: await self.session(host=host, authority=host) for host in (NAME, HOST)}
        for host, other in ((NAME, HOST), (HOST, NAME)):
            cookie, csrf = sessions[host]
            other_cookie, other_csrf = sessions[other]
            for attempted_cookie, attempted_csrf, expected in ((cookie, csrf, 200), (other_cookie, other_csrf, 403),
                                                               (cookie, other_csrf, 403), (other_cookie, csrf, 403)):
                with self.subTest(host=host, expected=expected):
                    status, _, _ = await self.call('GET', '/api/status', host=host, authority=host,
                                                  cookie=attempted_cookie, csrf=attempted_csrf)
                    self.assertEqual(status, expected)

    async def test_a_page_does_not_reuse_the_other_origins_session(self):
        for host, other in ((NAME, HOST), (HOST, NAME)):
            cookie, csrf = await self.session(host=host, authority=host)
            status, headers, body = await self.call('GET', '/', host=other, authority=other, cookie=cookie)
            self.assertEqual(status, 200)
            self.assertNotEqual(headers['set-cookie'][0].split(';')[0], cookie)
            self.assertNotIn(csrf.encode(), body)

    async def test_post_origin_is_checked_against_each_requests_origin(self):
        for host, origin, other in ((NAME, PRIVATE_ORIGIN, ORIGIN), (HOST, ORIGIN, PRIVATE_ORIGIN)):
            cookie, csrf = await self.session(host=host, authority=host)
            for sent, expected in ((None, 403), (other, 403), (origin, 200)):
                with self.subTest(host=host, origin=sent):
                    status, _, _ = await self.call('POST', '/api/control/takeover', host=host, authority=host,
                                                  cookie=cookie, csrf=csrf, origin=sent)
                    self.assertEqual(status, expected)
        self.assertEqual(self.facade.calls.count('takeover'), 2)

    async def test_websocket_origin_and_session_are_checked_for_both_origins(self):
        sessions = {host: await self.session(host=host, authority=host) for host in (NAME, HOST)}
        for host, origin, other in ((NAME, PRIVATE_ORIGIN, HOST), (HOST, ORIGIN, NAME)):
            for path in ('/ws/events', '/ws/vnc', '/ws/presence'):
                with self.subTest(host=host, path=path):
                    cookie, _ = sessions[host]
                    self.assertEqual((await self.websocket(path, cookie=cookie, host=host, authority=host,
                                                           origin='https://' + other))[0], 403)
                    self.assertEqual((await self.websocket(path, cookie=sessions[other][0], host=host, authority=host,
                                                           origin=origin))[0], 403)
                    status, ws, head = await self.websocket(path, cookie=cookie, host=host, authority=host, origin=origin)
                    self.assertEqual(status, 101)
                    self.assertEqual(b'Strict-Transport-Security: max-age=31536000\r\n' in head, host == NAME)
                    await ws.close(timeout=1)

    async def test_the_private_origin_has_hsts_and_its_own_csp_and_cookie(self):
        for host in (NAME, HOST):
            status, headers, _ = await self.call('GET', '/', host=host, authority=host)
            self.assertEqual(status, 200)
            self.assertEqual(headers.get('strict-transport-security'), ['max-age=31536000'] if host == NAME else None)
            csp = headers['content-security-policy'][0]
            self.assertIn('connect-src \'self\' wss://' + host, csp)
            self.assertIn("frame-ancestors 'none'", csp)
            cookie = headers['set-cookie'][0]
            for part in ('__Host-om-browser=', '; Secure', '; HttpOnly', '; SameSite=Lax', '; Path=/'):
                self.assertIn(part, cookie)
            self.assertNotIn('Domain=', cookie)

    async def test_hsts_is_also_present_on_refusals_and_static_files(self):
        paths = ('/api/status', server.Assets().prefix + 'app/ui.css', '/missing')
        for path in paths:
            with self.subTest(path=path):
                _, headers, _ = await self.call('GET', path)
                self.assertEqual(headers['strict-transport-security'], ['max-age=31536000'])
        status, headers, _ = await self.call('GET', '/', source='127.1.2.3')
        self.assertEqual(status, 403)
        self.assertEqual(headers['strict-transport-security'], ['max-age=31536000'])


class ServeOriginTests(Harness):
    settings = dict(SETTINGS, names=[NAME])

    async def test_named_settings_disable_the_serve_transport(self):
        self.assertEqual((await self.call('GET', '/', host=NAME))[0], 403)
        self.assertEqual((await self.call('GET', '/'))[0], 403)
        status, headers, _ = await self.call('GET', '/', host=NAME, headers=[('X-Forwarded-Host', HOST)])
        self.assertEqual(status, 403)
        self.assertNotIn('set-cookie', headers)

    async def test_unnamed_serve_keeps_its_single_origin_and_trusted_forwarded_host(self):
        with patch.object(ui_settings.Source, 'current', return_value=dict(SETTINGS)):
            self.assertEqual((await self.call('GET', '/', host=NAME))[0], 403)
            status, headers, _ = await self.call('GET', '/')
            self.assertEqual(status, 200)
            self.assertNotIn('strict-transport-security', headers)
            status, _, _ = await self.call('GET', '/', host=NAME, headers=[('X-Forwarded-Host', HOST)])
            self.assertEqual(status, 200)


class ProxyPortTests(ProxyHarness):
    instance = replace(instances.MAIN, viewer_port=8443)
    settings = dict(SETTINGS, names=[NAME], origin=ORIGIN + ':8443', port=8443)

    async def asyncSetUp(self):
        self.enterContext(patch.object(instances, 'MAIN', self.instance))
        await super().asyncSetUp()

    async def test_host_matches_the_configured_port_and_the_authority_hostname(self):
        for authority in (NAME, HOST):
            for host, expected in ((authority + ':8443', 200 if authority == NAME else 403),
                                   (authority, 403), (authority + ':443', 403),
                                   (authority + ':9443', 403)):
                with self.subTest(host=host, authority=authority):
                    self.assertEqual((await self.call('GET', '/', host=host, authority=authority))[0], expected)

    async def test_the_port_is_part_of_the_origin_for_posts_and_websockets(self):
        for authority in (NAME, HOST):
            host = authority + ':8443'
            origin = 'https://' + host
            settings = dict(self.settings, names=[NAME] if authority == NAME else [])
            with patch.object(ui_settings.Source, 'current', return_value=settings):
                cookie, csrf = await self.session(host=host, authority=authority)
                for sent, expected in (('https://' + authority, 403), (origin, 200)):
                    with self.subTest(authority=authority, origin=sent):
                        status, _, _ = await self.call('POST', '/api/control/takeover', host=host, authority=authority,
                                                      cookie=cookie, csrf=csrf, origin=sent)
                        self.assertEqual(status, expected)
                        status, ws, _ = await self.websocket('/ws/events', cookie=cookie, host=host, authority=authority,
                                                              origin=sent)
                        self.assertEqual(status, 101 if expected == 200 else 403)
                        if ws is not None:
                            await ws.close(timeout=1)


class SourceServeOriginTests(Harness):
    instance = replace(instances.MAIN, viewer_port=8443)
    settings = dict(SETTINGS, names=[NAME], origin=ORIGIN + ':8443', port=8443)

    async def asyncSetUp(self):
        self.enterContext(patch.object(instances, 'MAIN', self.instance))
        await super().asyncSetUp()

    async def test_devices_are_refused_before_the_named_forward_is_published(self):
        for authority in (NAME, HOST):
            with self.subTest(authority=authority):
                status, headers, _ = await self.call('GET', '/', host=authority + ':8443')
                self.assertEqual(status, 403)
                self.assertNotIn('set-cookie', headers)

if __name__ == '__main__':
    unittest.main()
