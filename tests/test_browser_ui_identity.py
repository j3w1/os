"""Who the private UI serves (FINALB-4), mocked: the real server on a Unix socket, requests shaped as Tailscale Serve
forwards them, and a stand-in for `tailscale status --json`. Nothing of this machine is read.

Tailscale Serve names the owner (Tailscale-User-Login) for a connection that comes from dev itself, because dev's
node is the owner's. So the UI also needs the connection's client address, which Serve writes as the one value of
X-Forwarded-For (tailscale v1.104.1, ipn/ipnlocal/serve.go addProxyForwardedHeaders, after Go's ReverseProxy with
Rewrite deleted any X-Forwarded-For the client sent). What must hold:
- a request without exactly one plain client address is refused (fail closed);
- a request from one of this machine's own addresses (the settings' self_addresses, the ones read when the UI
  starts, loopback) is refused, pages, API and WebSockets alike, and logged once per address;
- so is one from ce-edge, the owner's untagged node dev can reach:
  their recorded addresses and those their names have when the UI starts; never the owner's other devices;
- a tailnet peer, the owner's phone, is served;
- settings without self_addresses or refused_peers serve nothing;
- an address none of those name is not the owner's for that alone (VIEWER2-2): a current `tailscale whois` names the
  node for every request, existing sessions and WebSockets included, and a kit machine (found by name, this one too), a
  tagged node or another user's is refused, as is every request when whois fails or is slow.
"""
import asyncio
import json
import subprocess
import time
import unittest
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path)
from ce_browser_ui import server, settings as ui_settings, web
from test_browser_ui import (ACCOUNT, HOST, LOGIN, ORIGIN, OWNER_NODE, PEER, SENTINEL, SETTINGS, FakeFacade, Harness,
                             request_bytes)

OWN = SETTINGS['self_addresses']
EDGE = SETTINGS['refused_peers']['ce-edge'][0]
PHONE = '198.51.100.52'


def status_with_peers(edge_addresses=('198.51.100.50', '2001:db8::50')):
    """tailscale status --json as dev sees it: itself, ce-edge (when given), and the owner's phone and laptop."""
    peers = {'nodekey:phone': {'HostName': "Owner's phone", 'DNSName': 'owners-phone.tail0000.ts.net.',
                               'TailscaleIPs': [PHONE, '2001:db8::51']},
             'nodekey:laptop': {'HostName': 'laptop-1', 'DNSName': 'laptop-1.tail0000.ts.net.',
                                'TailscaleIPs': ['198.51.100.5']},
             'nodekey:edge-2': {'HostName': 'ce-edge-old', 'DNSName': 'ce-edge-1.tail0000.ts.net.',
                                'TailscaleIPs': ['198.51.100.47']}}
    if edge_addresses:
        peers['nodekey:edge'] = {'HostName': 'ce-edge', 'DNSName': 'ce-edge.tail0000.ts.net.',
                                 'TailscaleIPs': list(edge_addresses)}
    return {'Self': {'HostName': 'forge', 'TailscaleIPs': ['198.51.100.33']}, 'Peer': peers}


