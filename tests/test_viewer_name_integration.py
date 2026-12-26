"""The private viewer name end to end, mocked (PES #147): the real TLS terminator in front of the real UI on its proxy
transport, and the viewer command's own probe against it.

What must hold where the three parts meet: the terminator's PROXY v2 header to ui-tls.sock is the one the UI accepts
(source and authority); an owner device reaches a page on either name, the private name with HSTS; a session made on
one name is refused on the other; and the probe `viewer enable` runs (root, this machine's tailnet source) is served by
the terminator and refused by the UI as this machine, with the installed certificate presented. The kernel uid lookup
and whois are injected; no tailscaled, systemd, /etc or /proc is read.
"""
import asyncio
import functools
import json
import os
import pathlib
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
import ce_browser_certs as certs
import ce_browser_tls as T
import ce_browser_viewer as V
from ce_browser_ui import server as ui_server
from ce_browser_ui import settings as ui_settings
from test_browser_ui import HOST, LOGIN, PEER, SETTINGS, Harness

NAME = ui_settings.PRIVATE_NAMES[0]
SELF = SETTINGS['self_addresses'][0]          # this machine's tailnet IPv4 in the UI's settings
DENIED = '198.51.100.46'                          # a retained address which is no longer this machine's


@unittest.skipIf(shutil.which('openssl') is None, 'openssl is not installed')
class NameEndToEndTests(Harness):
    settings = dict(SETTINGS, names=[NAME], self_addresses=[*SETTINGS['self_addresses'], DENIED])
    transport = 'proxy'

    async def asyncSetUp(self):
        self.enterContext(patch.object(ui_server, 'tailscale_addresses', return_value={SELF: 'this machine'}))
        await super().asyncSetUp()
        self.pki = pathlib.Path(tempfile.mkdtemp(prefix='ce-name-'))
        self.addCleanup(shutil.rmtree, self.pki, True)
        store = self.store = self.pki / 'store'
        self.chains = {}
        with patch.object(certs, 'OWNER_UID', os.getuid()):
            key, crt = self.pki / 'dev.key', self.pki / 'dev.crt'
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
                            '-nodes', '-keyout', str(key), '-out', str(crt), '-days', '2', '-subj', '/',
                            '-addext', 'subjectAltName=DNS:' + NAME], check=True, capture_output=True)
            certs.install('dev', crt.read_text(), key.read_text(), root=store)
            self.chains[NAME] = crt
        self.owner = patch.object(certs, 'OWNER_UID', os.getuid())
        self.owner.start()
        self.addCleanup(self.owner.stop)
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen()
        self.address = self.listener.getsockname()
        # The kernel's answer for every peer is root's, as for tailscaled; the uid check itself is test_browser_tls's.
        self.terminator = T.Terminator(self.settings, self.sock_path, lookup=lambda peer, local: 0,
                                       current=functools.partial(certs.current, root=store))
        self.warnings = []
        self.terminator.warned.warn = self.warnings.append
        self.serving = asyncio.ensure_future(self.terminator.serve(self.listener))
        self.addCleanup(self.listener.close)

    async def asyncTearDown(self):
        self.serving.cancel()
        await asyncio.gather(self.serving, return_exceptions=True)
        await super().asyncTearDown()

    def device(self, host, request, source=PEER, address=None):
        """An owner device as tailscaled forwards it: a PROXY v2 header naming its tailnet address, then TLS for `host`
        trusting only that host's throwaway certificate, then one HTTP request. Returns (status, headers, body)."""
        context = ssl.create_default_context(cafile=str(self.chains[NAME]))
        context.set_alpn_protocols(['http/1.1'])
        with socket.create_connection(address or self.address, timeout=5) as raw:
            raw.sendall(V.proxy_header((source, 50000), ('198.51.100.10', 443)))
            with context.wrap_socket(raw, server_hostname=host) as tls:
                self.assertEqual(tls.selected_alpn_protocol(), 'http/1.1')
                tls.sendall(request)
                data = b''
                while b'\r\n\r\n' not in data:
                    chunk = tls.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                raw_head, _, raw_body = data.partition(b'\r\n\r\n')
                m = re.search(rb'(?im)^content-length:\s*(\d+)\s*$', raw_head)
                want = int(m.group(1)) if m else 0
                while len(raw_body) < want:
                    chunk = tls.recv(65536)
                    if not chunk:
                        break
                    raw_body += chunk
                data = raw_head + b'\r\n\r\n' + raw_body if b'\r\n\r\n' in data else data
        head = data.split(b'\r\n\r\n', 1)[0].decode('latin-1').split('\r\n')
        headers = {}
        for line in head[1:]:
            key, _, value = line.partition(':')
            headers.setdefault(key.strip().lower(), []).append(value.strip())
        return int(head[0].split(' ')[1]), headers, data

    @staticmethod
    def get(host, path='/', *, cookie=None, extra=()):
        lines = ['GET ' + path + ' HTTP/1.1', 'Host: ' + host, 'Sec-Fetch-Site: none', 'Connection: close']
        if cookie:
            lines.append('Cookie: ' + cookie)
        lines += list(extra)
        return ('\r\n'.join(lines) + '\r\n\r\n').encode()

    async def test_owner_reaches_the_private_name_and_retired_sni_is_refused(self):
        status, headers, _ = await asyncio.to_thread(self.device, NAME, self.get(NAME))
        self.assertEqual(status, 200)
        self.assertEqual(headers['strict-transport-security'], ['max-age=31536000'])
        for retired in ('browser.dev.example.com', HOST):
            with self.subTest(retired=retired), self.assertRaises((OSError, ssl.SSLError)):
                await asyncio.to_thread(self.device, retired, self.get(retired))

    async def test_the_terminator_passes_only_the_device_identity_and_sni_on(self):
        # A Tailscale-User-Login a device sends never names anyone on this path, and a Host other than the name refuses.
        status, _, _ = await asyncio.to_thread(self.device, NAME, self.get(NAME, extra=['Tailscale-User-Login: ' + LOGIN]))
        self.assertEqual(status, 403)
        status, _, _ = await asyncio.to_thread(self.device, NAME, self.get(HOST))
        self.assertEqual(status, 403)

    async def test_the_viewer_probe_is_served_by_the_terminator_and_refused_as_this_machine(self):
        for host in (NAME,):
            expected = V.first_certificate(self.chains[host].read_text())
            line = await asyncio.to_thread(V.probe, host, host, expected, SELF, address=self.address)
            self.assertTrue(re.match(r'HTTP/1\.1 403\b', line), line)
        self.assertTrue(any('this machine' in line for line in self.log.lines), self.log.lines)
        # A probe that named a loopback source would be refused by the terminator before any TLS.
        with self.assertRaises((OSError, ssl.SSLError)):
            await asyncio.to_thread(V.probe, NAME, NAME, V.first_certificate(self.chains[NAME].read_text()),
                                    '127.0.0.1', address=self.address, timeout=3)
        self.assertIn('PROXY source is not a Tailscale address', self.warnings)

    async def test_the_probe_header_does_not_identify_the_controller_to_devices_or_wrong_hosts(self):
        challenge = 'X-CE-Viewer-Probe: ' + '1' * 32
        for source, host, path, expected in (
                (PEER, NAME, '/browser', 200), (SELF, HOST, '/browser', 403), (SELF, NAME, '/', 403)):
            with self.subTest(source=source, host=host, path=path):
                status, headers, _ = await asyncio.to_thread(
                    self.device, NAME, self.get(host, path, extra=[challenge]), source=source)
                self.assertEqual(status, expected)
                self.assertNotIn('x-ce-viewer-probe', headers)

    async def test_the_probe_ignores_an_address_only_in_the_self_denylist(self):
        challenge = 'X-CE-Viewer-Probe: ' + '2' * 32
        status, headers, _ = await asyncio.to_thread(
            self.device, NAME, self.get(NAME, '/browser', extra=[challenge]), source=DENIED)
        self.assertEqual(status, 403)
        self.assertNotIn('x-ce-viewer-probe', headers)
        self.assertNotIn('set-cookie', headers)

    def post(self, host, path, cookie, csrf, *, origin=None, doc=None):
        body = json.dumps({} if doc is None else doc)
        return ('POST ' + path + ' HTTP/1.1\r\nHost: ' + host + '\r\nCookie: ' + cookie +
                '\r\nOrigin: ' + (origin or 'https://' + host) + '\r\nX-CE-CSRF: ' + csrf +
                '\r\nContent-Type: application/json\r\nContent-Length: ' + str(len(body)) +
                '\r\nConnection: close\r\n\r\n' + body).encode()

    async def test_current_node_proof_is_a_refusal_without_a_session(self):
        nonce = '3' * 32
        challenge = 'X-CE-Viewer-Probe: ' + nonce
        status, headers, _ = await asyncio.to_thread(
            self.device, NAME, self.get(NAME, '/browser', extra=[challenge]), source=SELF)
        self.assertEqual(status, 403)
        self.assertEqual(headers['x-ce-viewer-probe'], [nonce + ':main'])
        self.assertNotIn('set-cookie', headers)
        status, headers, _ = await asyncio.to_thread(
            self.device, NAME, self.get(NAME, '/', extra=[challenge]), source=SELF)
        self.assertEqual(status, 403)
        self.assertNotIn('x-ce-viewer-probe', headers)

    async def test_browser_cookie_origin_and_csrf_bind_the_owner_session(self):
        name = NAME
        main = self.settings
        main_app = ui_server.App(self.facade, main, transport='proxy', downloads=self.downloads,
                                 local_addresses=lambda: [], whois=self.fake_whois)
        self.terminator.ui_socket = str(self.pki / 'main-ui')
        async with await asyncio.start_unix_server(main_app.connection, path=self.terminator.ui_socket):
            host, address, cookie_name = name, self.address, '__Host-ce-browser'
            status, headers, page = await asyncio.to_thread(self.device, name, self.get(host, '/browser'), address=address)
            self.assertEqual(status, 200)
            self.assertIn(b'<title>OM Browser', page)
            self.assertIn(b'data-ce-mount="browser"', page)
            cookie = headers['set-cookie'][0].split(';')[0]
            self.assertTrue(cookie.startswith(cookie_name + '='))
            csrf = re.search(rb'name="ce-csrf" content="([^"]+)"', page)[1].decode()
            cookies = 'other=unrelated; ' + cookie
            calls_before = self.facade.calls.count('takeover')
            other_host = name + ':8443'
            other_cookie, other_csrf = cookie_name + '=invalid', 'wrong'
            path = '/api/control/takeover'
            own = self.post(host, path, cookies, csrf)
            cases = ((self.get(other_host), 403),
                     (self.post(host, path, other_cookie, other_csrf), 403),
                     (self.post(host, path, cookies, other_csrf), 403),
                     (self.post(host, path, cookies, csrf, origin='https://' + other_host), 403),
                     (own.replace(b'\r\nOrigin:', b'\r\nSec-Fetch-Site: same-site\r\nOrigin:'), 403),
                     (own, 200))
            for request, expected in cases:
                status, headers, _ = await asyncio.to_thread(self.device, name, request, address=address)
                self.assertEqual(status, expected)
                self.assertNotIn('access-control-allow-origin', headers)
            self.assertEqual(self.facade.calls.count('takeover'), calls_before + 1)
            for address in (self.address,):
                for legacy in ('browser.dev.example.com', HOST):
                    with self.assertRaises((OSError, ssl.SSLError)):
                        await asyncio.to_thread(self.device, legacy, self.get(legacy), address=address)

if __name__ == '__main__':
    unittest.main()