class ClientAddressTests(Harness):
    async def test_a_tailnet_peer_is_served(self):
        status, headers, _ = await self.call('GET', '/')
        self.assertEqual(status, 200)
        self.assertIn('set-cookie', headers)

    async def test_a_request_from_this_machine_itself_is_refused(self):
        for client in OWN + ['127.0.0.2', '::ffff:198.51.100.10', '::ffff:127.0.0.1', 'FD7A:115C:A1E0::1']:
            with self.subTest(client=client):
                status, headers, _ = await self.call('GET', '/', forwarded_for=client)
                self.assertEqual(status, 403)
                self.assertNotIn('set-cookie', headers)
        refused = [line for line in self.log.lines if 'came from this machine (' in line]
        self.assertEqual(sorted(line.split('(')[1].split(')')[0] for line in refused),
                         ['198.51.100.10', 'fd7a:115c:a1e0::1', 'loopback'], 'once per address, loopback as one')
        await self.call('GET', '/', forwarded_for=OWN[0])
        self.assertEqual(len([line for line in self.log.lines if 'came from this machine (' in line]), len(refused))

    async def test_a_request_from_the_kits_other_machine_is_refused_and_the_owners_phone_is_served(self):
        """fix9: ce-edge is an untagged node of the owner, and dev holds an SSH key to it: `ssh ce-edge curl` would
        arrive with ce-edge's address and the owner's login."""
        for client in (EDGE, '::ffff:' + EDGE):
            with self.subTest(client=client):
                status, headers, _ = await self.call('GET', '/', forwarded_for=client)
                self.assertEqual(status, 403)
                self.assertNotIn('set-cookie', headers)
        self.assertIn('ui: refused a request that came from ce-edge (' + EDGE + "): no agent on the kit's machines is "
                      'the owner', self.log.lines)
        status, headers, _ = await self.call('GET', '/', forwarded_for=PHONE)
        self.assertEqual(status, 200, "the owner's phone is never refused")
        self.assertIn('set-cookie', headers)

    async def test_without_one_plain_client_address_nothing_is_served(self):
        for value in (None, '', ' ', 'unknown', PEER + ', ' + PEER, PEER + ',', PEER + ':443', '[' + PEER + ']',
                      'fe80::1%eth0', '1.2.3', 'x' * 100):
            with self.subTest(value=value):
                status, headers, _ = await self.call('GET', '/', forwarded_for=value)
                self.assertEqual(status, 403)
                self.assertNotIn('set-cookie', headers)
        status, _, _ = await self.call('GET', '/', headers=[('X-Forwarded-For', PEER)])
        self.assertEqual(status, 400, 'a second X-Forwarded-For makes the request ambiguous')

    async def test_the_api_and_the_websockets_refuse_this_machine_too(self):
        cookie, csrf = await self.session()
        self.assertEqual((await self.api('GET', '/api/status', cookie=cookie, csrf=csrf))[0], 200)
        for client in (OWN[0], '127.0.0.1'):
            with self.subTest(client=client):
                status, _, _ = await self.api('GET', '/api/status', cookie=cookie, csrf=csrf, forwarded_for=client)
                self.assertEqual(status, 403)
                status, _, _ = await self.api('POST', '/api/control/takeover', {}, cookie=cookie, csrf=csrf,
                                              forwarded_for=client)
                self.assertEqual(status, 403)
        self.assertNotIn('takeover', self.facade.calls)
        reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
        try:
            writer.write(request_bytes('GET', '/ws/events', cookie=cookie, origin=ORIGIN, forwarded_for=OWN[1],
                                       headers=[('Upgrade', 'websocket'), ('Connection', 'Upgrade'),
                                                ('Sec-WebSocket-Key', 'dGhlIHNhbXBsZSBub25jZQ=='),
                                                ('Sec-WebSocket-Version', '13')]))
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 5)
            self.assertEqual(int(head.split(b' ')[1]), 403)
        finally:
            writer.close()


class UnrecordedSettingsTests(Harness):
    settings = dict(SETTINGS, self_addresses=[])

    async def test_settings_without_self_addresses_serve_nothing(self):
        status, _, _ = await self.call('GET', '/')
        self.assertEqual(status, 403)
        self.assertTrue(any('not configured' in line and 'self_addresses' in line for line in self.log.lines))


class UnnamedPeersTests(Harness):
    settings = dict(SETTINGS, refused_peers={})

    async def test_settings_that_name_none_of_the_kits_machines_serve_nothing(self):
        status, _, _ = await self.call('GET', '/', forwarded_for=PHONE)
        self.assertEqual(status, 403)
        self.assertTrue(any('not configured' in line and 'refused_peers' in line for line in self.log.lines))


class OnePeerUnnamedTests(Harness):
    settings = dict(SETTINGS, refused_peers={'fixture-peer': []})

    async def test_settings_that_leave_out_one_of_the_kits_machines_serve_nothing(self):
        """A hand edit that drops ce-edge would otherwise serve ce-edge: every name in KIT_PEERS must be there."""
        self.assertEqual(ui_settings.KIT_PEERS, ('ce-edge',))
        for client in (PHONE, EDGE):
            with self.subTest(client=client):
                self.assertEqual((await self.call('GET', '/', forwarded_for=client))[0], 403)
        self.assertTrue(any('not configured' in line and 'refused_peers does not name ce-edge' in line for line in self.log.lines))


#: ce-edge as `tailscale whois` names it once it is on the tailnet; an address no read of the UI has seen.
EDGE_NODE = {'name': 'ce-edge.tail0000.ts.net.', 'hostname': 'ce-edge', 'tags': [], 'login': LOGIN}
NEW = '198.51.100.23'
REVEAL = {'account': ACCOUNT, 'field': 'PASSWORD'}


class ExtraRefusedPeerTests(Harness):
    settings = dict(SETTINGS, refused_peers={**SETTINGS['refused_peers'], 'legacy-peer': [NEW]})

    async def test_extra_peer_in_existing_settings_remains_refused(self):
        self.assertEqual((await self.call('GET', '/', forwarded_for=NEW))[0], 403)
        self.assertEqual((await self.call('GET', '/', forwarded_for=PHONE))[0], 200)


class WhoisTests(Harness):
    """VIEWER2-2, over HTTP: the recorded and read addresses are a second line; whois decides for every request."""

    async def asyncSetUp(self):
        self.nodes = {}
        self.asked = []
        await super().asyncSetUp()

    def fake_whois(self, client):
        self.asked.append(client)
        node = self.nodes.get(client, OWNER_NODE)
        if isinstance(node, BaseException):
            raise node
        return node() if callable(node) else dict(node)

    def revealed(self):
        return [c for c in self.facade.calls if isinstance(c, tuple) and c[0] == 'pm_get']

    async def test_a_kit_machine_that_joined_after_start_is_refused_before_any_refresh(self):
        """ce-edge joins the tailnet (or comes back) after the UI read, at an address nothing recorded; an agent that
        reaches it by SSH asks for a page and, with the owner's session, a password."""
        self.nodes[NEW] = EDGE_NODE
        cookie, csrf = await self.session()
        status, headers, _ = await self.call('GET', '/', forwarded_for=NEW)
        self.assertEqual(status, 403)
        self.assertNotIn('set-cookie', headers)
        self.assertEqual((await self.api('POST', '/api/pm/reveal', REVEAL, cookie=cookie, csrf=csrf,
                                         forwarded_for=NEW))[0], 403)
        self.assertEqual(self.revealed(), [])
        self.assertIn(NEW, self.asked)
        self.assertIn('ui: refused a request that came from ce-edge (' + NEW + "): no agent on the kit's machines is "
                      'the owner', self.log.lines)

    async def test_the_kits_machines_by_any_of_their_names_and_tagged_or_other_users_nodes_are_refused(self):
        refused = {'198.51.100.24': {'name': 'ce-edge-1.tail0000.ts.net.', 'hostname': 'ce-edge'},   # re-enrolled
                   '198.51.100.25': {'name': 'CE-EDGE.tail0000.ts.net.', 'hostname': 'renamed'},
                   '198.51.100.26': {'name': 'forge.tail0000.ts.net.', 'hostname': 'renamed'},
                   '198.51.100.27': {'name': 'forge.tail0000.ts.net.', 'hostname': 'forge'},
                   '198.51.100.28': {'name': 'other.tail0000.ts.net.', 'hostname': 'forge'},
                   '198.51.100.29': {'name': 'runner.tail0000.ts.net.', 'hostname': 'runner', 'tags': ['tag:ci'],
                                   'login': 'tagged-devices'},
                   '198.51.100.30': {'name': 'friend.tail0000.ts.net.', 'hostname': 'friend',
                                   'login': 'friend@example.com'},
                   # Tagged, whichever user whois reports for it: tags decide on their own.
                   '198.51.100.31': {'name': 'server.tail0000.ts.net.', 'hostname': 'server', 'tags': ['tag:server']}}
        served = {PHONE: OWNER_NODE,
                  '198.51.100.5': {'name': 'laptop-1.tail0000.ts.net.', 'hostname': 'laptop-1'},
                  '198.51.100.47': {'name': 'ce-edge-old.tail0000.ts.net.', 'hostname': 'ce-edge-old'}}
        for client, node in list(refused.items()) + list(served.items()):
            self.nodes[client] = dict({'tags': [], 'login': LOGIN}, **node)
        cookie, csrf = await self.session()
        for client in refused:
            with self.subTest(client=client):
                self.assertEqual((await self.call('GET', '/', forwarded_for=client))[0], 403)
                self.assertEqual((await self.api('POST', '/api/pm/reveal', REVEAL, cookie=cookie, csrf=csrf,
                                                 forwarded_for=client))[0], 403)
        self.assertEqual(self.revealed(), [])
        for client in served:
            with self.subTest(client=client):
                self.assertEqual((await self.call('GET', '/', forwarded_for=client))[0], 200, "the owner's own device")
        self.assertIn('ui: refused a request that came from runner.tail0000.ts.net. (198.51.100.29): a tagged node or '
                      "not the owner's", self.log.lines)

    async def test_a_failed_or_slow_whois_refuses_until_a_later_one_names_the_owners_device(self):
        cookie, csrf = await self.session()
        self.nodes[PHONE] = ValueError('peer not found')
        self.assertEqual((await self.call('GET', '/', forwarded_for=PHONE))[0], 403)
        self.assertEqual((await self.api('POST', '/api/pm/reveal', REVEAL, cookie=cookie, csrf=csrf,
                                         forwarded_for=PHONE))[0], 403)
        self.assertEqual(self.asked.count(PHONE), 1, 'a failure is remembered for WHOIS_FAILED_SECONDS')
        self.assertIn('ui: tailscale whois could not name the node of ' + PHONE + ' (ValueError): its requests are '
                      'refused', self.log.lines)
        self.nodes[PHONE] = lambda: time.sleep(0.5) or dict(OWNER_NODE)
        with patch.object(server, 'WHOIS_FAILED_SECONDS', 0), patch.object(server, 'WHOIS_TIMEOUT', 0.05):
            self.assertEqual((await self.call('GET', '/', forwarded_for=PHONE))[0], 403, 'too slow is a failure')
            self.nodes[PHONE] = OWNER_NODE
            self.assertEqual((await self.api('POST', '/api/pm/reveal', REVEAL, cookie=cookie, csrf=csrf,
                                             forwarded_for=PHONE))[0], 200)
        self.assertEqual(len(self.revealed()), 1)

    async def test_the_owners_phone_is_served_once_whois_names_it_and_the_answer_stands_briefly(self):
        status, headers, body = await self.call('GET', '/', forwarded_for=PHONE)
        self.assertEqual(status, 200)
        cookie = headers['set-cookie'][0].split(';')[0]
        csrf = body.split(b'name="ce-csrf" content="')[1].split(b'"')[0].decode()
        status, _, doc = await self.api('POST', '/api/pm/reveal', REVEAL, cookie=cookie, csrf=csrf, forwarded_for=PHONE)
        self.assertEqual((status, doc['value']), (200, SENTINEL))
        self.assertEqual(self.asked, [PHONE], 'one whois for both: its answer stands WHOIS_SECONDS')
        self.assertEqual(server.WHOIS_SECONDS, 30)
        with patch.object(server, 'WHOIS_SECONDS', 0):
            self.assertEqual((await self.api('GET', '/api/status', cookie=cookie, csrf=csrf, forwarded_for=PHONE))[0],
                             200)
        self.assertEqual(self.asked, [PHONE, PHONE], 'asked again once the answer is older')

    async def test_requests_that_come_together_from_one_address_share_one_whois(self):
        """A burst of connections from one address asks tailscaled once, not once each (review R3)."""
        self.nodes[PHONE] = lambda: time.sleep(0.2) or dict(OWNER_NODE)
        answers = await asyncio.gather(*(self.call('GET', '/', forwarded_for=PHONE) for _ in range(12)))
        self.assertEqual([a[0] for a in answers], [200] * 12)
        self.assertEqual(self.asked.count(PHONE), 1)

    async def test_an_existing_session_is_refused_once_whois_names_its_source_another_node(self):
        """The owner's session, its API calls and WebSockets, after the address it came from turns out to be ce-edge's
        (re-enrolled there), are refused at the next whois."""
        cookie, csrf = await self.session()
        self.assertEqual((await self.api('GET', '/api/status', cookie=cookie, csrf=csrf))[0], 200)
        status, ws = await self.websocket('/ws/events', cookie=cookie)
        self.assertEqual(status, 101)
        await ws.close()
        self.nodes[PEER] = EDGE_NODE
        with patch.object(server, 'WHOIS_SECONDS', 0):
            self.assertEqual((await self.api('GET', '/api/status', cookie=cookie, csrf=csrf))[0], 403)
            self.assertEqual((await self.api('POST', '/api/pm/reveal', REVEAL, cookie=cookie, csrf=csrf))[0], 403)
            for path in ('/ws/events', '/ws/vnc'):
                with self.subTest(path=path):
                    self.assertEqual((await self.websocket(path, cookie=cookie))[0], 403)
        self.assertEqual(self.revealed(), [])


class WhoisReaderTests(unittest.TestCase):
    """The default whois: `tailscale whois --json ADDRESS` (tailscaled answers it without root); never the real CLI."""

    def run_with(self, returncode, payload):
        seen = []

        def fake(argv, **kw):
            seen.append((argv, kw.get('timeout'), kw.get('env')))
            out = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
            return subprocess.CompletedProcess(argv, returncode, out, b'')
        with patch.object(server.subprocess, 'run', fake):
            try:
                return server.tailscale_whois('198.51.100.50'), seen
            except ValueError as e:
                return e, seen

    def test_it_names_the_node_its_tags_and_its_user(self):
        node, seen = self.run_with(0, {'Node': {'Name': 'ce-edge.tail0000.ts.net.', 'Tags': None,
                                                'Hostinfo': {'Hostname': 'ce-edge'}},
                                       'UserProfile': {'LoginName': LOGIN}, 'CapMap': {}})
        self.assertEqual(node, {'name': 'ce-edge.tail0000.ts.net.', 'hostname': 'ce-edge', 'tags': [], 'login': LOGIN})
        self.assertEqual(seen, [(['tailscale', 'whois', '--json', '198.51.100.50'], server.WHOIS_TIMEOUT,
                                 {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})])
        tagged, _ = self.run_with(0, {'Node': {'Name': 'r.ts.net.', 'Tags': ['tag:ci']}, 'UserProfile': {}})
        self.assertEqual(tagged, {'name': 'r.ts.net.', 'hostname': '', 'tags': ['tag:ci'], 'login': ''})

    def test_an_unknown_address_or_an_odd_answer_is_an_error(self):
        for code, payload in ((1, 'peer not found'), (0, 'not json'), (0, {}), (0, {'Node': {}}), (0, [])) + tuple(
                (0, {'Node': {'Name': 'x.ts.net.', 'Tags': tags}}) for tags in ('tag:ci', '', {}, 0)):
            with self.subTest(code=code, payload=payload):
                self.assertIsInstance(self.run_with(code, payload)[0], ValueError)

    def test_a_full_cache_is_emptied_and_its_addresses_asked_again(self):
        asked = []
        app = server.App(FakeFacade(None), SETTINGS, local_addresses=lambda: [],
                         whois=lambda c: asked.append(c) or dict(OWNER_NODE))
        with patch.object(server, 'WHOIS_CACHE', 2):
            for client in ('198.51.100.37', '198.51.100.38', '198.51.100.41', '198.51.100.37'):
                self.assertEqual(asyncio.run(app.whois_node(client)), OWNER_NODE)
        self.assertEqual(asked, ['198.51.100.37', '198.51.100.38', '198.51.100.41', '198.51.100.37'])
        self.assertLessEqual(len(app.whois_answers), 2)

    def test_the_kits_machines_are_named_by_host_name_or_dns_label(self):
        def node(name, hostname):
            return {'name': name, 'hostname': hostname, 'tags': [], 'login': LOGIN}
        self.assertEqual(ui_settings.KIT_MACHINES, ('forge', 'ce-edge'))
        for n, expected in ((node('ce-edge.t.ts.net.', 'x'), 'ce-edge'), (node('x.t.ts.net.', 'ce-edge'), 'ce-edge'),
                            (node('forge.t.ts.net.', 'x'), 'forge'), (node('x.t.ts.net.', 'forge'),
                                                                            'forge'),
                            (node('ce-edge-1.t.ts.net.', 'ce-edge-old'), None), (node('laptop-1.t.ts.net.', 'laptop-1'), None),
                            (node('owners-phone.t.ts.net.', "Owner's phone"), None)):
            with self.subTest(node=n):
                self.assertEqual(server.kit_machine(n), expected)


class StartTests(unittest.IsolatedAsyncioTestCase):
    """The addresses read when the UI starts are refused beside the recorded ones; a failed read keeps those."""

    def app(self, local_addresses):
        return server.App(FakeFacade(None), SETTINGS, local_addresses=local_addresses, whois=lambda c: dict(OWNER_NODE))

    @staticmethod
    def request(client):
        return web.Request('GET', '/', {'host': HOST, 'tailscale-user-login': LOGIN, 'x-forwarded-for': client}, b'')

    async def test_an_address_read_at_start_is_refused_too(self):
        app = self.app(lambda: ['198.51.100.35', 'not an address', '::1'])
        await app.refresh_addresses()
        self.assertEqual(app.started_addresses, {'198.51.100.35': 'this machine', '::1': 'this machine'})
        with self.assertRaises(web.HTTPError) as e, self.assertLogs('ce_browser_ui', 'WARNING'):
            await app.identity(self.request('198.51.100.35'), SETTINGS)
        self.assertEqual(e.exception.status, 403)
        self.assertEqual(await app.identity(self.request(PEER), SETTINGS), LOGIN)

    async def test_later_reads_add_addresses_and_a_failed_one_takes_none_away(self):
        """ce-edge may join the tailnet after the UI started, and a read at boot may come before tailscaled answers:
        the UI reads again every REFRESH_SECONDS and only ever adds."""
        answers = [['198.51.100.35'], ValueError('later'), {'198.51.100.23': 'ce-edge'}]

        def reader():
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        app = self.app(reader)
        await app.refresh_addresses()
        with self.assertLogs('ce_browser_ui', 'WARNING'):
            await app.refresh_addresses()
        self.assertEqual(app.started_addresses, {'198.51.100.35': 'this machine'}, 'a failed read takes nothing away')
        await app.refresh_addresses()
        self.assertEqual(app.started_addresses, {'198.51.100.35': 'this machine', '198.51.100.23': 'ce-edge'})
        with self.assertRaises(web.HTTPError), self.assertLogs('ce_browser_ui', 'WARNING') as refused:
            await app.identity(self.request('198.51.100.23'), SETTINGS)
        self.assertIn('came from ce-edge', refused.output[0])

    async def test_serve_reads_again_every_refresh_interval_until_it_stops(self):
        import socket
        import tempfile
        import os
        reads = []
        with tempfile.TemporaryDirectory() as d, patch.object(server, 'REFRESH_SECONDS', 0.02):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(os.path.join(d, 'ui.sock'))
            sock.listen(1)
            sock.setblocking(False)
            task = asyncio.ensure_future(server.serve(sock, FakeFacade(None), SETTINGS,
                                                      local_addresses=lambda: reads.append(1) or []))
            for _ in range(200):
                if len(reads) >= 3:
                    break
                await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            stopped = len(reads)
            await asyncio.sleep(0.1)
            sock.close()
        self.assertGreaterEqual(stopped, 3)
        self.assertEqual(len(reads), stopped, 'no read after the UI stopped')

    async def test_refusals_are_logged_at_most_64_times(self):
        app = self.app(lambda: ['100.64.%d.%d' % (i // 250, i % 250 + 1) for i in range(100)])
        await app.refresh_addresses()
        with self.assertLogs('ce_browser_ui', 'WARNING') as logs:
            for client in sorted(app.started_addresses) + ['127.0.%d.1' % i for i in range(20)]:
                with self.assertRaises(web.HTTPError):
                    await app.identity(self.request(client), SETTINGS)
        self.assertEqual(len(logs.output), 64)

    async def test_a_failed_read_keeps_the_recorded_addresses(self):
        def broken():
            raise ValueError('S3NT1NEL-tailscale-output')
        app = self.app(broken)
        with self.assertLogs('ce_browser_ui', 'WARNING') as logs:
            await app.refresh_addresses()
        self.assertEqual(app.started_addresses, {})
        self.assertIn('could not be read (ValueError)', logs.output[0])
        self.assertNotIn('S3NT1NEL', ''.join(logs.output))
        for client in OWN + [EDGE]:
            with self.subTest(client=client), self.assertRaises(web.HTTPError), self.assertLogs('ce_browser_ui', 'WARNING'):
                await app.identity(self.request(client), SETTINGS)

    async def test_at_start_the_ui_reads_where_edge_is_now(self):
        """fix9: the names come from the settings (enable records them from ce_core.HOSTS); an address ce-edge has now,
        which the settings do not hold yet, is refused once the UI started; the owner's phone and a machine whose name
        only resembles ce-edge are not."""
        app = server.App(FakeFacade(None), SETTINGS, whois=lambda c: dict(OWNER_NODE))
        status = status_with_peers(edge_addresses=('198.51.100.50', '2001:db8::50'))
        seen = []

        def fake(argv, **kw):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, json.dumps(status).encode(), b'')
        with patch.object(server.subprocess, 'run', fake):
            await app.refresh_addresses()
        self.assertEqual(seen, [['tailscale', 'status', '--json']])
        self.assertEqual(app.started_addresses.get('198.51.100.50'), 'ce-edge')
        self.assertEqual(app.started_addresses.get('2001:db8::50'), 'ce-edge')
        with self.assertRaises(web.HTTPError), self.assertLogs('ce_browser_ui', 'WARNING') as refused:
            await app.identity(self.request('198.51.100.50'), SETTINGS)
        self.assertIn('came from ce-edge (198.51.100.50)', refused.output[0])
        for client in (PHONE, '198.51.100.5', '198.51.100.47'):
            with self.subTest(client=client):
                self.assertEqual(await app.identity(self.request(client), SETTINGS), LOGIN)

    async def test_serve_reads_the_addresses_before_it_serves(self):
        import socket
        import tempfile
        import os
        calls = []
        real = asyncio.start_unix_server

        async def start(*a, **kw):
            calls.append('serving')
            return await real(*a, **kw)
        with tempfile.TemporaryDirectory() as d:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(os.path.join(d, 'ui.sock'))
            sock.listen(1)
            sock.setblocking(False)
            with patch.object(server.asyncio, 'start_unix_server', start):
                task = asyncio.ensure_future(server.serve(sock, FakeFacade(None), SETTINGS,
                                                          local_addresses=lambda: calls.append('read') or []))
                for _ in range(100):
                    if 'serving' in calls:
                        break
                    await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            sock.close()
        self.assertEqual(calls, ['read', 'serving'])


class TailscaleAddressTests(unittest.TestCase):
    """The default reader: `tailscale status --json`'s Self.TailscaleIPs, plus loopback; never the real CLI here."""

    def run_with(self, returncode, payload, peers=()):
        seen = []

        def fake(argv, **kw):
            seen.append((argv, kw.get('timeout'), kw.get('env')))
            return subprocess.CompletedProcess(argv, returncode, json.dumps(payload).encode(), b'')
        with patch.object(server.subprocess, 'run', fake):
            try:
                return server.tailscale_addresses(peers), seen
            except ValueError as e:
                return e, seen

    def test_it_reads_this_machines_tailnet_addresses_and_adds_loopback(self):
        found, seen = self.run_with(0, {'Self': {'TailscaleIPs': ['198.51.100.33', 'FD7A:115C:A1E0::7', 'junk']}})
        self.assertEqual(found, {'198.51.100.33': 'this machine', 'fd7a:115c:a1e0::7': 'this machine',
                                 '127.0.0.1': 'this machine', '::1': 'this machine'})
        self.assertEqual(seen[0][0], ['tailscale', 'status', '--json'])
        self.assertTrue(seen[0][1])
        self.assertEqual(set(seen[0][2]), {'PATH', 'LANG'}, 'an environment built from nothing')

    def test_the_kits_other_machines_are_found_by_their_exact_name_only(self):
        found, _ = self.run_with(0, status_with_peers(), peers=('ce-edge',))
        with self.assertLogs('ce_browser_ui', 'INFO') as logs:
            without_edge, _ = self.run_with(0, status_with_peers(edge_addresses=None), peers=('ce-edge',))
        self.assertNotIn('ce-edge', without_edge.values())
        self.assertIn('INFO:ce_browser_ui:ui: ce-edge is not on the tailnet; no address of it is refused', logs.output)
        self.assertEqual({a: w for a, w in found.items() if w != 'this machine'},
                         {'198.51.100.50': 'ce-edge', '2001:db8::50': 'ce-edge'})
        by_label = status_with_peers(edge_addresses=None)
        by_label['Peer']['nodekey:x'] = {'HostName': 'localhost', 'DNSName': 'ce-edge.tail0000.ts.net.',
                                         'TailscaleIPs': ['198.51.100.44']}
        found, _ = self.run_with(0, by_label, peers=('ce-edge',))
        self.assertEqual(found.get('198.51.100.44'), 'ce-edge', 'the first label of the DNS name counts too')
        self.assertNotIn(PHONE, found)
        self.assertNotIn('198.51.100.47', found, 'ce-edge-1 is not ce-edge')
        for peer in ({'HostName': 'ce-edge', 'DNSName': 'edge.tail0000.ts.net.', 'TailscaleIPs': ['198.51.100.45']},
                     {'HostName': 'renamed', 'DNSName': 'CE-EDGE.tail0000.ts.net.', 'TailscaleIPs': ['198.51.100.45']}):
            with self.subTest(peer=peer):
                one = status_with_peers(edge_addresses=None)
                one['Peer']['nodekey:x'] = peer
                found, _ = self.run_with(0, one, peers=('ce-edge',))
                self.assertEqual(found.get('198.51.100.45'), 'ce-edge', 'the host name alone, or the label in any case')

    def test_no_address_or_a_failure_is_an_error(self):
        for code, payload in ((1, {}), (0, {'Self': {}}), (0, {'Self': {'TailscaleIPs': ['junk']}})):
            with self.subTest(code=code, payload=payload):
                self.assertIsInstance(self.run_with(code, payload)[0], ValueError)


class SettingsTests(unittest.TestCase):
    def test_self_addresses_are_a_short_list_of_canonical_addresses(self):
        self.assertEqual(ui_settings.checked(SETTINGS)['self_addresses'], OWN)
        without = {k: v for k, v in SETTINGS.items() if k != 'self_addresses'}
        for doc in (without, dict(SETTINGS, self_addresses='198.51.100.10'), dict(SETTINGS, self_addresses=['FD7A::1']),
                    dict(SETTINGS, self_addresses=['::ffff:198.51.100.10']), dict(SETTINGS, self_addresses=['fe80::1%eth0']),
                    dict(SETTINGS, self_addresses=['198.51.100.10', '198.51.100.10']), dict(SETTINGS, self_addresses=[7]),
                    dict(SETTINGS, self_addresses=[['198.51.100.10']]), dict(SETTINGS, frame_ancestors=[['https://a.example']]),
                    dict(SETTINGS, self_addresses=['10.0.0.%d' % i for i in range(17)])):
            with self.subTest(doc=doc.get('self_addresses')), self.assertRaises(ui_settings.Invalid):
                ui_settings.checked(doc)
        self.assertEqual(ui_settings.default()['self_addresses'], [])

    def test_refused_peers_name_machines_and_hold_their_addresses(self):
        self.assertEqual(ui_settings.checked(SETTINGS)['refused_peers'], SETTINGS['refused_peers'])
        without = {k: v for k, v in SETTINGS.items() if k != 'refused_peers'}
        for doc in (without, dict(SETTINGS, refused_peers=[]), dict(SETTINGS, refused_peers={'CE-EDGE': []}),
                    dict(SETTINGS, refused_peers={'ce-edge.tail0000.ts.net': []}),
                    dict(SETTINGS, refused_peers={'ce-edge': '198.51.100.16'}),
                    dict(SETTINGS, refused_peers={'ce-edge': ['FD7A::2']}),
                    dict(SETTINGS, refused_peers={'m%d' % i: [] for i in range(9)})):
            with self.subTest(doc=doc.get('refused_peers')), self.assertRaises(ui_settings.Invalid):
                ui_settings.checked(doc)
        self.assertEqual(ui_settings.default()['refused_peers'], {})


if __name__ == '__main__':
    unittest.main()
