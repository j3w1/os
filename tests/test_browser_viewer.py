"""`omctl host browser viewer` (om_browser_viewer), mocked: a fake tailscale program that keeps its serve
configuration in a JSON file in the test folder, a fake systemctl that keeps the units' states, the settings
file, the certificate store and the record in that folder too, and certificates from a throwaway CA made at run time.
No real tailscale, systemctl, ssh, gateway or DNS is reached.

What must hold: status reports our mapping, the certificate domains and the settings; enable refuses without
tailnet HTTPS certificates and when anything else uses our port, fills the owner login from the machine's own
Tailscale user, runs exactly one `tailscale serve --bg --https=PORT unix:SOCKET` and verifies the result;
disable removes only our mapping; no other mapping ever changes, and Funnel, reset or clear are never run.

With a private name (PES #147): enable gets both certificates, then starts and proves the terminator, and only then
switches the port to `--tcp=PORT --proxy-protocol=2 tcp://127.0.0.1:443`, writes the settings and schedules renewal;
a failed certificate changes nothing else, and a failed switch puts the earlier mapping back; disable removes either
form and stops the units; renew orders through ce-edge only when due or forced, and never twice for one renewal;
status shows the mode, both origins, the certificates, the units and the name's public DNS; the call to ce-edge has a
fixed argv in its own confinement, only the request on stdin, and bounded output and time.
"""
import contextlib
import json
import os
import pathlib
import re
import shutil
import socket
import ssl
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path)
import om_browser_certs as certs
import om_browser_viewer as V
import om_core
from om_browser_ui import settings as ui_settings
from omctl.model import Refused

HOST = f'{om_core.DEV_HOST}.tail0000.ts.net'
LOGIN = om_core.TAILSCALE_LOGIN or f'{om_core.OWNER}@{om_core.DOMAIN}'
NAME = om_core.VIEWER_NAME
DNS_LABEL = NAME.removesuffix('.' + om_core.DOMAIN)
EDGE = om_core.EDGE_HOST or 'test-gateway'
DENIED = f'{om_core.OWNER}@{EDGE}: Permission denied (publickey).'
OTHER = {'TCP': {'8443': {'HTTPS': True}},
         'Web': {HOST + ':8443': {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:3000'}}}}}
FORWARD = {'TCPForward': '127.0.0.1:443', 'ProxyProtocol': 2}

FAKE = r'''#!PYTHON -IB
import json, os, shutil, sys
here = os.path.dirname(os.path.abspath(__file__))
state = json.load(open(os.path.join(here, 'state.json')))
with open(os.path.join(here, 'calls.log'), 'a') as log:
    log.write(json.dumps(sys.argv[1:]) + '\n')
with open(os.path.join(here, 'events.log'), 'a') as log:
    log.write('tailscale ' + ' '.join(sys.argv[1:]) + '\n')
args = sys.argv[1:]
def save():
    json.dump(state, open(os.path.join(here, 'state.json'), 'w'))
def fail(message):
    print('error: ' + message, file=sys.stderr); sys.exit(1)
host = state['status']['Self']['DNSName'].rstrip('.')
serve = state['serve']
if args[:1] == ['cert']:
    opts = dict(zip(args[1:-1:2], args[2:-1:2]))
    if set(opts) != {'--cert-file', '--key-file', '--min-validity'} or opts['--min-validity'] != '720h' \
            or args[-1] != host:
        print('unexpected arguments: ' + ' '.join(args), file=sys.stderr); sys.exit(2)
    cert = state.get('cert')
    if not isinstance(cert, dict):
        fail('getting cert: ' + str(cert or 'no certificate for ' + host))
    shutil.copy(cert['chain'], opts['--cert-file']); shutil.copy(cert['key'], opts['--key-file'])
    print('Wrote public cert to ' + opts['--cert-file']); sys.exit(0)
mode = state.get('mode', '')
if args[:2] == ['serve', '--bg'] and len(args) == 4 and args[2].startswith('--https=') and args[3].startswith('unix:'):
    port = args[2].split('=', 1)[1]
    if (serve.get('TCP') or {}).get(port, {}).get('TCPForward'):
        fail('cannot serve web; already serving TCP')
    if mode == 'fail':
        fail('something went wrong')
    if mode != 'noop':
        serve.setdefault('TCP', {})[port] = {'HTTPS': True}
        web = serve.setdefault('Web', {}).setdefault(host + ':' + port, {'Handlers': {}})
        web['Handlers']['/'] = {'Proxy': args[3]}
    if mode == 'funnel':
        serve.setdefault('AllowFunnel', {})[host + ':' + port] = True
    if mode == 'touch-other':
        serve['Web'][host + ':8443']['Handlers']['/'] = {'Proxy': 'http://127.0.0.1:9999'}
    save()
    print('Available within your tailnet: https://' + host + '/'); sys.exit(0)
if args[:2] == ['serve', '--bg'] and len(args) == 5 and args[2].startswith('--tcp=') and args[3] == '--proxy-protocol=2' \
        and args[4].startswith('tcp://'):
    port = args[2].split('=', 1)[1]
    if (serve.get('TCP') or {}).get(port, {}).get('HTTPS') or host + ':' + port in (serve.get('Web') or {}):
        fail('cannot serve TCP; already serving web on ' + port + ' for ' + host)
    tmode = state.get('tcp_mode', '')
    if tmode == 'fail':
        fail('something went wrong')
    if tmode != 'noop':
        serve.setdefault('TCP', {})[port] = {'TCPForward': args[4][len('tcp://'):], 'ProxyProtocol': 2}
    if tmode == 'funnel':
        serve.setdefault('AllowFunnel', {})[host + ':' + port] = True
    if tmode == 'touch-other':
        serve['Web'][host + ':8443']['Handlers']['/'] = {'Proxy': 'http://127.0.0.1:9999'}
    save()
    print('Forwarding TCP port ' + port); sys.exit(0)
if args[:1] == ['serve'] and args[-1] == 'off' and len(args) == 4 and args[2] == '--set-path=/':
    port = args[1].split('=', 1)[1]
    if (serve.get('TCP') or {}).get(port, {}).get('TCPForward'):
        fail('failed to remove web serve: cannot remove web handler; currently serving TCP')
    web = serve.get('Web', {}).get(host + ':' + port)
    if not web or '/' not in web['Handlers']:
        print('error: handler does not exist', file=sys.stderr); sys.exit(1)
    if mode != 'noop':
        del web['Handlers']['/']
        if not web['Handlers']:
            del serve['Web'][host + ':' + port]
            del serve['TCP'][port]
    save()
    if state.get('off_error'):
        fail('off applied, but its CLI response failed')
    sys.exit(0)
if args[:1] == ['serve'] and len(args) == 3 and args[1].startswith('--tcp=') and args[2] == 'off':
    port = args[1].split('=', 1)[1]
    tcp = (serve.get('TCP') or {}).get(port)
    if not tcp:
        fail('failed to remove TCP serve: serve config does not exist')
    if tcp.get('HTTPS') or tcp.get('HTTP'):
        fail('failed to remove TCP serve: unable to remove; serving web, not TCP forwarding on serve port ' + port)
    if state.get('tcp_off_mode') != 'noop':
        del serve['TCP'][port]
    save()
    if state.get('tcp_off_error'):
        fail('off applied, but its CLI response failed')
    sys.exit(0)
print('unexpected arguments: ' + ' '.join(args), file=sys.stderr)
sys.exit(2)
'''

def openssl(*args):
    subprocess.run(['openssl', *map(str, args)], check=True, capture_output=True)


class PKI:
    """A throwaway CA and the certificates it signs, made in a test folder at run time and never committed."""

    def __init__(self, folder, *, template=None):
        self.dir = pathlib.Path(folder)
        self.count = template.count if template else 0
        self.key, self.ca = self.dir / 'ca.key', self.dir / 'ca.crt'
        if template:
            # Signing adds files and advances the serial: each test owns both its files and counter.
            shutil.copytree(template.dir, self.dir)
        else:
            self.dir.mkdir(parents=True, exist_ok=True)
            openssl('req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256', '-nodes', '-keyout', self.key,
                    '-out', self.ca, '-days', '3650', '-subj', '/CN=CE test CA', '-addext',
                    'basicConstraints=critical,CA:TRUE', '-addext', 'keyUsage=critical,keyCertSign,cRLSign')

    def sign(self, csr, days=90) -> str:
        """A leaf for the request, then the CA: the chain as a CA would send it."""
        self.count += 1
        leaf = self.dir / ('leaf-%d.crt' % self.count)
        openssl('x509', '-req', '-in', csr, '-CA', self.ca, '-CAkey', self.key, '-set_serial', 1000 + self.count,
                '-days', days, '-copy_extensions', 'copy', '-out', leaf)
        return leaf.read_text() + self.ca.read_text()

    def pair(self, name, days=90) -> tuple:
        self.count += 1
        key, csr, chain = (self.dir / ('%s-%d.%s' % (name, self.count, ext)) for ext in ('key', 'csr', 'pem'))
        openssl('req', '-new', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256', '-nodes', '-keyout', key,
                '-out', csr, '-subj', '/', '-addext', 'subjectAltName=DNS:' + name)
        chain.write_text(self.sign(csr, days))
        return chain, key


#: This machine's own tailnet addresses in the fake status, and what enable records from them (with loopback).
SELF_IPS = ['100.64.0.33', 'fd7a:115c:a1e0::7']
OWN = SELF_IPS + ['127.0.0.1', '::1']
#: The kit's other machine on this tailnet, and the owner's phone, which is never refused.
EDGE_IPS = ['100.64.0.50', '2001:db8::50']
PHONE = '100.64.0.52'
PEERS = {EDGE: EDGE_IPS}
UNITS = ('om-browser-tls.socket', 'om-browser-tls.service', 'om-browser-tls-renew.timer', 'om-browser-tls-renew.service')
EDGE_SIGN = V.edge_sign
CSR = b'-----BEGIN CERTIFICATE REQUEST-----\nAAAA\n-----END CERTIFICATE REQUEST-----\n'
CHAIN = '-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n'
UNKNOWN = 'Signing outcome unknown. The daily renewal tries again. Check the gateway before using --force.'


def setUpModule():
    # Both modules capture gateway peer lists on import. Compute those values by executing
    # isolated copies of the production modules under the gateway fixture, then patch the
    # live module attributes reversibly so shared class identities like ui_settings.Source
    # stay intact for other test modules in the same process without hardcoding peer lists.
    import importlib.util

    gateway = dict(om_core._DEPLOY['gateway'], enabled=True, host=EDGE, lan=om_core.EDGE_LAN or '192.0.2.21')
    deploy = dict(om_core._DEPLOY, gateway=gateway)
    hosts = dict(om_core.HOSTS, edge=EDGE)
    unittest.enterModuleContext(patch.object(om_core, '_DEPLOY', deploy))
    unittest.enterModuleContext(patch.object(om_core, 'EDGE_HOST', EDGE))
    unittest.enterModuleContext(patch.object(om_core, 'EDGE_LAN', gateway['lan']))
    unittest.enterModuleContext(patch.object(om_core, 'HOSTS', hosts))

    settings_spec = importlib.util.spec_from_file_location('_om_browser_ui_settings_isolated', ui_settings.__file__)
    iso_settings = importlib.util.module_from_spec(settings_spec)
    settings_spec.loader.exec_module(iso_settings)

    viewer_spec = importlib.util.spec_from_file_location('_om_browser_viewer_isolated', V.__file__)
    iso_viewer = importlib.util.module_from_spec(viewer_spec)
    with patch.dict(sys.modules, {'om_browser_ui.settings': iso_settings}), \
            patch.object(sys.modules['om_browser_ui'], 'settings', iso_settings):
        viewer_spec.loader.exec_module(iso_viewer)

    unittest.enterModuleContext(patch.object(ui_settings, '_DEPLOY', iso_settings._DEPLOY))
    unittest.enterModuleContext(patch.object(ui_settings, 'GATEWAY_ENABLED', iso_settings.GATEWAY_ENABLED))
    unittest.enterModuleContext(patch.object(ui_settings, 'EDGE_HOST', iso_settings.EDGE_HOST))
    unittest.enterModuleContext(patch.object(ui_settings, 'HOSTS', iso_settings.HOSTS))
    unittest.enterModuleContext(patch.object(ui_settings, 'KIT_PEERS', iso_settings.KIT_PEERS))
    unittest.enterModuleContext(patch.object(ui_settings, 'KIT_MACHINES', iso_settings.KIT_MACHINES))
    unittest.enterModuleContext(patch.object(V, 'PEERS', iso_viewer.PEERS))


def signing_request(csr):
    return {'api_version': 'ce-edge/v1', 'op': 'cert.sign',
            'params': {'hostname': NAME, 'csr': csr.decode('ascii')}, 'check': False}


def signing_reply(chain, hostname=NAME):
    return json.dumps({'api_version': 'ce-edge/v1', 'ok': True,
                       'result': {'hostname': hostname, 'chain': chain}}).encode()


def status_doc(cert_domains=(HOST,), login=LOGIN, user=True, ips=SELF_IPS, edge=EDGE_IPS):
    peers = {'nodekey:phone': {'HostName': "Owner's phone", 'DNSName': 'owners-phone.tail0000.ts.net.', 'UserID': 42,
                               'TailscaleIPs': [PHONE]}}
    if edge:
        peers['nodekey:edge'] = {'HostName': EDGE, 'DNSName': f'{EDGE}.tail0000.ts.net.', 'UserID': 42,
                                 'TailscaleIPs': list(edge)}
    doc = {'Self': {'DNSName': HOST + '.', 'UserID': 42, 'TailscaleIPs': list(ips)},
           'User': {'42': {'LoginName': login, 'DisplayName': 'Owner'}} if user else {},
           'CertDomains': list(cert_domains) or None, 'MagicDNSSuffix': 'tail0000.ts.net', 'Peer': peers}
    return doc


def dig(server, name, rtype, status='NOERROR', values=(), exit_code=0):
    """What om_network.query answers, for a fake resolver."""
    return {'status': status, 'answer': [name + '. 300 IN ' + rtype + ' ' + v for v in values], 'authority': [],
            'server': server, 'name': name, 'type': rtype, 'exit_code': exit_code,
            'healthy': exit_code == 0 and status == 'NOERROR' and bool(values)}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix='om-viewer-'))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.bin = self.tmp / 'bin'
        self.bin.mkdir()
        fake = self.bin / 'tailscale'
        fake.write_text(FAKE.replace('PYTHON', sys.executable))
        fake.chmod(0o755)
        self.unit_states, self.systemctl_down = {}, False
        self.units({unit: {'enabled': False, 'active': False} for unit in UNITS})
        self.settings = self.tmp / 'etc' / 'browser-ui.json'
        self.settings.parent.mkdir()
        self.store = self.tmp / 'store'
        (self.tmp / 'work').mkdir()
        self.state(status_doc(), {})
        self.hosts = []
        self.dns = {}
        self.patch(V, 'TAILSCALE', str(fake))
        real_capture = V.capture

        def capture(args, timeout=20, *, stdin=None):
            if args[:1] == [V.SYSTEMCTL]:
                return self.systemctl(args[1:])
            if args[:1] == [str(fake)]:
                reply = self.tailscale_read(args[1:])
                if reply is not None:
                    return reply
            return real_capture(args, timeout, stdin=stdin)

        self.patch(V, 'capture', capture)
        self.patch(ui_settings, 'PATH', self.settings)
        self.patch(ui_settings, 'OWNER_UID', os.getuid())
        self.patch(certs, 'OWNER_UID', os.getuid())
        self.patch(V, 'STORE', self.store)
        self.patch(V, 'WORK', self.tmp / 'work')
        self.patch(V, 'RECORD', self.tmp / 'var' / 'browser-viewer-tls.json')
        self.patch(V, 'LOCK', str(self.tmp / 'viewer.lock'))
        self.patch(V, 'require_host', lambda name, root=True: self.hosts.append((name, root)))
        self.patch(V, 'query', self.fake_query)
        self.patch(V, 'edge_sign', self.no_call('ce-edge'))
        self.patch(V, 'prove_terminator', self.no_call('the terminator'))

    def patch(self, target, name, value):
        patcher = patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def no_call(self, what):
        def refuse(*args, **kwargs):
            raise AssertionError(what + ' must not be reached here')
        return refuse

    def fake_query(self, server, name, rtype):
        """Public DNS: by default the name answers this machine's tailnet IPv4 and has no AAAA."""
        spec = self.dns.get((server, rtype), ('NOERROR', [SELF_IPS[0]] if rtype == 'A' else []))
        if spec == 'fail':
            return dig(server, name, rtype, 'NO_RESPONSE', exit_code=9)
        return dig(server, name, rtype, spec[0], spec[1])

    def state(self, status=None, serve=None, mode=None, prefs=None, **extra):
        path = self.bin / 'state.json'
        doc = json.loads(path.read_text()) if path.exists() else {}
        if prefs is not None:
            doc['prefs'] = prefs
        if status is not None:
            doc['status'] = status
        if serve is not None:
            doc['serve'] = serve
        if mode is not None:
            doc['mode'] = mode
        doc.update(extra)
        path.write_text(json.dumps(doc))
        return doc

    def units(self, changes=None):
        self.unit_states.update(json.loads(json.dumps(changes or {})))
        return json.loads(json.dumps(self.unit_states))

    def systemctl(self, args):
        """systemctl, faked in this process (it is asked often): the units' states in self.unit_states, every change
        logged as an event. A unit not in it is not installed."""
        units = self.unit_states
        if self.systemctl_down:
            return 1, 'Failed to connect to bus: No such file or directory'
        if args[:1] == ['show'] and len(args) == 3 and args[2] == '--property=LoadState,UnitFileState,ActiveState,Result':
            u = units.get(args[1])
            if u is None:
                return 0, 'LoadState=not-found\nUnitFileState=\nActiveState=inactive\nResult=success'
            return 0, ('LoadState=loaded\nUnitFileState=' + ('enabled' if u['enabled'] else 'disabled') + '\nActiveState='
                       + ('active' if u['active'] else 'inactive') + '\nResult=' + u.get('result', 'success'))
        self.event('systemctl ' + ' '.join(args))
        if len(args) == 3 and args[:2] in (['enable', '--now'], ['disable', '--now']):
            u = units.get(args[2])
            if u is None or args[2] in units.get('_fail', []):
                return 1, 'Failed to ' + args[0] + ' unit: Unit file ' + args[2] + ' does not exist.'
            u['enabled'] = u['active'] = args[0] == 'enable'
            return 0, ''
        if len(args) == 2 and args[0] == 'stop' and args[1] in units:
            units[args[1]]['active'] = False
            return 0, ''
        raise AssertionError('unexpected systemctl arguments: ' + ' '.join(args))

    def tailscale_read(self, args):
        fields = {('status', '--json'): 'status', ('serve', 'status', '--json'): 'serve',
                  ('debug', 'prefs'): 'prefs'}
        field = fields.get(tuple(args))
        if field is None:
            return None  # Mutations and certificate requests still go through the executable fixture.
        state = json.loads((self.bin / 'state.json').read_text())
        with (self.bin / 'calls.log').open('a') as log:
            log.write(json.dumps(args) + '\n')
        self.event('tailscale ' + ' '.join(args))
        if field == 'prefs':
            if state.get('prefs') == 'fail':
                return 1, 'failed to connect to local tailscaled'
            return 0, json.dumps(state.get('prefs', {
                'ControlURL': 'https://controlplane.tailscale.com', 'WantRunning': True,
                'Config': {'PrivateNodeKey': 'privkey:' + '0' * 64},
            }))
        return 0, json.dumps(state[field])

    def serve(self):
        return json.loads((self.bin / 'state.json').read_text())['serve']

    def calls(self):
        path = self.bin / 'calls.log'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def writes(self):
        return [c for c in self.calls() if c[:1] == ['serve'] and c != ['serve', 'status', '--json']]

    def event(self, text):
        with open(self.bin / 'events.log', 'a') as log:
            log.write(text + '\n')

    def events(self, start=0):
        """What changed or was asked of the outside, in order: reads (status, show) left out."""
        path = self.bin / 'events.log'
        lines = path.read_text().splitlines()[start:] if path.exists() else []
        return [line for line in lines if not line.startswith(('tailscale status', 'tailscale serve status',
                                                               'tailscale debug', 'systemctl show'))]

    def mark(self):
        path = self.bin / 'events.log'
        return len(path.read_text().splitlines()) if path.exists() else 0

    def run_main(self, *argv):
        out = StringIO()
        with redirect_stdout(out):
            code = V.main(list(argv))
        return code, out.getvalue()

    def ours(self, port=443):
        return {'Proxy': 'unix:/run/om-browser-api/ui.sock'} == \
            self.serve().get('Web', {}).get(HOST + ':' + str(port), {}).get('Handlers', {}).get('/')

    def forwarding(self, port=443):
        return self.serve().get('TCP', {}).get(str(port)) == FORWARD and HOST + ':' + str(port) not in \
            self.serve().get('Web', {})


class ViewerTests(Base):
    # ----- status -----

    def test_status_reports_mapping_certificates_and_settings(self):
        self.state(status_doc(cert_domains=()))
        code, out = self.run_main('status', '--json')
        m = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(m['node'], {'host': HOST, 'login': LOGIN, 'cert_domains': [], 'https': False,
                                     'addresses': SELF_IPS, 'peers': PEERS})
        self.assertEqual(m['mapping'], {'target': V.TARGET, 'forward': '127.0.0.1:443', 'ports': [], 'enabled': False,
                                        'form': None, 'forms': {}})
        self.assertEqual((m['mode'], m['names'], m['origins'], m['dns']), ('serve', [], ['https://' + HOST], None))
        self.assertEqual((m['settings_state'], m['port'], m['origin']), ('absent', 443, 'https://' + HOST))
        code, out = self.run_main('status')
        self.assertIn('not enabled for this tailnet', out)
        self.assertEqual(self.writes(), [])

    def test_status_flags_a_tailscale_operator_and_reads_nothing_else_of_the_prefs(self):
        """DELTA2B-5: an operator user may change Tailscale Serve, so any process running as it could forward raw
        connections to the UI's socket with a forged owner identity. Status shows the operator (none here) and flags
        one, or a failure to read it; nothing else of `tailscale debug prefs` reaches its output."""
        code, out = self.run_main('status')
        self.assertIn('  Tailscale operator none\n', out)
        self.assertNotIn('operator user', out)
        self.assertIn(['debug', 'prefs'], self.calls())
        self.state(prefs={'OperatorUser': om_core.OWNER, 'ControlURL': 'https://S3NT1NEL.example',
                          'Config': {'PrivateNodeKey': 'privkey:S3NT1NEL'}})
        code, out = self.run_main('status')
        self.assertIn(f'  Tailscale operator {om_core.OWNER}\n', out)
        self.assertIn(f'  ! Tailscale names an operator user ({om_core.OWNER}): any process running as it can change Tailscale '
                      'Serve and forward raw connections to the UI with a forged owner identity; run sudo tailscale '
                      'set --operator= to remove it', out)
        doc = json.loads(self.run_main('status', '--json')[1])
        self.assertEqual(doc['operator'], om_core.OWNER)
        self.assertNotIn('S3NT1NEL', out + json.dumps(doc))
        self.state(prefs='fail')
        code, out = self.run_main('status')
        self.assertIn('  Tailscale operator could not be read\n', out)
        self.assertIn("  ! Tailscale's operator setting could not be read (tailscale debug prefs): make sure it names "
                      'no user', out)

    def test_status_needs_attention_when_the_mapping_has_no_usable_settings(self):
        self.state(serve={'TCP': {'443': {'HTTPS': True}},
                          'Web': {HOST + ':443': {'Handlers': {'/': {'Proxy': V.TARGET}}}}})
        code, out = self.run_main('status')
        self.assertEqual(code, 1)
        self.assertIn('refuses every request without valid settings', out)

    # ----- enable -----

    def test_enable_without_https_certificates_refuses_and_changes_nothing(self):
        self.state(status_doc(cert_domains=()))
        for argv in (('enable',), ('enable', 'apply')):
            with self.subTest(argv=argv), self.assertRaisesRegex(Refused, 'HTTPS Certificates'):
                self.run_main(*argv)
        self.assertEqual(self.writes(), [])
        self.assertFalse(self.settings.exists())

    def test_the_enable_plan_changes_nothing(self):
        code, out = self.run_main('enable')
        self.assertEqual(code, 0)
        self.assertIn('serve --bg --https=443 unix:/run/om-browser-api/ui.sock', out)
        self.assertIn('owner_login ' + LOGIN, out)
        self.assertEqual(self.writes(), [])
        self.assertFalse(self.settings.exists())
        self.assertEqual(self.hosts, [])

    def test_enable_writes_the_settings_maps_and_verifies(self):
        self.state(serve=json.loads(json.dumps(OTHER)))
        code, out = self.run_main('enable', 'apply')
        self.assertEqual(code, 0)
        self.assertEqual(self.hosts, [(om_core.DEV_HOST, True)])
        self.assertEqual(self.writes(), [['serve', '--bg', '--https=443', 'unix:/run/om-browser-api/ui.sock']])
        self.assertTrue(self.ours())
        self.assertEqual(self.serve()['Web'][HOST + ':8443'], OTHER['Web'][HOST + ':8443'])
        self.assertEqual(self.serve()['TCP']['8443'], {'HTTPS': True})
        doc = json.loads(self.settings.read_text())
        self.assertEqual(doc, {'schema_version': 1, 'owner_login': LOGIN, 'origin': 'https://' + HOST, 'port': 443,
                               'frame_ancestors': [], 'self_addresses': OWN, 'refused_peers': PEERS})
        self.assertEqual(stat.S_IMODE(self.settings.stat().st_mode), 0o644)
        self.assertIn('✓ The private viewer is on: https://' + HOST + '/browser (only ' + LOGIN + ', on the tailnet).', out)
        flat = json.dumps(self.calls())
        for word in ('funnel', 'reset', 'clear', '--yes', 'set-config'):
            self.assertNotIn(word, flat)

    def test_enable_records_this_machines_own_addresses_and_status_shows_them(self):
        """FINALB-4: the UI refuses a request Serve forwards from this machine itself (Serve names the owner for it), so
        enable records this machine's tailnet addresses and loopback, status shows them, and says when the machine has
        one the settings do not hold."""
        self.run_main('enable', 'apply')
        self.assertEqual(json.loads(self.settings.read_text())['self_addresses'], OWN)
        code, out = self.run_main('status')
        self.assertEqual(code, 0, out)
        self.assertIn('Own addresses      ' + ', '.join(OWN) + ' (requests from this machine itself are refused)', out)
        self.state(status_doc(ips=SELF_IPS + ['100.64.0.34']))
        code, out = self.run_main('status')
        self.assertEqual(code, 1)
        self.assertIn("this machine's own address 100.64.0.34 not recorded", out)
        self.run_main('enable', 'apply')
        self.assertEqual(json.loads(self.settings.read_text())['self_addresses'], OWN + ['100.64.0.34'])
        self.assertEqual(self.run_main('status')[0], 0)

    def test_enable_records_the_kits_other_machines_and_never_the_owners_other_devices(self):
        """Enable records ce-edge's addresses beside this machine's, so SSH to edge grants no viewer access."""
        self.assertEqual(V.PEERS, (EDGE,))
        self.assertEqual(ui_settings.KIT_MACHINES, tuple(om_core.HOSTS.values()), 'whois refuses every kit machine')
        self.assertEqual(ui_settings.KIT_PEERS, tuple(h for h in om_core.HOSTS.values() if h != om_core.DEV_HOST),
                         "the UI's own copy of the kit's other machines is om_core's")
        code, out = self.run_main('enable', 'apply')
        self.assertEqual(code, 0)
        doc = json.loads(self.settings.read_text())
        self.assertEqual(doc['refused_peers'], PEERS)
        self.assertNotIn(PHONE, json.dumps(doc))
        self.assertIn(f'refused_peers {EDGE} + ' + ', '.join(EDGE_IPS), out)
        code, out = self.run_main('status')
        self.assertEqual(code, 0, out)
        self.assertIn(f'Refused peers      {EDGE} ' + ', '.join(EDGE_IPS)
                      + " (the kit's other machines, refused too)", out)

    def test_a_new_address_of_om_edge_needs_enable_and_an_earlier_one_stays_refused(self):
        self.run_main('enable', 'apply')
        self.state(status_doc(edge=['100.64.0.51']))
        code, out = self.run_main('status')
        self.assertEqual(code, 1)
        self.assertIn(f'{EDGE} has address(es) 100.64.0.51 not recorded', out)
        self.run_main('enable', 'apply')
        self.assertEqual(json.loads(self.settings.read_text())['refused_peers'][EDGE],
                         EDGE_IPS + ['100.64.0.51'])
        self.assertEqual(self.run_main('status')[0], 0)

    def test_settings_of_an_earlier_enable_say_plainly_that_the_ui_refuses_everything_and_enable_adds_the_peers(self):
        """An earlier enable wrote no refused_peers: the UI refuses every request with such a file (it is not valid
        settings for it); status says so in plain words, and enable adds them, keeping the owner's choices."""
        self.run_main('enable', 'apply')
        earlier = {k: v for k, v in json.loads(self.settings.read_text()).items() if k != 'refused_peers'}
        earlier['frame_ancestors'] = ['https://meta.tail0000.ts.net']
        self.settings.write_text(json.dumps(earlier))
        with self.assertRaises(ui_settings.Invalid):
            ui_settings.read()
        code, out = self.run_main('status')
        self.assertEqual(code, 1)
        self.assertIn('(earlier)', out)
        self.assertIn("the settings were written by an earlier enable and do not name the kit's other machines "
                      '(refused_peers): the UI refuses every request until you run ' + V.ENABLE, out)
        code, out = self.run_main('enable', 'apply')
        self.assertEqual(code, 0)
        doc = ui_settings.read()
        self.assertEqual((doc['refused_peers'], doc['frame_ancestors']), (PEERS, ['https://meta.tail0000.ts.net']))
        self.assertEqual(self.run_main('status')[0], 0)

    def test_enable_refuses_more_than_16_recorded_addresses(self):
        self.run_main('enable', 'apply')
        doc = json.loads(self.settings.read_text())
        full = dict(doc, self_addresses=['100.64.1.%d' % i for i in range(1, 17)])
        self.settings.write_text(json.dumps(full))
        with self.assertRaisesRegex(Refused, 'more than 16 addresses'):
            self.run_main('enable', 'apply')
        self.assertEqual(json.loads(self.settings.read_text()), full)

    def test_enable_without_this_machines_addresses_is_refused_and_changes_nothing(self):
        self.state(status_doc(ips=[]))
        with self.assertRaisesRegex(Refused, 'names no address of this machine'):
            self.run_main('enable', 'apply')
        self.assertEqual(self.writes(), [])
        self.assertFalse(self.settings.exists())

    def test_enable_twice_changes_nothing_the_second_time(self):
        self.run_main('enable', 'apply')
        before = (self.settings.read_text(), self.serve(), len(self.writes()))
        code, _ = self.run_main('enable', 'apply')
        self.assertEqual(code, 0)
        self.assertEqual((self.settings.read_text(), self.serve(), len(self.writes())), before)

    def test_the_owner_s_own_settings_are_kept(self):
        self.settings.write_text(json.dumps({'schema_version': 1, 'owner_login': 'chosen@other.test', 'origin': None,
                                             'port': 8444, 'frame_ancestors': ['https://meta.tail0000.ts.net'],
                                             'self_addresses': ['100.64.0.47'], 'refused_peers': {}}))
        os.chmod(self.settings, 0o644)
        self.run_main('enable', 'apply')
        doc = json.loads(self.settings.read_text())
        self.assertEqual((doc['owner_login'], doc['port'], doc['origin'], doc['frame_ancestors'], doc['self_addresses']),
                         ('chosen@other.test', 8444, 'https://' + HOST + ':8444', ['https://meta.tail0000.ts.net'],
                          ['100.64.0.47'] + OWN), 'an address the owner added stays; this machine\'s are added')
        self.assertEqual(self.writes(), [['serve', '--bg', '--https=8444', 'unix:/run/om-browser-api/ui.sock']])

    def test_a_port_changed_after_the_first_enable_moves_the_viewer_on_the_next_enable(self):
        """BROWSER-UI.md: another port works the same way. The owner edits only `port` after the first enable
        (REL-10): status says where the viewer is still served, and enable moves it there."""
        self.run_main('enable', 'apply')
        doc = json.loads(self.settings.read_text())
        self.settings.write_text(json.dumps(dict(doc, port=8443)))
        code, out = self.run_main('status')
        self.assertEqual(code, 1)
        self.assertIn('the settings say port 8443, but the viewer is still served at https://' + HOST + ': run ' + V.ENABLE, out)
        self.assertNotIn('not usable', out)
        code, out = self.run_main('enable', 'apply')
        self.assertEqual(code, 0)
        self.assertEqual(self.writes()[-1], ['serve', '--bg', '--https=8443', 'unix:/run/om-browser-api/ui.sock'])
        self.assertTrue(self.ours(8443))
        self.assertEqual(json.loads(self.settings.read_text())['origin'], 'https://' + HOST + ':8443')
        self.assertIn('The earlier mapping on port 443 still leads to the viewer', out)
        self.run_main('disable', 'apply')
        self.assertFalse(self.ours(443) or self.ours(8443))
        self.run_main('enable', 'apply')
        self.assertEqual((self.ours(443), self.ours(8443)), (False, True))

    def test_a_failed_enable_leaves_the_settings_where_the_ui_answers(self):
        """DELTAB-6: enable writes the settings only once the new mapping is verified. A failed serve on a new port
        leaves origin on the port whose mapping still leads to the viewer, so the UI keeps answering there; a failed
        first enable writes no settings."""
        self.state(serve=json.loads(json.dumps(OTHER)))
        self.run_main('enable', 'apply')
        mapped = json.loads(json.dumps(self.serve()))
        moved = dict(json.loads(self.settings.read_text()), port=8444)
        for mode in ('fail', 'noop', 'funnel', 'touch-other'):
            with self.subTest(mode=mode):
                self.settings.write_text(json.dumps(moved))
                self.state(serve=json.loads(json.dumps(mapped)), mode=mode)
                with self.assertRaises(ValueError):
                    self.run_main('enable', 'apply')
                self.assertEqual(json.loads(self.settings.read_text()), moved)
                self.assertEqual(ui_settings.read()['origin'], 'https://' + HOST)
                self.assertTrue(self.ours(443), 'the earlier mapping still leads to the viewer')
        self.settings.unlink()
        for mode in ('fail', 'noop', 'funnel', 'touch-other'):
            with self.subTest(first=mode):
                self.state(serve=json.loads(json.dumps(OTHER)), mode=mode)
                with self.assertRaises(ValueError):
                    self.run_main('enable', 'apply')
                self.assertFalse(self.settings.exists())
        self.state(serve=json.loads(json.dumps(OTHER)), mode='')
        code, out = self.run_main('enable', 'apply')
        self.assertEqual((code, json.loads(self.settings.read_text())['origin']), (0, 'https://' + HOST))

    def test_a_settings_path_that_stops_being_a_file_while_enabling_is_never_written_through(self):
        """DELTAB-6 review: the write comes after the mapping, so a settings path replaced meanwhile (here by a link)
        is an error that says the mapping is on; the link and its target are left alone."""
        target = self.tmp / 'elsewhere.json'
        real = V.run_tailscale

        def serve_then_swap(args):
            real(args)
            self.settings.symlink_to(target)
        with patch.object(V, 'run_tailscale', side_effect=serve_then_swap):
            with self.assertRaisesRegex(ValueError, 'the mapping is on, the settings were not written'):
                self.run_main('enable', 'apply')
        self.assertTrue(self.ours())
        self.assertTrue(self.settings.is_symlink())
        self.assertFalse(target.exists())

    def test_the_enable_plan_names_the_settings_write_after_the_verification(self):
        code, out = self.run_main('enable')
        lines = out.split('Would:')[1].splitlines()
        self.assertEqual([i for i, line in enumerate(lines) if 'serve --bg' in line or 'verify' in line
                          or 'write ' + str(self.settings) in line], [1, 2, 3])

    def test_status_during_a_port_move_counts_the_earlier_mapping_as_the_viewers(self):
        """DELTAB-14: until enable moves it, the viewer's own mapping on the earlier port is its mapping, never "another
        mapping this command never changes"."""
        self.run_main('enable', 'apply')
        self.settings.write_text(json.dumps(dict(json.loads(self.settings.read_text()), port=8444)))
        code, out = self.run_main('status')
        self.assertIn('Mapping            on: https://' + HOST + ' → ' + V.TARGET + ' (not yet on port 8444)', out)
        self.assertIn('Other mappings     none', out)
        self.assertEqual(json.loads(self.run_main('status', '--json')[1])['other_mappings'], {})
        serve = self.serve()
        serve['TCP'].update(OTHER['TCP'])
        serve['Web'].update(OTHER['Web'])
        self.state(serve=serve)
        self.assertIn('Other mappings     present, never changed by this command', self.run_main('status')[1])
        self.assertEqual(json.loads(self.run_main('status', '--json')[1])['other_mappings'], OTHER)

    def test_a_port_used_by_anything_else_is_refused(self):
        cases = {
            'another root': {'TCP': {'443': {'HTTPS': True}},
                             'Web': {HOST + ':443': {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:8080'}}}}},
            'another path': {'TCP': {'443': {'HTTPS': True}},
                             'Web': {HOST + ':443': {'Handlers': {'/grafana': {'Proxy': 'http://127.0.0.1:3000'}}}}},
            'tcp forward': {'TCP': {'443': {'TCPForward': '127.0.0.1:22'}}},
            'funnel': {'TCP': {'443': {'HTTPS': True}}, 'AllowFunnel': {HOST + ':443': True},
                       'Web': {HOST + ':443': {'Handlers': {'/x': {'Proxy': 'http://127.0.0.1:1'}}}}},
        }
        for name, serve in cases.items():
            with self.subTest(name):
                self.state(serve=serve)
                with self.assertRaisesRegex(Refused, 'never changes another mapping'):
                    self.run_main('enable', 'apply')
                self.assertEqual(self.serve(), serve)
        self.assertEqual(self.writes(), [])
        self.assertFalse(self.settings.exists())

    def test_a_machine_without_a_user_login_needs_the_owner_to_name_one(self):
        self.state(status_doc(user=False))
        with self.assertRaisesRegex(Refused, 'owner_login'):
            self.run_main('enable', 'apply')
        self.assertEqual(self.writes(), [])

    def test_unusable_settings_are_never_overwritten(self):
        self.settings.write_text('{"not": "settings"}')
        os.chmod(self.settings, 0o644)
        with self.assertRaisesRegex(Refused, 'not usable'):
            self.run_main('enable', 'apply')
        self.assertEqual(self.settings.read_text(), '{"not": "settings"}')
        self.assertEqual(self.writes(), [])

    def test_a_mapping_that_did_not_appear_or_turned_public_fails(self):
        for mode, message in (('noop', 'did not create the mapping'), ('funnel', 'Funnel is on'),
                              ('fail', 'failed: error: something went wrong'),
                              ('touch-other', 'another serve mapping changed')):
            with self.subTest(mode=mode):
                self.state(serve=json.loads(json.dumps(OTHER)), mode=mode)
                with self.assertRaisesRegex(ValueError, message):
                    self.run_main('enable', 'apply')

    # ----- disable -----

    def test_disable_removes_only_our_mapping(self):
        self.state(serve=json.loads(json.dumps(OTHER)))
        self.run_main('enable', 'apply')
        serve = self.serve()
        serve['Web'][HOST + ':443']['Handlers']['/later'] = {'Proxy': 'http://127.0.0.1:4000'}
        self.state(serve=serve)
        code, out = self.run_main('disable', 'apply')
        self.assertEqual(code, 0)
        self.assertFalse(self.ours())
        self.assertEqual(self.serve()['Web'][HOST + ':443']['Handlers'], {'/later': {'Proxy': 'http://127.0.0.1:4000'}})
        self.assertEqual(self.serve()['Web'][HOST + ':8443'], OTHER['Web'][HOST + ':8443'])
        self.assertEqual(self.writes()[-1], ['serve', '--https=443', '--set-path=/', 'off'])
        self.assertTrue(self.settings.exists())
        self.assertIn('kept', out)

    def test_disable_plan_and_absent_mapping_change_nothing(self):
        code, out = self.run_main('disable', 'apply')
        self.assertEqual(code, 0)
        self.assertIn('not mapped', out)
        self.run_main('enable', 'apply')
        count = len(self.writes())
        code, out = self.run_main('disable')
        self.assertIn('--set-path=/ off', out)
        self.assertEqual(len(self.writes()), count)
        self.assertTrue(self.ours())

    def test_disable_never_removes_a_root_mapping_that_is_not_ours(self):
        serve = {'TCP': {'443': {'HTTPS': True}},
                 'Web': {HOST + ':443': {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:8080'}}}}}
        self.state(serve=serve)
        code, out = self.run_main('disable', 'apply')
        self.assertIn('not mapped', out)
        self.assertEqual(self.serve(), serve)
        self.assertEqual(self.writes(), [])

    def test_a_disable_that_left_the_mapping_fails(self):
        self.run_main('enable', 'apply')
        self.state(mode='noop')
        with self.assertRaisesRegex(ValueError, 'still there'):
            self.run_main('disable', 'apply')

    # ----- the command line -----

    def test_argument_rules(self):
        with self.assertRaisesRegex(ValueError, 'takes no apply'):
            self.run_main('status', 'apply')
        with self.assertRaisesRegex(ValueError, '--json is for status'):
            self.run_main('enable', '--json')
        with self.assertRaises(SystemExit), redirect_stdout(StringIO()), patch('sys.stderr', StringIO()):
            V.main(['open'])


@unittest.skipIf(shutil.which('openssl') is None, 'openssl is not installed')
class NameBase(Base):
    """Name mode: certificates from a throwaway CA, ce-edge's signing and the terminator's proof as fakes."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = pathlib.Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls._pki_template = PKI(folder / 'pki')
        cls._tailnet_pair = tuple(path.name for path in cls._pki_template.pair(HOST))

    def setUp(self):
        super().setUp()
        self.pki = PKI(self.tmp / 'pki', template=self._pki_template)
        self.patch(V, 'CA_FILE', str(self.pki.ca))
        chain, key = (self.pki.dir / name for name in self._tailnet_pair)
        self.tailnet_cert = {'chain': str(chain), 'key': str(key)}
        self.state(cert=self.tailnet_cert)
        self.orders, self.sign_error, self.probe_error = [], None, None
        self.patch(V, 'edge_sign', self.sign)
        self.patch(V, 'prove_terminator', self.prove)

    def sign(self, csr):
        """Sign the requested certificate with the fixture CA and count orders."""
        self.event('edge-sign')
        self.orders.append('production')
        if self.sign_error:
            raise ValueError(self.sign_error)
        path = self.tmp / ('request-%d.csr' % len(self.orders))
        path.write_bytes(csr)
        return self.pki.sign(path)

    def prove(self, m):
        self.event('probe ' + ' '.join(m['origins']))
        if self.probe_error:
            raise ValueError(self.probe_error)
        return [origin + ': HTTP/1.1 403 Forbidden' for origin in m['origins']]

    def names(self, names=(NAME,)):
        """The owner's edit: the private name in the settings, or taken out."""
        doc = json.loads(self.settings.read_text())
        doc.pop('names', None)
        if names:
            doc['names'] = list(names)
        self.settings.write_text(json.dumps(doc))

    def serve_mode(self):
        self.state(serve=json.loads(json.dumps(OTHER)))
        self.assertEqual(self.run_main('enable', 'apply')[0], 0)

    def name_mode(self):
        self.serve_mode()
        self.names()
        code, out = self.run_main('enable', 'apply')
        self.assertEqual(code, 0, out)

    def current(self, label):
        return certs.current(label, root=self.store)

    def unit(self, name):
        return self.units()[name]

    def assertInOrder(self, events, expected):
        at = 0
        for prefix in expected:
            found = next((i for i in range(at, len(events)) if events[i].startswith(prefix)), None)
            self.assertIsNotNone(found, prefix + ' is not after event ' + str(at) + ' in ' + json.dumps(events, indent=1))
            at = found + 1

    def assertNoEvent(self, events, *prefixes):
        for event in events:
            self.assertFalse(event.startswith(prefixes), event)


class InstanceViewerTests(NameBase):
    def setUp(self):
        super().setUp()
        self.other = {'TCP': {'9443': {'HTTPS': True}}, 'Web': {
            HOST + ':9443': {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:3000'}}}}}
        self.state(serve=self.other)

    def prove(self, m):
        self.unit_states['om-browser-tls.service']['active'] = True
        return super().prove(m)

    def test_serve_plan_enable_and_disable_keep_unrelated_mapping(self):
        code, plan = self.run_main('enable')
        self.assertEqual(code, 0)
        self.assertIn('--https=443 unix:/run/om-browser-api/ui.sock', plan)
        self.assertFalse(self.writes())
        self.run_main('enable', 'apply')
        self.assertTrue(self.ours())
        self.run_main('disable', 'apply')
        self.assertEqual(self.serve(), self.other)
        self.assertFalse(any(word in ('funnel', 'reset', 'clear', 'set-config', 'set-raw')
                             for call in self.writes() for word in call))

    def test_name_mapping_activates_the_terminator_and_keeps_unrelated_mapping(self):
        self.run_main('enable', 'apply')
        self.names()
        code, plan = self.run_main('enable')
        self.assertEqual(code, 0)
        self.assertIn('--tcp=443 --proxy-protocol=2 tcp://127.0.0.1:443', plan)
        self.run_main('enable', 'apply')
        self.assertEqual(self.serve()['TCP']['443'], FORWARD)
        self.assertEqual(self.orders, ['production'])
        self.assertIn('systemctl enable --now om-browser-tls.socket', self.events())
        self.assertTrue(self.unit('om-browser-tls.service')['active'])
        self.assertTrue(self.unit('om-browser-tls-renew.timer')['active'])
        self.assertEqual(self.serve()['Web'][HOST + ':9443'], self.other['Web'][HOST + ':9443'])
        self.run_main('disable', 'apply')
        self.assertEqual(self.serve(), self.other)
        self.assertFalse(self.unit('om-browser-tls.socket')['active'])

    def test_preflight_refusals_precede_any_mapping_changes(self):
        for extra in (
            {'TCP': {'443': {'TCPForward': '127.0.0.1:9999'}}},
            {'TCP': {'443': {'HTTPS': True}}, 'Web': {HOST + ':443': {'Handlers': {
                '/other': {'Proxy': 'http://127.0.0.1:3000'}}}}},
            {'AllowFunnel': {HOST + ':443': True}}, {'Foreground': {'fixture': {}}}):
            with self.subTest(keys=list(extra)):
                self.state(serve=extra)
                before = list(self.writes())
                with self.assertRaises(Refused):
                    self.run_main('enable', 'apply')
                self.assertEqual(self.writes(), before)
                self.assertFalse(self.settings.exists())
        self.state(status=status_doc(cert_domains=()), serve={})
        with self.assertRaises(Refused):
            self.run_main('enable', 'apply')
        self.assertFalse(self.writes())

    def test_certificate_and_renewal_status_survive_an_unreadable_store(self):
        code, serve_out = self.run_main('enable', 'apply')
        self.assertEqual(code, 0, serve_out)
        self.assertIn('✓ The private viewer is on: https://' + HOST + '/browser (only ' + LOGIN + ', on the tailnet).',
                      serve_out)
        self.names()
        code, name_out = self.run_main('enable', 'apply')
        self.assertEqual(code, 0, name_out)
        self.assertIn('✓ The private viewer is on: https://' + NAME + '/browser (only ' + LOGIN
                      + ', on the tailnet), through the TLS terminator.', name_out)
        V.write_record(renewal={'at': '2026-01-01T00:00:00+00:00', 'ok': True, 'message': 'fixture-current'})
        with patch.object(V, 'store_readable', return_value=False):
            status = V.model()
        self.assertEqual(status['renewal']['message'], 'fixture-current')
        self.assertEqual(status['certificates']['dev']['state'], 'valid')
        self.assertTrue(status['enable']['ok'])

    def configure_name(self):
        self.run_main('enable', 'apply')
        self.names()
        self.run_main('enable', 'apply')

    def test_named_enable_updates_refused_peers_without_ordering(self):
        self.configure_name()
        before = self.serve(), list(self.orders)
        edge_address = '100.64.0.40'
        status = self.state()['status']
        status['CertDomains'] = None
        status['Peer']['new-edge-address'] = {'HostName': EDGE, 'TailscaleIPs': [edge_address]}
        self.state(status=status)

        code, out = self.run_main('enable', 'apply')
        self.assertEqual(code, 0, out)
        self.assertEqual((self.serve(), self.orders), before)
        for path in (self.settings,):
            self.assertIn(edge_address, json.loads(path.read_text())['refused_peers'][EDGE])
        model = json.loads(self.run_main('status', '--json')[1])
        origin = 'https://' + NAME
        self.assertEqual(model['origins'], [origin])
        self.assertEqual(set(model['certificates']), {'dev'})
        self.assertFalse(any('tailnet has no HTTPS certificate' in line for line in model['attention']))

    def test_retired_names_refuse_before_certificate_or_mapping_effects(self):
        self.configure_name()
        before = self.serve(), list(self.orders)
        for path, retired in ((self.settings, f'browser.{om_core.PREVIEW_DOMAIN}'),):
            original = path.read_bytes()
            path.write_text(json.dumps(dict(json.loads(original), names=[NAME, retired])))
            for argv in (('enable',), ('enable', 'apply')):
                with self.subTest(path=path, argv=argv):
                    mark = self.mark()
                    with self.assertRaisesRegex(V.Refused, 'settings file is not usable'):
                        self.run_main(*argv)
                    self.assertEqual((self.serve(), self.orders), before)
                    self.assertEqual(self.events(mark), [])
            path.write_bytes(original)

    def test_disable_keeps_unrelated_mappings_and_the_certificate(self):
        self.configure_name()
        mark = self.mark()
        self.run_main('disable', 'apply')
        self.assertEqual(self.serve(), self.other)
        self.assertInOrder(self.events(mark), ['tailscale serve --tcp=443 off'])
        self.assertFalse(self.unit('om-browser-tls.service')['active'])
        self.assertIsNotNone(self.current('dev'))

    def test_renew_once_then_use_the_pending_pair_without_another_order(self):
        self.configure_name()
        start = len(self.orders)
        self.run_main('renew', '--force', 'apply')
        self.assertEqual(len(self.orders) - start, 1)
        with V.private_work() as work:
            key, csr = V.request_for(NAME, work)
            chain = self.pki.sign(csr)
            V.prepare_pending(NAME)
            V.keep_pending(chain, key.read_text(), NAME)
        start = len(self.orders)
        self.run_main('renew', 'apply')
        self.assertEqual(len(self.orders), start)
        self.assertEqual(self.current('dev')['chain'].read_text(), chain)
        self.assertIsNone(V.take_pending(NAME))


class NameEnableTests(NameBase):
    def test_enable_from_off_gets_the_certificate_proves_the_listener_then_maps_and_schedules_renewal(self):
        self.serve_mode()
        self.run_main('disable', 'apply')
        self.names()
        start = self.mark()
        code, out = self.run_main('enable', 'apply')
        self.assertEqual(code, 0, out)
        self.assertInOrder(self.events(start), [
            'edge-sign', 'systemctl enable --now om-browser-tls.socket',
            'probe https://' + NAME,
            'tailscale serve --bg --tcp=443 --proxy-protocol=2 tcp://127.0.0.1:443',
            'systemctl enable --now om-browser-tls-renew.timer'])
        self.assertTrue(self.forwarding())
        self.assertEqual((self.serve()['Web'], self.serve()['TCP']['8443']), (OTHER['Web'], {'HTTPS': True}))
        self.assertEqual(self.orders, ['production'])
        self.assertEqual(certs.describe(self.current('dev')['chain'])['names'], [NAME])
        for unit in ('om-browser-tls.socket', 'om-browser-tls-renew.timer'):
            self.assertEqual(self.unit(unit), {'enabled': True, 'active': True}, unit)
        self.assertEqual(json.loads(self.settings.read_text())['names'], [NAME])
        record = json.loads(V.RECORD.read_text())
        self.assertEqual(set(record['certificates']), {'dev'})
        self.assertNotIn('PRIVATE', V.RECORD.read_text())
        self.assertEqual(stat.S_IMODE(V.RECORD.stat().st_mode), 0o644)
        self.assertIn('✓ The private viewer is on: https://' + NAME + '/browser (only ' + LOGIN
                      + ', on the tailnet), through the TLS terminator.', out)
        self.assertIn('Proved: https://' + NAME + ': HTTP/1.1 403 Forbidden', out)
        flat = json.dumps(self.calls())
        for word in ('funnel', 'reset', 'clear', '--yes', 'set-config', 'set-raw'):
            self.assertNotIn(word, flat)

    def test_enable_switches_serve_mode_to_name_mode_after_the_terminator_is_proved(self):
        self.serve_mode()
        self.names()
        start = self.mark()
        code, out = self.run_main('enable', 'apply')
        self.assertEqual(code, 0, out)
        self.assertInOrder(self.events(start), [
            'edge-sign', 'systemctl enable --now om-browser-tls.socket', 'probe',
            'tailscale serve --https=443 --set-path=/ off', 'tailscale serve --bg --tcp=443 --proxy-protocol=2',
            'systemctl enable --now om-browser-tls-renew.timer'])
        self.assertTrue(self.forwarding())
        self.assertFalse(self.ours())
        self.assertEqual(self.serve()['Web'], OTHER['Web'])
        self.assertIn('Switched from Serve mode to port 443 → tcp://127.0.0.1:443 (PROXY v2).', out)

    def test_a_second_enable_changes_nothing_and_says_so(self):
        self.name_mode()
        before = (self.settings.read_text(), self.serve(), self.units(), self.current('dev')['version'])
        start = self.mark()
        code, out = self.run_main('enable', 'apply')
        self.assertEqual(code, 0, out)
        self.assertIn('Nothing changed.', out)
        self.assertEqual((self.settings.read_text(), self.serve(), self.units(), self.current('dev')['version']), before)
        self.assertEqual(self.orders, ['production'])
        events = self.events(start)
        self.assertNoEvent(events, 'edge-sign', 'systemctl enable', 'systemctl disable', 'tailscale serve')
        self.assertInOrder(events, ['probe'])

    def test_named_main_refuses_a_non_registry_port_without_changes(self):
        self.name_mode()
        current = json.loads(self.settings.read_text())
        self.settings.write_text(json.dumps(dict(current, port=8444)))
        before = (self.settings.read_text(), self.serve(), self.orders[:], V.RECORD.read_text())
        start = self.mark()
        for argv in (('enable',), ('enable', 'apply')):
            with self.subTest(argv), self.assertRaisesRegex(Refused, 'registry port'):
                self.run_main(*argv)
        self.assertEqual((self.settings.read_text(), self.serve(), self.orders, V.RECORD.read_text()), before)
        self.assertEqual(self.events(start), [])

    def test_taking_the_name_out_returns_to_serve_mode_and_stops_the_units(self):
        self.name_mode()
        self.names(())
        start = self.mark()
        code, out = self.run_main('enable', 'apply')
        self.assertEqual(code, 0, out)
        events = self.events(start)
        self.assertInOrder(events, ['tailscale serve --tcp=443 off', 'tailscale serve --bg --https=443 unix:',
                                    'systemctl disable --now om-browser-tls.socket',
                                    'systemctl disable --now om-browser-tls-renew.timer'])
        self.assertNoEvent(events, 'tailscale cert', 'edge-sign', 'probe')
        self.assertTrue(self.ours())
        self.assertFalse(self.forwarding())
        self.assertEqual(self.serve()['Web'][HOST + ':8443'], OTHER['Web'][HOST + ':8443'])
        for unit in ('om-browser-tls.socket', 'om-browser-tls-renew.timer'):
            self.assertEqual(self.unit(unit), {'enabled': False, 'active': False}, unit)
        self.assertIsNotNone(self.current('dev'), 'the certificates are kept')
        self.assertIn('Switched from name mode back to Serve mode', out)
        self.assertIn('Stopped and disabled: om-browser-tls.socket, om-browser-tls-renew.timer.', out)

    def switch_fails(self, tcp_mode, message):
        self.serve_mode()
        self.names()
        before, settings = self.serve(), self.settings.read_text()
        self.state(tcp_mode=tcp_mode)
        with self.assertRaisesRegex(ValueError, message) as e:
            self.run_main('enable', 'apply')
        self.assertIn('switching port 443 from Serve mode, HTTPS to unix:/run/om-browser-api/ui.sock to name mode', str(e.exception))
        self.assertEqual(self.settings.read_text(), settings)
        self.assertEqual(self.unit('om-browser-tls-renew.timer'), {'enabled': False, 'active': False})
        self.assertEqual(self.unit('om-browser-tls.socket'), {'enabled': False, 'active': False},
                         'the terminator this enable started is stopped again')
        return before, str(e.exception)

    def test_a_failed_tcp_add_puts_the_https_mapping_back(self):
        before, message = self.switch_fails('fail', 'serve --bg --tcp=443 --proxy-protocol=2 tcp://127.0.0.1:443 failed: '
                                                    'error: something went wrong')
        self.assertIn('The earlier mapping (Serve mode, HTTPS to unix:/run/om-browser-api/ui.sock) is back and verified; '
                      'nothing else changed.', message)
        self.assertEqual(self.serve(), before)
        self.assertTrue(self.ours())

    def test_a_failed_readback_puts_the_https_mapping_back(self):
        before, message = self.switch_fails('noop', 'did not create the mapping')
        self.assertIn('is back and verified', message)
        self.assertEqual(self.serve(), before)

    def test_a_restore_that_fails_too_says_both(self):
        _, message = self.switch_fails('touch-other', 'another serve mapping changed')
        self.assertIn('Putting the earlier mapping back failed too', message)
        self.assertTrue(self.ours(), 'the HTTPS mapping is back even so')

    def test_a_failed_switch_back_to_serve_mode_restores_the_forward_and_keeps_the_units(self):
        self.name_mode()
        before = self.serve()
        self.names(())
        self.state(mode='fail')
        with self.assertRaisesRegex(ValueError, 'switching port 443 from name mode, TCP to the terminator at '
                                                '127.0.0.1:443 with PROXY v2 to Serve mode') as e:
            self.run_main('enable', 'apply')
        self.assertIn('is back and verified', str(e.exception))
        self.assertEqual(self.serve(), before)
        self.assertEqual(self.unit('om-browser-tls.socket'), {'enabled': True, 'active': True})

    def test_another_mapping_or_funnel_on_the_port_is_refused_before_anything(self):
        self.serve_mode()
        self.names()
        cases = {
            'another path': {'TCP': {'443': {'HTTPS': True}},
                             'Web': {HOST + ':443': {'Handlers': {'/': {'Proxy': V.TARGET},
                                                                 '/grafana': {'Proxy': 'http://127.0.0.1:3000'}}}}},
            'funnel': {'TCP': {'443': {'HTTPS': True}}, 'AllowFunnel': {HOST + ':443': True},
                       'Web': {HOST + ':443': {'Handlers': {'/': {'Proxy': V.TARGET}}}}},
            'another forward': {'TCP': {'443': {'TCPForward': '127.0.0.1:22'}}},
            'a forward without PROXY': {'TCP': {'443': {'TCPForward': '127.0.0.1:443'}}},
            'a TLS-terminated forward': {'TCP': {'443': {'TCPForward': '127.0.0.1:443', 'ProxyProtocol': 2,
                                                         'TerminateTLS': HOST}}},
        }
        for name, serve in cases.items():
            with self.subTest(name):
                self.state(serve=serve)
                start = self.mark()
                with self.assertRaisesRegex(Refused, 'never changes another mapping'):
                    self.run_main('enable', 'apply')
                self.assertEqual(self.serve(), serve)
                self.assertEqual(self.events(start), [])
        self.assertEqual(self.orders, [])

    def test_a_certificate_failure_leaves_the_tsnet_mapping_untouched(self):
        self.serve_mode()
        self.names()
        before, settings = self.serve(), self.settings.read_text()
        self.sign_error = V.edge_failure(255, DENIED.encode())
        start = self.mark()
        with self.assertRaisesRegex(ValueError, 'the certificate of ' + NAME + ' could not be ensured: dev could not log '
                                    'in to ce-edge with its dedicated key') as e:
            self.run_main('enable', 'apply')
        self.assertIn('Check the dedicated key and host pin in the protected gateway configuration in /etc/ce-edge/client.conf.', str(e.exception))
        self.assertIn('Nothing else was changed', str(e.exception))
        self.assertNoEvent(self.events(start), 'systemctl', 'tailscale serve', 'probe')
        self.assertEqual((self.serve(), self.settings.read_text()), (before, settings))
        self.assertTrue(self.ours())
        self.assertIsNone(self.current('dev'))
        self.assertFalse((self.store / '.pending').exists())

    def test_a_terminator_that_does_not_serve_is_stopped_again_and_nothing_is_mapped(self):
        self.serve_mode()
        self.names()
        before = self.serve()
        self.probe_error = NAME + ': the UI did not answer behind the terminator'
        with self.assertRaisesRegex(ValueError, 'the terminator could not be started and proved: .*It was stopped '
                                                'again; the mapping was not changed'):
            self.run_main('enable', 'apply')
        self.assertEqual(self.serve(), before)
        self.assertEqual(self.unit('om-browser-tls.socket'), {'enabled': False, 'active': False})

    def test_a_terminator_that_cannot_start_maps_nothing(self):
        self.serve_mode()
        self.names()
        before = self.serve()
        self.units({'_fail': ['om-browser-tls.socket']})
        with self.assertRaisesRegex(ValueError, 'the terminator could not be started and proved: systemctl enable --now '
                                                'om-browser-tls.socket failed: .*the mapping was not changed'):
            self.run_main('enable', 'apply')
        self.assertEqual(self.serve(), before)

    def test_the_name_mode_plan_lists_every_step_in_order_and_changes_nothing(self):
        self.serve_mode()
        self.names()
        start = self.mark()
        code, out = self.run_main('enable')
        self.assertEqual(code, 0)
        self.assertEqual(self.events(start), [])
        self.assertEqual((self.hosts[-1:], self.orders), ([(om_core.DEV_HOST, True)], []), 'only the earlier enable')
        steps = out.split('Would:')[1]
        expected = ['check public DNS:',
                    'request cert.sign from the gateway, check the chain against the key, and install it in ',
                    'systemctl enable --now om-browser-tls.socket, then prove it serves https://' + NAME,
                    'switch port 443: ', 'serve --https=443 --set-path=/ off, then ',
                    'serve --bg --tcp=443 --proxy-protocol=2 tcp://127.0.0.1:443 (on failure, put the Serve mode',
                    'read the serve configuration back and verify https://' + NAME,
                    'then keep ' + str(self.settings),
                    'systemctl enable --now om-browser-tls-renew.timer']
        at = [steps.find(text) for text in expected]
        self.assertNotIn(-1, at, steps)
        self.assertEqual(at, sorted(at))


class NameDisableTests(NameBase):
    def test_disable_from_name_mode_removes_the_forward_and_stops_the_units(self):
        self.name_mode()
        self.units({'om-browser-tls.service': {'enabled': False, 'active': True}})
        start = self.mark()
        code, out = self.run_main('disable', 'apply')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.events(start), [
            'tailscale serve --tcp=443 off', 'systemctl disable --now om-browser-tls.socket',
            'systemctl stop om-browser-tls.service', 'systemctl disable --now om-browser-tls-renew.timer'])
        self.assertFalse(self.forwarding())
        self.assertEqual(self.serve(), OTHER)
        self.assertEqual(json.loads(self.settings.read_text())['names'], [NAME])
        self.assertIsNotNone(self.current('dev'))
        for unit in UNITS[:3]:
            self.assertFalse(self.unit(unit)['active'], unit)
        self.assertIn('Stopped and disabled: om-browser-tls.socket, om-browser-tls.service, om-browser-tls-renew.timer',
                      out)
        self.assertIn('not mapped', self.run_main('disable', 'apply')[1])

    def test_the_disable_plan_in_name_mode_changes_nothing(self):
        self.name_mode()
        start = self.mark()
        code, out = self.run_main('disable')
        self.assertEqual(code, 0)
        self.assertEqual(self.events(start), [])
        self.assertIn('serve --tcp=443 off', out)
        self.assertIn('systemctl disable --now om-browser-tls.socket', out)
        self.assertIn('keep ' + str(self.settings) + ' and the certificates', out)
        self.assertTrue(self.forwarding())

    def test_disable_stops_units_left_on_in_serve_mode(self):
        self.serve_mode()
        self.units({'om-browser-tls.socket': {'enabled': True, 'active': True}})
        start = self.mark()
        self.run_main('disable', 'apply')
        self.assertEqual(self.events(start), ['tailscale serve --https=443 --set-path=/ off',
                                              'systemctl disable --now om-browser-tls.socket'])


class RenewTests(NameBase):
    def test_renew_orders_nothing_while_the_certificate_is_good(self):
        self.name_mode()
        version = self.current('dev')['version']
        code, out = self.run_main('renew', 'apply')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.orders, ['production'])
        self.assertEqual(self.current('dev')['version'], version)
        self.assertNotIn('ts.net certificate', out)
        self.assertRegex(out, NAME + r': kept: \d+ of 90 days left')
        self.assertTrue(json.loads(V.RECORD.read_text())['renewal']['ok'])

    def test_renew_orders_once_when_a_third_of_the_lifetime_is_left(self):
        self.name_mode()
        version = self.current('dev')['version']
        later = V.now() + __import__('datetime').timedelta(days=70)
        with patch.object(V, 'now', return_value=later):
            code, out = self.run_main('renew', 'apply')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.orders, ['production', 'production'])
        self.assertNotEqual(self.current('dev')['version'], version)
        self.assertRegex(out, r'renewed through ce-edge \(it is due: \d+ of 90 days left\)')

    def test_force_renews_a_good_certificate(self):
        self.name_mode()
        version = self.current('dev')['version']
        code, out = self.run_main('renew', '--force', 'apply')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.orders, ['production', 'production'])
        self.assertNotEqual(self.current('dev')['version'], version)
        self.assertIn('renewed through ce-edge (forced)', out)

    def test_a_missing_certificate_is_renewed(self):
        self.name_mode()
        (self.store / 'dev' / certs.CURRENT).unlink()
        code, out = self.run_main('renew', 'apply')
        self.assertEqual(code, 0, out)
        self.assertIn('renewed through ce-edge (there is none)', out)
        self.assertIsNotNone(self.current('dev'))

    def test_an_install_failure_installs_on_the_next_renew_without_ordering_again(self):
        self.name_mode()
        real, failed = certs.install, []

        def full_disk(label, chain, key, root=None):
            if label == 'dev' and not failed:
                failed.append(chain)
                raise OSError(28, 'No space left on device')
            return real(label, chain, key, root=root)
        with patch.object(certs, 'install', full_disk):
            with self.assertRaisesRegex(ValueError, 'installing the certificate ce-edge issued for ' + NAME + ' failed .*'
                                        'the next sudo omctl host browser viewer renew apply installs it without a '
                                        'new order'):
                self.run_main('renew', '--force', 'apply')
        self.assertEqual(self.orders, ['production', 'production'])
        pending = self.store / '.pending' / 'dev'
        self.assertEqual((pending / certs.CHAIN).read_text(), failed[0])
        self.assertEqual(stat.S_IMODE((pending / certs.KEY).stat().st_mode), 0o600)
        self.assertFalse(json.loads(V.RECORD.read_text())['renewal']['ok'])
        code, out = self.run_main('status')
        self.assertIn('waits to be installed: run ' + V.RENEW + ' (it orders nothing new)', out)
        code, out = self.run_main('renew', 'apply')
        self.assertEqual(code, 0, out)
        self.assertIn('installed the certificate ce-edge had issued earlier (no new order)', out)
        self.assertEqual(self.orders, ['production', 'production'])
        self.assertEqual(self.current('dev')['chain'].read_text(), failed[0])
        self.assertFalse(pending.exists())
        self.assertTrue(json.loads(V.RECORD.read_text())['renewal']['ok'])

    def test_a_received_chain_that_fails_the_checks_is_kept_and_never_ordered_again(self):
        self.name_mode()
        stranger, _ = self.pki.pair(NAME)

        def for_another_key(csr):
            self.orders.append('production')
            return stranger.read_text()
        with patch.object(V, 'edge_sign', for_another_key):
            for argv in (('renew', '--force', 'apply'), ('renew', 'apply')):
                with self.subTest(argv), self.assertRaisesRegex(ValueError, 'does not pass the checks here \\(the '
                                                                'certificate does not carry this key\\).*orders nothing new'):
                    self.run_main(*argv)
        self.assertEqual(self.orders, ['production', 'production'])
        self.assertTrue((self.store / '.pending' / 'dev').exists())
        code, out = self.run_main('renew', '--force', 'apply')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.orders, ['production'] * 3)
        self.assertFalse((self.store / '.pending').joinpath('dev').exists())

    def test_renew_with_names_installs_in_the_store_whatever_the_mapping(self):
        self.serve_mode()
        start = self.mark()
        code, out = self.run_main('renew', 'apply')
        self.assertEqual(code, 0)
        self.assertIn('Serve mode', out)
        self.assertIn('Nothing to renew', out)
        self.names()
        code, out = self.run_main('renew', 'apply')
        self.assertEqual(code, 0)
        self.assertIn('The private name is not mapped yet', out)
        self.assertIn(V.ENABLE, out)
        self.assertTrue(self.ours())
        self.assertIsNotNone(self.current('dev'))
        self.assertEqual(self.orders, ['production'])
        self.run_main('disable', 'apply')
        start = self.mark()
        code, out = self.run_main('renew', 'apply')
        self.assertEqual((code, self.orders), (0, ['production']))
        self.assertNoEvent(self.events(start), 'tailscale serve', 'systemctl', 'edge-sign')
        self.assertIn('The private name is not mapped yet', out)
        self.assertEqual(self.serve(), OTHER)

    def test_the_renew_plan_changes_nothing(self):
        self.name_mode()
        start = self.mark()
        code, out = self.run_main('renew')
        self.assertEqual((code, self.events(start)), (0, []))
        self.assertIn('keep the certificate of ' + NAME, out)
        code, out = self.run_main('renew', '--force')
        self.assertIn('renew the certificate of ' + NAME + ' through ce-edge: forced', out)
        self.assertEqual(self.orders, ['production'])

    def test_a_failed_renewal_is_recorded_and_status_says_why(self):
        self.name_mode()
        self.sign_error = V.edge_failure(255, DENIED.encode())
        with self.assertRaisesRegex(ValueError, 'renewal failed: the certificate of ' + NAME + ': dev could not log in'):
            self.run_main('renew', '--force', 'apply')
        renewal = json.loads(V.RECORD.read_text())['renewal']
        self.assertFalse(renewal['ok'])
        self.assertIn('dedicated key and host pin', renewal['message'])
        code, out = self.run_main('status')
        self.assertEqual(code, 1)
        self.assertIn('! the last renewal (' + renewal['at'] + ') failed: the certificate of ' + NAME, out)
        self.assertIn('/etc/ce-edge/client.conf', out)

    def test_argument_rules(self):
        for action in ('enable', 'disable', 'status'):
            with self.subTest(action), self.assertRaisesRegex(ValueError, '--force is for renew'):
                self.run_main(action, '--force')
        with self.assertRaisesRegex(ValueError, '--json is for status'):
            self.run_main('renew', '--json')
        self.assertEqual({option for option in V.parser()._option_string_actions if option.startswith('--')},
                         {'--help', '--json', '--force'})


class ReceivedCertificateTests(NameBase):
    def test_promotion_failure_after_validation_keeps_existing_current_and_pending_pair(self):
        for name in (NAME,):
            with self.subTest(name=name):
                label = V.private_label(name)
                chain, key = self.pki.pair(name)
                certs.install(label, chain.read_text(), key.read_text(), root=self.store)
                previous = self.current(label)
                old = previous['chain'].read_bytes(), previous['key'].read_bytes()
                chain, key = self.pki.pair(name)
                V.prepare_pending(name)
                V.keep_pending(chain.read_text(), key.read_text(), name)
                pending = V.take_pending(name)
                original, checked = V.check_chain, []
                def checking(*args, **kw):
                    original(*args, **kw)
                    checked.append(True)
                def reject(*args, **kwargs):
                    self.assertEqual(checked, [True])
                    raise ValueError('synthetic revoked certificate promotion')
                with patch.object(V, 'check_chain', side_effect=checking), \
                        patch.object(certs, 'install', side_effect=reject), \
                        self.assertRaisesRegex(ValueError, 'revoked certificate promotion'):
                    V.install_received(name, *pending)
                self.assertEqual(self.current(label)['version'], previous['version'])
                self.assertEqual((previous['chain'].read_bytes(), previous['key'].read_bytes()), old)
                self.assertEqual(V.take_pending(name), pending)

    def test_pair_transaction_finishes_atomically_before_pending_cleanup_failure(self):
        name = NAME
        chain, key = self.pki.pair(name)
        V.prepare_pending(name)
        V.keep_pending(chain.read_text(), key.read_text(), name)
        pending = V.take_pending(name)
        original, writes = certs.atomic, []
        def writing(path, *args, **kw):
            original(path, *args, **kw)
            writes.append(path.name)
        def reject(*args):
            self.assertEqual(writes, [certs.KEY, certs.CHAIN])
            raise ValueError('synthetic Stop after atomic transaction began')
        with patch.object(certs, 'atomic', side_effect=writing), patch.object(V, 'drop_pending', side_effect=reject), \
                self.assertRaisesRegex(ValueError, 'atomic transaction began'):
            V.install_received(name, *pending)
        current = self.current('dev')
        self.assertEqual(writes, [certs.KEY, certs.CHAIN])
        self.assertEqual((current['chain'].read_text(), current['key'].read_text()), pending)
        self.assertEqual(V.take_pending(name), pending)


class LifecycleCorrectionTests(NameBase):
    """Lifecycle-review regressions (L-01–L-13): all state and external commands remain in this test's folder."""

    def kept_chain(self):
        """An order succeeded but installation failed, while the current certificate is still valid."""
        real = certs.install

        def full_disk(label, chain, key, root=None):
            if label == 'dev':
                raise OSError(28, 'No space left on device')
            return real(label, chain, key, root=root)
        with patch.object(certs, 'install', full_disk), self.assertRaisesRegex(ValueError, 'It is kept'):
            self.run_main('renew', '--force', 'apply')
        return V.take_pending()[0]

    def test_a_bad_chain_on_first_enable_can_be_discarded_by_force_renew_in_serve_mode(self):
        self.serve_mode()
        self.names()
        before = self.serve()
        stranger, _ = self.pki.pair(NAME)
        with patch.object(V, 'edge_sign', return_value=stranger.read_text()), \
                self.assertRaisesRegex(ValueError, 'renew apply --force discards it and orders a new one'):
            self.run_main('enable', 'apply')
        self.assertIsNotNone(V.take_pending())
        code, out = self.run_main('renew', '--force', 'apply')
        self.assertEqual(code, 0, out)
        self.assertIn('The private name is not mapped yet', out)
        self.assertIn(V.ENABLE, out)
        self.assertIsNone(V.take_pending())
        self.assertEqual(self.serve(), before)
        self.assertIsNotNone(self.current('dev'))
        self.run_main('enable', 'apply')
        self.assertTrue(self.forwarding())
        self.assertEqual(self.orders, ['production'], 'enable uses the chain the forced renew installed')

    def test_no_order_when_the_pending_store_cannot_keep_the_chain(self):
        self.name_mode()
        before = self.serve(), self.current('dev')['version']
        self.store.joinpath('.pending').write_text('not a folder')
        for _ in range(3):
            with self.assertRaisesRegex(ValueError, 'pending certificate store cannot keep a chain.*no order was made'):
                self.run_main('renew', '--force', 'apply')
        self.assertEqual(self.orders, ['production'])
        self.assertEqual((self.serve(), self.current('dev')['version']), before)
        self.store.joinpath('.pending').unlink()
        # Also exercise a write refusal after directory creation, independent of the uid running the mocked suite.
        with patch.object(V.tempfile, 'TemporaryFile', side_effect=PermissionError('read-only pending store')), \
                self.assertRaisesRegex(ValueError, 'no order was made'):
            self.run_main('renew', '--force', 'apply')
        self.assertEqual(self.orders, ['production'])
        for path in (self.store, self.store / '.pending', V.pending_dir()):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)

    def test_force_plan_discards_a_kept_chain_and_apply_makes_one_new_order(self):
        self.name_mode()
        pending = self.kept_chain()
        before = self.orders[:], self.serve(), self.current('dev')['version']
        start = self.mark()
        code, out = self.run_main('renew', '--force')
        self.assertEqual(code, 0)
        self.assertIn('discard the kept certificate', out)
        self.assertIn('forced (one new order)', out)
        self.assertNotIn('no new order', out)
        self.assertEqual((self.orders, self.serve(), self.current('dev')['version']), before)
        self.assertEqual(self.events(start), [])
        self.run_main('renew', '--force', 'apply')
        self.assertEqual(len(self.orders), len(before[0]) + 1)
        self.assertNotEqual(self.current('dev')['chain'].read_text(), pending)
        self.assertIsNone(V.take_pending())
        self.assertEqual(self.serve(), before[1])

    def test_enable_plan_installs_a_kept_chain_and_apply_never_orders(self):
        self.name_mode()
        pending = self.kept_chain()
        before = self.orders[:], self.current('dev')['version']
        code, out = self.run_main('enable')
        self.assertEqual(code, 0)
        self.assertIn('check and install the certificate ce-edge already issued for ' + NAME + ' (no new order)', out)
        self.assertNotIn('have ce-edge sign it', out)
        self.assertEqual((self.orders, self.current('dev')['version']), before)
        self.run_main('enable', 'apply')
        self.assertEqual(self.orders, before[0])
        self.assertEqual(self.current('dev')['chain'].read_text(), pending)
        self.assertIsNone(V.take_pending())

    def test_a_renamed_host_is_refused_before_any_name_mode_change(self):
        self.name_mode()
        status = status_doc(cert_domains=('renamed.tail0000.ts.net',))
        status['Self']['DNSName'] = 'renamed.tail0000.ts.net.'
        self.state(status=status)
        before = self.settings.read_text(), self.serve(), self.orders[:], V.RECORD.read_text()
        start = self.mark()
        with self.assertRaises(ValueError) as error:
            self.run_main('enable', 'apply')
        self.assertIsInstance(error.exception, Refused)
        self.assertRegex(str(error.exception), 'remove names.*Serve mode moves the origin.*then add names')
        self.assertEqual((self.settings.read_text(), self.serve(), self.orders, V.RECORD.read_text()), before)
        self.assertEqual(self.events(start), [])

    def assert_post_switch_failure(self, error, form, settings_match):
        message = str(error)
        self.assertIn('The mapping already changed to ' + V.describe_form(form), message)
        self.assertIn('settings ' + ('match' if settings_match else 'do not match'), message)
        for unit in UNITS[:3]:
            self.assertIn(unit, message)
        self.assertIn('Next: ' + V.ENABLE, message)
        self.assertIn('failure was recorded in ' + str(V.RECORD), message)
        record = json.loads(V.RECORD.read_text())
        self.assertFalse(record['enable']['ok'])
        self.assertIn('The mapping already changed', record['enable']['message'])
        self.assertEqual(stat.S_IMODE(V.RECORD.stat().st_mode), 0o644)
        self.assertIn('last enable failed', self.run_main('status')[1])

    def test_a_name_mode_timer_failure_says_the_mapping_changed_and_writes_the_record(self):
        self.serve_mode()
        self.names()
        self.units({'_fail': [UNITS[2]]})
        with self.assertRaises(ValueError) as error:
            self.run_main('enable', 'apply')
        self.assertTrue(self.forwarding())
        self.assertEqual(self.unit(UNITS[0]), {'enabled': True, 'active': True})
        self.assertEqual(self.unit(UNITS[2]), {'enabled': False, 'active': False})
        self.assert_post_switch_failure(error.exception, 'forward', True)

    def test_post_switch_settings_failures_report_each_mode_and_still_record_certificates(self):
        for form in ('forward', 'https'):
            with self.subTest(form):
                if form == 'forward':
                    self.serve_mode()
                    self.names()
                else:
                    self.names(())
                doc = json.loads(self.settings.read_text())
                self.settings.write_text(json.dumps(dict(doc, self_addresses=[])))
                with patch.object(V, 'write_settings', side_effect=PermissionError('settings are read-only')), \
                        self.assertRaises((OSError, ValueError)) as error:
                    self.run_main('enable', 'apply')
                self.assert_post_switch_failure(error.exception, form, False)
                self.assertEqual((self.forwarding(), self.ours()), (form == 'forward', form == 'https'))

    def test_serve_mode_finishes_settings_even_when_stopping_a_unit_fails(self):
        self.name_mode()
        self.names(())
        self.settings.write_text(json.dumps(dict(json.loads(self.settings.read_text()), self_addresses=[])))
        self.units({'_fail': [UNITS[2]]})
        with self.assertRaises(ValueError) as error:
            self.run_main('enable', 'apply')
        self.assertTrue(self.ours())
        self.assertEqual(json.loads(self.settings.read_text())['self_addresses'], OWN)
        self.assertEqual(self.unit(UNITS[0]), {'enabled': False, 'active': False})
        self.assertEqual(self.unit(UNITS[2]), {'enabled': True, 'active': True})
        self.assert_post_switch_failure(error.exception, 'https', True)

    def test_a_post_switch_record_error_is_reported_and_the_failure_record_is_retried(self):
        self.serve_mode()
        self.names()
        self.units({'_fail': [UNITS[2]]})
        real, failed = V.atomic, []

        def one_record_error(path, text, mode=0o644):
            if path == V.RECORD and not failed:
                failed.append(True)
                raise OSError(28, 'record disk full')
            return real(path, text, mode)
        with patch.object(V, 'atomic', one_record_error), self.assertRaises(ValueError) as error:
            self.run_main('enable', 'apply')
        self.assertTrue(self.forwarding())
        self.assert_post_switch_failure(error.exception, 'forward', True)
        self.assertIn('finishing units failed', str(error.exception))

    def test_an_unwritable_record_reports_the_live_state_without_claiming_a_fresh_record(self):
        self.serve_mode()
        self.names()
        real, attempts = V.atomic, []

        def no_record(path, text, mode=0o644):
            if path == V.RECORD:
                attempts.append(path)
                raise PermissionError('record is read-only')
            return real(path, text, mode)
        with patch.object(V, 'atomic', no_record), self.assertRaises(ValueError) as error:
            self.run_main('enable', 'apply')
        self.assertTrue(self.forwarding())
        self.assertEqual(len(attempts), 2)
        self.assertIn('The mapping already changed', str(error.exception))
        self.assertIn('status has no fresh record. Repair ' + str(V.RECORD), str(error.exception))
        self.assertIn('Next: ' + V.ENABLE, str(error.exception))

    def test_dns_refusals_precede_every_change_and_the_plan_shows_the_same_refusal(self):
        self.serve_mode()
        self.names()
        before = self.settings.read_text(), self.serve(), V.RECORD.read_text() if V.RECORD.exists() else None
        cases = [('public', ('NOERROR', ['198.51.100.53']), 'old wildcard or absent answer may remain until its TTL'),
                 ('absent', ('NXDOMAIN', []), 'old wildcard or absent answer may remain until its TTL'),
                 ('unknown', 'fail', 'Try again when the resolvers can answer')]
        for state, answer, recovery in cases:
            with self.subTest(state):
                for server in V.RESOLVERS:
                    self.dns[(server, 'A')] = answer
                    self.dns[(server, 'AAAA')] = 'fail' if state == 'unknown' else ('NOERROR', [])
                start = self.mark()
                code, plan = self.run_main('enable')
                self.assertEqual(code, 0)
                self.assertIn('check public DNS:', plan)
                self.assertIn(state + ' (', plan)
                self.assertIn('refuse before any change:', plan)
                self.assertIn(recovery, plan)
                self.assertNotIn('get the ts.net certificate:', plan)
                with self.assertRaises(Refused) as error:
                    self.run_main('enable', 'apply')
                self.assertIn(recovery, str(error.exception))
                self.assertIn('Owner step', str(error.exception))
                self.assertEqual(self.events(start), [])
                self.assertEqual((self.settings.read_text(), self.serve(),
                                  V.RECORD.read_text() if V.RECORD.exists() else None), before)
                self.assertEqual(self.orders, [])

    def test_dns_requires_every_answer_to_be_tailnet_and_at_least_one_answer(self):
        self.serve_mode()
        self.names()
        self.dns[(V.RESOLVERS[1], 'A')] = ('NOERROR', ['2001:db8::1'])
        with self.assertRaisesRegex(Refused, 'public DNS answers'):
            self.run_main('enable', 'apply')
        # One unavailable resolver does not invalidate the other resolver's affirmative, tailnet-only answer.
        self.dns[(V.RESOLVERS[1], 'A')] = self.dns[(V.RESOLVERS[1], 'AAAA')] = 'fail'
        self.dns[(V.RESOLVERS[0], 'AAAA')] = ('NOERROR', [SELF_IPS[1]])
        plan = self.run_main('enable')[1]
        self.assertIn('tailnet (100.64.0.33, fd7a:115c:a1e0::7)', plan)
        self.assertIn('try public DNS again through 1.1.1.1', plan)
        self.run_main('enable', 'apply')
        self.assertTrue(self.forwarding())
        with patch.object(V, 'query', side_effect=AssertionError('renew must never check DNS')):
            self.run_main('renew', '--force', 'apply')

    def test_a_partial_resolver_failure_never_hides_a_public_answer(self):
        self.serve_mode()
        self.names()
        self.dns[(V.RESOLVERS[1], 'A')] = ('NOERROR', ['198.51.100.53'])
        self.dns[(V.RESOLVERS[1], 'AAAA')] = 'fail'
        with self.assertRaisesRegex(Refused, '198.51.100.53'):
            self.run_main('enable', 'apply')
        self.assertEqual(self.orders, [])

    def test_holding_the_viewer_lock_refuses_enable_and_every_renew_before_any_mutation(self):
        self.name_mode()
        before = self.settings.read_text(), self.serve(), V.RECORD.read_text(), self.orders[:]
        start = self.mark()
        with om_core.lock(V.LOCK, timeout=0):
            for argv in (('enable', 'apply'), ('renew', 'apply'), ('renew', '--force', 'apply')):
                with self.subTest(argv), self.assertRaisesRegex(ValueError, 'Another operation holds'):
                    self.run_main(*argv)
        self.assertEqual(self.events(start), [])
        self.assertEqual((self.settings.read_text(), self.serve(), V.RECORD.read_text(), self.orders), before)

    def test_key_work_folders_are_removed_after_success_edge_failure_checks(self):
        self.name_mode()
        self.run_main('renew', '--force', 'apply')
        self.assertEqual(list(V.WORK.iterdir()), [])
        self.sign_error = 'edge failed'
        with self.assertRaises(ValueError):
            self.run_main('renew', '--force', 'apply')
        self.assertEqual(list(V.WORK.iterdir()), [])
        self.sign_error = None
        stranger, _ = self.pki.pair(NAME)
        with patch.object(V, 'edge_sign', return_value=stranger.read_text()):
            for argv in (('renew', '--force', 'apply'),):
                with self.subTest(argv), self.assertRaisesRegex(ValueError, 'does not carry this key'):
                    self.run_main(*argv)
                self.assertEqual(list(V.WORK.iterdir()), [])

    def test_work_folder_creation_failure_restores_the_callers_umask(self):
        saved = os.umask(0o022)
        try:
            with patch.object(V.tempfile, 'mkdtemp', side_effect=OSError('work folder cannot be made')), \
                    self.assertRaisesRegex(OSError, 'work folder cannot be made'):
                with V.private_work():
                    self.fail('a folder creation failure must not yield')
            observed = os.umask(saved)
            self.assertEqual(observed, 0o022)
            self.assertEqual(list(V.WORK.iterdir()), [])
        finally:
            os.umask(saved)

    def test_off_that_applies_but_reports_failure_restores_and_verifies_either_earlier_form(self):
        self.serve_mode()
        self.names()
        before, settings = self.serve(), self.settings.read_text()
        self.state(off_error=True)
        with self.assertRaisesRegex(ValueError, 'off applied.*earlier mapping.*is back and verified'):
            self.run_main('enable', 'apply')
        self.assertEqual((self.serve(), self.settings.read_text()), (before, settings))
        self.state(off_error=False)
        self.run_main('enable', 'apply')
        self.names(())
        before, settings = self.serve(), self.settings.read_text()
        self.state(tcp_off_error=True)
        with self.assertRaisesRegex(ValueError, 'off applied.*earlier mapping.*is back and verified'):
            self.run_main('enable', 'apply')
        self.assertEqual((self.serve(), self.settings.read_text()), (before, settings))
        self.assertTrue(self.unit(UNITS[0])['active'])

    def test_off_timeout_after_applying_also_reads_back_and_restores(self):
        self.serve_mode()
        self.names()
        before, real = self.serve(), V.run_tailscale

        def timeout_after_off(args, **proof):
            real(args, **proof)
            if args == V.off_command(443):
                raise subprocess.TimeoutExpired(args, 60)
        with patch.object(V, 'run_tailscale', timeout_after_off), \
                self.assertRaises((ValueError, subprocess.TimeoutExpired)) as error:
            self.run_main('enable', 'apply')
        self.assertRegex(str(error.exception), 'earlier mapping.*is back and verified')
        self.assertEqual(self.serve(), before)

    def test_off_failure_before_applying_reads_back_and_reports_the_earlier_mapping_still_present(self):
        self.serve_mode()
        self.names()
        before, real = self.serve(), V.run_tailscale

        def fail_off(args, **proof):
            if args == V.off_command(443):
                raise ValueError('CLI could not send off')
            real(args, **proof)
        with patch.object(V, 'run_tailscale', fail_off), \
                self.assertRaisesRegex(ValueError, 'earlier mapping.*is still present and verified'):
            self.run_main('enable', 'apply')
        self.assertEqual(self.serve(), before)

    def test_far_end_credentials_never_reach_dev_output_record_or_status_even_after_ssh_drops(self):
        self.name_mode()
        sentinel = os.urandom(24).hex()
        diagnostic = ('Get "https://fixture.invalid/xml.response?ApiKey=' + sentinel + '&ApiUser=u&x=y": '
                'context deadline exceeded\n')
        for rc, last in ((2, 'error: signing failed\n'), (255, '')):
            with self.subTest(rc):
                out, err = StringIO(), StringIO()
                with patch.object(V, 'edge_sign', EDGE_SIGN), \
                        patch.object(V, 'run_bounded', return_value=(rc, diagnostic.encode(), (diagnostic + last).encode())) as call, \
                        redirect_stdout(out), contextlib.redirect_stderr(err):
                    try:
                        V.main(['renew', '--force', 'apply'])
                    except ValueError as error:
                        print(str(error), file=sys.stderr)
                    else:
                        self.fail('a failed edge call must fail renewal')
                status = self.run_main('status')[1] + self.run_main('status', '--json')[1]
                visible = out.getvalue() + err.getvalue() + V.RECORD.read_text() + status
                self.assertNotIn(sentinel, visible)
                self.assertNotIn('xml.response', visible, 'no raw far-end line is useful to the caller')
                self.assertEqual(call.call_count, 1)
                self.assertIn(UNKNOWN, err.getvalue())
                self.assertIn(UNKNOWN, json.loads(V.RECORD.read_text())['renewal']['message'])
                self.assertIn('Gateway SSH connection failed.' if rc == 255 else 'Gateway signing failed (exit 2).', err.getvalue())
                self.assertNotIn('without an ssh-agent', visible)

    def test_record_messages_redact_named_values_strip_controls_and_bound_even_older_records(self):
        self.name_mode()
        sentinel = os.urandom(24).hex()
        for name in ('ApiKey', 'ApiUser', 'NAMECHEAP_API_KEY', 'NAMECHEAP_API_USER', 'password', 'token', 'secret'):
            for form in (name + '=' + sentinel, name + ': ' + sentinel,
                         'https://example.test/?' + name + '=' + sentinel + '&x=y',
                         json.dumps({name: sentinel}), name + "='" + sentinel + " with spaces'"):
                with self.subTest(name=name, form=form):
                    text = V.safe_message('\x1b[31m' + form + '\x1b[0m\x00\r\n\t')
                    self.assertNotIn(sentinel, text)
                    self.assertNotRegex(text, r'[\x00-\x1f\x7f]')
                    self.assertIn('REDACTED', text)
        raw = 'older error: ApiKey=' + sentinel + '\x00\x1b[31m\n' + 'x' * 10000
        V.write_record(renewal={'at': 'earlier', 'ok': False, 'message': raw})
        self.assertNotIn(sentinel, V.RECORD.read_text())
        record = json.loads(V.RECORD.read_text())
        self.assertLessEqual(len(record['renewal']['message']), V.MESSAGE_MAX)
        # An upgrade must also sanitise a pre-correction record before text or JSON status can relay it.
        record['renewal']['message'] = raw
        V.RECORD.write_text(json.dumps(record))
        for argv in (('status',), ('status', '--json')):
            self.assertNotIn(sentinel, self.run_main(*argv)[1])


class LifecycleDeltaTests(NameBase):
    """L2-02 … L2-06: repair the active mode and report the actual result even without a diagnostic record."""

    def bad_dns(self, answer):
        for server in V.RESOLVERS:
            self.dns[(server, 'A')] = answer
            self.dns[(server, 'AAAA')] = 'fail' if answer == 'fail' else ('NOERROR', [])

    def no_record(self, error):
        real = V.atomic

        def refuse(path, text, mode=0o644):
            if path == V.RECORD:
                raise error
            return real(path, text, mode)
        return patch.object(V, 'atomic', refuse)

    def failed_enable(self):
        self.serve_mode()
        self.names()
        self.units({'_fail': [UNITS[2]]})
        with self.assertRaisesRegex(ValueError, 'mapping already changed'):
            self.run_main('enable', 'apply')
        self.assertIn('last enable failed', self.run_main('status')[1])
        self.units({'_fail': []})

    def test_dns_does_not_block_timer_or_terminator_repairs_in_name_mode(self):
        self.name_mode()
        for unit in (UNITS[2], UNITS[0]):
            for answer, warning in ((('NOERROR', ['198.51.100.53']), 'must resolve only'),
                                    ('fail', 'unknown, not fine')):
                with self.subTest(unit=unit, answer=answer):
                    self.units({unit: {'enabled': False, 'active': False}})
                    self.bad_dns(answer)
                    before, orders, start = self.serve(), self.orders[:], self.mark()
                    code, plan = self.run_main('enable')
                    self.assertEqual(code, 0, plan)
                    self.assertIn('warn about public DNS', plan)
                    self.assertNotIn('refuse before any change', plan)
                    self.assertIn(warning, plan)
                    code, out = self.run_main('enable', 'apply')
                    self.assertEqual(code, 0, out)
                    self.assertIn('! ' + NAME, out)
                    self.assertIn(warning, out)
                    self.assertEqual(self.unit(unit), {'enabled': True, 'active': True})
                    self.assertEqual((self.serve(), self.orders), (before, orders))
                    self.assertNoEvent(self.events(start), 'tailscale serve --', 'edge-sign')

    def test_both_dns_refusals_name_the_serve_mode_route(self):
        self.serve_mode()
        self.names()
        for answer in (('NOERROR', ['198.51.100.53']), 'fail'):
            with self.subTest(answer=answer):
                self.bad_dns(answer)
                self.assertRegex(self.run_main('enable')[1], 'Serve mode, remove names.*' + V.ENABLE)
                with self.assertRaisesRegex(Refused, 'Serve mode, remove names.*' + V.ENABLE):
                    self.run_main('enable', 'apply')
        self.assertTrue(self.ours())
        self.assertEqual(self.orders, [])

    def test_renew_without_a_tailnet_name_is_a_clean_noop_for_plan_and_timer(self):
        self.name_mode()
        status = status_doc()
        status['Self']['DNSName'] = ''
        self.state(status=status)
        before, start = V.RECORD.read_text(), self.mark()
        for argv in (('renew',), ('renew', 'apply'), ('renew', '--force', 'apply')):
            with self.subTest(argv=argv):
                code, out = self.run_main(*argv)
                self.assertEqual(code, 0, out)
                self.assertIn('no tailnet DNS name', out)
                self.assertIn('Nothing to renew', out)
        self.assertEqual(self.events(start), [])
        self.assertEqual(V.RECORD.read_text(), before)

    def test_disable_supersedes_the_recorded_enable_failure(self):
        self.failed_enable()
        self.run_main('disable', 'apply')
        self.assertEqual(self.run_main('status')[0], 0)
        self.assertNotIn('last enable failed', self.run_main('status')[1])

    def test_removing_names_supersedes_the_recorded_name_mode_enable_failure(self):
        self.failed_enable()
        self.names(())
        code, out = self.run_main('status')
        self.assertEqual(code, 1, 'status still names the mapping/settings mismatch')
        self.assertNotIn('last enable failed', out)
        self.assertIn('return to Serve mode', out)

    def test_removing_names_supersedes_a_legacy_name_mode_failure_without_a_mode_field(self):
        self.failed_enable()
        record = json.loads(V.RECORD.read_text())
        record['enable'].pop('mode', None)
        V.RECORD.write_text(json.dumps(record))
        self.names(())
        self.assertNotIn('last enable failed', self.run_main('status')[1])

    def test_a_successful_enable_supersedes_the_recorded_failure(self):
        self.failed_enable()
        self.run_main('enable', 'apply')
        self.assertTrue(json.loads(V.RECORD.read_text())['enable']['ok'])
        self.assertEqual(self.run_main('status')[0], 0)
        self.assertNotIn('last enable failed', self.run_main('status')[1])

    def test_an_enable_failure_is_historical_once_the_state_it_describes_has_been_repaired(self):
        self.failed_enable()
        self.units({UNITS[2]: {'enabled': True, 'active': True}})
        self.assertEqual(self.run_main('status')[0], 0)
        self.assertNotIn('last enable failed', self.run_main('status')[1])

    def test_serve_mode_success_supersedes_an_earlier_failure_even_if_its_record_stays_readonly(self):
        self.name_mode()
        self.names(())
        self.units({'_fail': [UNITS[2]]})
        with self.assertRaises(ValueError):
            self.run_main('enable', 'apply')
        self.assertIn('last enable failed', self.run_main('status')[1])
        self.units({'_fail': []})
        with self.no_record(OSError(30, 'Read-only file system')):
            self.assertEqual(self.run_main('enable', 'apply')[0], 0)
        self.assertFalse(json.loads(V.RECORD.read_text())['enable']['ok'], 'history remains readable')
        self.assertNotIn('last enable failed', self.run_main('status')[1])
        self.assertEqual(self.run_main('status')[0], 0)

    def test_renew_reports_installed_certificates_together_with_full_or_readonly_record(self):
        self.name_mode()
        for number, reason in ((28, 'No space left on device'), (30, 'Read-only file system')):
            with self.subTest(number=number):
                before = self.current('dev')['version']
                out = StringIO()
                with self.no_record(OSError(number, reason)), redirect_stdout(out), \
                        self.assertRaises(ValueError) as error:
                    V.main(['renew', '--force', 'apply'])
                self.assertNotEqual(self.current('dev')['version'], before)
                self.assertNotIn('ts.net certificate', out.getvalue())
                self.assertIn('✓ ' + NAME + ':', out.getvalue())
                self.assertIn('Renewal completed:', str(error.exception))
                self.assertIn(reason, str(error.exception))
                self.assertIn('status has no fresh record', str(error.exception))

    def test_serve_mode_enable_is_independent_of_a_full_or_readonly_name_record(self):
        self.name_mode()
        self.names(())
        for number, reason in ((28, 'No space left on device'), (30, 'Read-only file system')):
            with self.subTest(number=number), self.no_record(OSError(number, reason)):
                code, out = self.run_main('enable', 'apply')
                self.assertEqual(code, 0, out)
                self.assertTrue(self.ours())
                self.assertIn('Serve-mode enable completed', out)
                self.assertIn(reason, out)
                self.assertIn('status has no fresh record', out)
                self.assertFalse(self.unit(UNITS[0])['active'])
                self.assertFalse(self.unit(UNITS[2])['active'])

    def test_transient_record_failure_does_not_turn_a_complete_enable_into_failure(self):
        self.serve_mode()
        self.names()
        real, attempts = V.atomic, []

        def once(path, text, mode=0o644):
            if path == V.RECORD:
                attempts.append(path)
                if len(attempts) == 1:
                    raise OSError(28, 'No space left on device')
            return real(path, text, mode)
        with patch.object(V, 'atomic', once):
            code, out = self.run_main('enable', 'apply')
        self.assertEqual(code, 0, out)
        self.assertIn('retry recorded the enable outcome', out)
        self.assertEqual(len(attempts), 2)
        self.assertTrue(self.forwarding())
        self.assertTrue(json.loads(V.RECORD.read_text())['enable']['ok'])
        self.assertEqual(self.run_main('status')[0], 0)

    def test_status_explains_a_named_port_outside_the_registry(self):
        self.name_mode()
        self.settings.write_text(json.dumps(dict(json.loads(self.settings.read_text()), port=8444)))
        code, out = self.run_main('status')
        self.assertEqual(code, 1)
        self.assertIn('the unified private name uses the instance\'s registry port', out)
        self.assertNotIn('to move it there', out)


class NoTailnetNameAfterFailedEnableTests(NameBase):
    """L3-01: losing the DNS name after a post-switch failure must leave every recovery command usable."""

    def setUp(self):
        super().setUp()
        self.serve_mode()
        self.names()
        self.units({'_fail': [UNITS[2]]})
        with self.assertRaisesRegex(ValueError, 'mapping already changed'):
            self.run_main('enable', 'apply')
        self.units({'_fail': []})
        self.assertFalse(json.loads(V.RECORD.read_text())['enable']['ok'])
        status = status_doc()
        status['Self']['DNSName'] = ''
        self.state(status=status)

    def test_status_and_json_still_report_the_unfinished_enable(self):
        mark, record = self.mark(), V.RECORD.read_bytes()
        code, out = self.run_main('status')
        self.assertEqual(code, 1)
        self.assertIn('no tailnet DNS name', out)
        self.assertIn('the last enable failed', out)
        code, out = self.run_main('status', '--json')
        self.assertEqual(code, 1)
        model = json.loads(out)
        self.assertIsNone(model['node']['host'])
        self.assertTrue(any('the last enable failed' in item for item in model['attention']))
        self.assertEqual(V.RECORD.read_bytes(), record)
        self.assertEqual(self.events(mark), [])

    def test_disable_removes_the_forward_and_keeps_the_other_mapping(self):
        record, orders = V.RECORD.read_bytes(), list(self.orders)
        mark = self.mark()
        self.assertEqual(self.run_main('disable')[0], 0)
        self.assertEqual(self.events(mark), [])
        self.assertEqual(self.run_main('disable', 'apply')[0], 0)
        self.assertFalse(self.forwarding())
        self.assertEqual(self.serve(), OTHER)
        self.assertFalse(self.unit(UNITS[0])['active'])
        self.assertFalse(self.unit(UNITS[2])['active'])
        self.assertEqual(self.orders, orders)
        self.assertEqual(V.RECORD.read_bytes(), record)

    def test_enable_refuses_plainly_before_any_change(self):
        mark, record = self.mark(), V.RECORD.read_bytes()
        with self.assertRaisesRegex(Refused, 'no tailnet DNS name'):
            self.run_main('enable', 'apply')
        self.assertTrue(self.forwarding())
        self.assertEqual(V.RECORD.read_bytes(), record)
        self.assertEqual(self.events(mark), [])

    def test_the_daily_renew_and_its_plans_are_clean_noops(self):
        mark, record, orders = self.mark(), V.RECORD.read_bytes(), list(self.orders)
        for argv in (('renew',), ('renew', 'apply'), ('renew', '--force', 'apply')):
            with self.subTest(argv=argv):
                code, out = self.run_main(*argv)
                self.assertEqual(code, 0)
                self.assertIn('no tailnet DNS name', out)
                self.assertIn('Nothing to renew', out)
                self.assertTrue(self.forwarding())
                self.assertEqual(self.events(mark), [])
                self.assertEqual(self.orders, orders)
                self.assertEqual(V.RECORD.read_bytes(), record)


class LifecycleThirdReviewTests(NameBase):
    def test_status_without_a_dns_name_reports_the_missing_name_and_never_an_absent_forward(self):
        """L3-02: the no-name control has no failed-enable record and still has its TCP forward."""
        self.name_mode()
        status = status_doc()
        status['Self']['DNSName'] = ''
        self.state(status=status)
        mark, record = self.mark(), V.RECORD.read_bytes()
        code, out = self.run_main('status')
        self.assertEqual(code, 1)
        message = 'this machine has no tailnet DNS name (is Tailscale up?)'
        self.assertIn('Mapping            ' + message, out)
        self.assertNotIn('None', out)
        self.assertNotIn('does not forward', out)
        code, out = self.run_main('status', '--json')
        self.assertEqual(code, 1)
        model = json.loads(out)
        self.assertIn(message, model['attention'])
        self.assertFalse(any('does not forward' in item for item in model['attention']))
        self.assertTrue(model['mapping']['enabled'])
        self.assertEqual(model['mapping']['forms'], {'443': 'forward'})
        self.assertTrue(self.forwarding())
        self.assertEqual(self.events(mark), [])
        self.assertEqual(V.RECORD.read_bytes(), record)

    def test_issued_chain_is_installed_without_relaying_gateway_stderr(self):
        self.serve_mode()
        self.names()
        sentinel = os.urandom(24).hex()

        def answer(argv, request, timeout):
            self.assertEqual((argv, timeout), (V.edge_command(), 7300))
            csr = json.loads(request)['params']['csr'].encode('ascii')
            self.assertEqual(json.loads(request), signing_request(csr))
            chain = self.sign(csr)
            return 0, signing_reply(chain), (sentinel + '\nApiKey=' + sentinel).encode()

        for argv in (('enable', 'apply'), ('renew', '--force', 'apply')):
            with self.subTest(argv=argv):
                orders = len(self.orders)
                before = self.current('dev')
                err = StringIO()
                with patch.object(V, 'edge_sign', EDGE_SIGN), patch.object(V, 'run_bounded', side_effect=answer), \
                        patch('sys.stderr', err):
                    code, out = self.run_main(*argv)
                self.assertEqual(code, 0, out)
                self.assertEqual(err.getvalue(), '')
                self.assertNotIn(sentinel, out + err.getvalue() + V.RECORD.read_text())
                self.assertEqual(len(self.orders), orders + 1)
                self.assertNotEqual(self.current('dev'), before)
                self.assertTrue(self.forwarding())
                self.assertTrue(self.unit(UNITS[2])['active'])
                V.check_chain(self.current('dev')['chain'], self.current('dev')['key'], NAME)
                self.assertEqual(self.run_main('renew', 'apply')[0], 0)
                self.assertEqual(len(self.orders), orders + 1, 'the installed chain prevents another order')


class NameStatusTests(NameBase):
    def test_status_shows_the_mode_both_origins_each_certificate_the_units_and_dns(self):
        self.name_mode()
        code, out = self.run_main('status', '--json')
        m = json.loads(out)
        self.assertEqual(code, 0, m['attention'])
        self.assertEqual((m['mode'], m['names'], m['origins']), ('name', [NAME], ['https://' + NAME]))
        self.assertEqual((m['mapping']['form'], m['mapping']['forms'], m['mapping']['forward']),
                         ('forward', {'443': 'forward'}, '127.0.0.1:443'))
        for label, host in (('dev', NAME),):
            cert = m['certificates'][label]
            self.assertEqual((cert['host'], cert['state'], cert['lifetime_days']), (host, 'valid', 90))
            self.assertIn(cert['days_left'], (88, 89, 90))
        self.assertEqual(m['units']['om-browser-tls.socket'],
                         {'known': True, 'loaded': True, 'enabled': True, 'active': True, 'result': 'success'})
        self.assertEqual(m['dns'][NAME]['8.8.8.8'], {'state': 'tailnet', 'answers': [SELF_IPS[0]], 'status': 'NOERROR'})
        code, out = self.run_main('status')
        for line in ('  Mode               name mode: ' + NAME + ' (the TLS terminator serves the private name)',
                     '  Origins            https://' + NAME,
                     '  Mapping            on: https://' + NAME + ' → tcp://127.0.0.1:443 (PROXY v2, '
                     'the TLS terminator)',
                     '  Certificates       private name ' + NAME + ': valid, until ',
                     '  Terminator         om-browser-tls.socket enabled, active; om-browser-tls.service disabled, '
                     'inactive',
                     '  Renewal            om-browser-tls-renew.timer enabled, active',
                     '  Public DNS         ' + NAME + ': 8.8.8.8 → 100.64.0.33 (tailnet); 1.1.1.1 → 100.64.0.33 (tailnet)'):
            self.assertIn(line, out)

    def test_status_flags_the_wildcards_public_answer_with_the_owner_step(self):
        self.name_mode()
        for server in V.RESOLVERS:
            self.dns[(server, 'A')] = ('NOERROR', ['198.51.100.53'])
        code, out = self.run_main('status')
        self.assertEqual(code, 1)
        self.assertIn('  ! ' + NAME + ' must resolve only to this machine\'s tailnet address, and resolves 8.8.8.8 → '
                      f'198.51.100.53; 1.1.1.1 → 198.51.100.53: set A {DNS_LABEL} → 100.64.0.33 in Namecheap '
                      'Advanced DNS, outside your maintenance window', out)
        self.assertEqual(json.loads(self.run_main('status', '--json')[1])['dns'][NAME]['1.1.1.1']['state'], 'public')

    def test_status_takes_the_tailnet_addresses_only_and_flags_any_other(self):
        self.name_mode()
        self.dns[('8.8.8.8', 'AAAA')] = ('NOERROR', [SELF_IPS[1]])
        self.assertEqual(self.run_main('status')[0], 0, 'this machine\'s tailnet IPv6 is fine too')
        self.dns[('1.1.1.1', 'AAAA')] = ('NOERROR', ['2001:db8::1'])
        code, out = self.run_main('status')
        self.assertEqual(code, 1)
        self.assertIn(f'resolves 1.1.1.1 → 100.64.0.33, 2001:db8::1: set A {DNS_LABEL}', out)
        for server in V.RESOLVERS:
            self.dns[(server, 'A')] = self.dns[(server, 'AAAA')] = ('NXDOMAIN', [])
        code, out = self.run_main('status')
        self.assertIn(f'resolves 8.8.8.8 → no address; 1.1.1.1 → no address: set A {DNS_LABEL}', out)

    def test_a_failed_resolver_is_unknown_never_fine(self):
        self.name_mode()
        self.dns[('1.1.1.1', 'A')] = 'fail'
        code, out = self.run_main('status')
        self.assertEqual(code, 1)
        self.assertRegex(out, NAME + r"'s public DNS could not be read through 1\.1\.1\.1 \(.*NO_RESPONSE.*\): unknown, "
                              r'not fine')
        self.assertNotIn('could not be read through 8.8.8.8', out)
        self.assertEqual(json.loads(self.run_main('status', '--json')[1])['dns'][NAME]['1.1.1.1']['state'], 'unknown')

    def test_without_sudo_status_shows_the_expiry_the_last_root_run_recorded(self):
        if os.geteuid() == 0:
            self.skipTest('root reads every folder')
        self.name_mode()
        os.chmod(self.store, 0)
        self.addCleanup(os.chmod, self.store, 0o700)
        code, out = self.run_main('status', '--json')
        m = json.loads(out)
        self.assertEqual(code, 0, m['attention'])
        self.assertEqual(m['certificates']['dev']['state'], 'valid')
        self.assertTrue(m['certificates']['dev']['source'].startswith('recorded '))
        V.RECORD.unlink()
        m = json.loads(self.run_main('status', '--json')[1])
        self.assertEqual(m['certificates']['dev'], {'state': 'unknown', 'host': NAME,
                                                     'reason': 'the certificate store is readable only with sudo'})
        self.assertEqual(m['attention'], [])

    def test_status_flags_what_name_mode_lacks(self):
        self.name_mode()
        self.units({'om-browser-tls.socket': {'enabled': False, 'active': False},
                    'om-browser-tls-renew.timer': {'enabled': True, 'active': False}})
        (self.store / 'dev' / certs.CURRENT).unlink()
        code, out = self.run_main('status')
        self.assertEqual(code, 1)
        for item in ('the terminator (om-browser-tls.socket) is not enabled and running: the origin does not answer; run '
                     + V.ENABLE,
                     'renewal is not scheduled (om-browser-tls-renew.timer is not enabled and running)',
                     'the private name\'s certificate (' + NAME + ') is missing: the terminator cannot serve it; run '
                     + V.RENEW):
            self.assertIn('  ! ' + item, out)
        self.units({'om-browser-tls-renew.service': {'enabled': False, 'active': False, 'result': 'exit-code'}})
        self.assertIn('the last run of om-browser-tls-renew.service failed (exit-code): read journalctl -u '
                      'om-browser-tls-renew.service', self.run_main('status')[1])

    def test_a_systemctl_that_cannot_answer_here_proves_nothing(self):
        self.name_mode()
        self.systemctl_down = True
        code, out = self.run_main('status')
        self.assertEqual(code, 0, out)
        self.assertIn('om-browser-tls.socket unknown (systemctl did not answer here)', out)

    def test_status_flags_a_certificate_close_to_expiry(self):
        self.name_mode()
        with patch.object(V, 'now', return_value=V.now() + __import__('datetime').timedelta(days=80)):
            code, out = self.run_main('status')
        self.assertEqual(code, 1)
        self.assertRegex(out, r'the private name\'s certificate \(' + NAME + r'\) expires in \d+ days and was not renewed')

    def test_status_flags_a_mode_the_settings_no_longer_ask_for(self):
        self.serve_mode()
        self.names()
        code, out = self.run_main('status')
        self.assertEqual(code, 1)
        self.assertIn('the settings name ' + NAME + ', but Tailscale Serve still serves the viewer itself (Serve mode): '
                      'run ' + V.ENABLE, out)
        self.run_main('enable', 'apply')
        self.names(())
        self.assertIn('the settings name no private name, but Tailscale Serve forwards to the terminator (name mode)',
                      self.run_main('status')[1])

    def test_status_names_units_left_on_in_serve_mode(self):
        self.serve_mode()
        self.units({'om-browser-tls.socket': {'enabled': True, 'active': True}})
        code, out = self.run_main('status')
        self.assertEqual(code, 1)
        self.assertIn('! om-browser-tls.socket is on, but Tailscale Serve does not forward to the terminator: run '
                      + V.ENABLE + ', which stops them in Serve mode', out)
        self.assertNotIn('Certificates', out, 'Serve mode shows no certificate row')


def recv_exact(conn, size):
    data = b''
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        if not chunk:
            raise OSError('closed')
        data += chunk
    return data


@unittest.skipIf(shutil.which('openssl') is None, 'openssl is not installed')
class ProbeTests(unittest.TestCase):
    """The terminator's proof against a real TLS server on loopback (a double: PROXY v2 header, SNI, a fixed answer)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = pathlib.Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls._pki_template = PKI(folder / 'pki')
        cls._pairs = {name: tuple(path.name for path in cls._pki_template.pair(name)) for name in (HOST, NAME)}

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix='om-probe-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pki = PKI(self.tmp / 'pki', template=self._pki_template)
        self.chains = {name: tuple(self.pki.dir / path for path in paths) for name, paths in self._pairs.items()}

    def terminator(self, answer=None, *, controller='main'):
        server = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(server.close)
        contexts = {}
        for name, (chain, key) in self.chains.items():
            contexts[name] = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            contexts[name].load_cert_chain(chain, key)
            contexts[name].set_alpn_protocols(['http/1.1'])
        first = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        first.load_cert_chain(*self.chains[HOST])
        first.set_alpn_protocols(['http/1.1'])
        first.sni_callback = lambda sock, name, _: setattr(sock, 'context', contexts[name])
        seen = []

        def serve():
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                with conn, contextlib.suppress(OSError):     # a probe that hangs up early is the probe's failure
                    conn.settimeout(5)
                    head = recv_exact(conn, 16)
                    head += recv_exact(conn, struct.unpack('!H', head[14:16])[0])
                    with first.wrap_socket(conn, server_side=True) as tls:
                        request = b''
                        while b'\r\n\r\n' not in request:
                            chunk = tls.recv(4096)
                            if not chunk:
                                break
                            request += chunk
                        seen.append((head, request, tls.selected_alpn_protocol()))
                        if answer is None:
                            proof = re.search(rb'(?im)^x-om-viewer-probe: ([a-f0-9]+)\r$', request)
                            response = (b'HTTP/1.1 403 Forbidden\r\nX-OM-Viewer-Probe: ' + proof[1]
                                        + b':' + controller.encode() + b'\r\n')
                            tls.sendall(response + b'Content-Length: 0\r\nConnection: close\r\n\r\n')
                        else:
                            tls.sendall(answer)
        threading.Thread(target=serve, daemon=True).start()
        return server.getsockname(), seen

    def der(self, name):
        return V.first_certificate(self.chains[name][0].read_text())

    def test_the_probe_sends_a_proxy_header_then_checks_the_certificate_and_the_uis_403(self):
        address, seen = self.terminator()
        for name in (HOST, NAME):
            self.assertEqual(V.probe(name, name, self.der(name), '100.64.0.10', address=address), 'HTTP/1.1 403 Forbidden')
        head, request, alpn = seen[0]
        self.assertEqual(head[:12], V.PROXY_SIGNATURE)
        self.assertEqual((head[12], head[13], struct.unpack('!H', head[14:16])[0]), (0x21, 0x11, 12))
        # The terminator accepts only a source in Tailscale's ranges: this machine's own tailnet address, which the UI
        # then refuses as this machine (403).
        self.assertEqual((socket.inet_ntoa(head[16:20]), socket.inet_ntoa(head[20:24])), ('100.64.0.10', '100.64.0.10'))
        self.assertEqual(struct.unpack('!H', head[26:28])[0], address[1])
        self.assertTrue(request.startswith(b'GET /browser HTTP/1.1\r\n'), request)
        self.assertIn(b'Host: ' + HOST.encode() + b'\r\n', request)
        self.assertEqual(alpn, 'http/1.1')
        self.assertTrue(seen[1][1].startswith(b'GET /browser HTTP/1.1\r\n'), seen[1][1])
        self.assertIn(b'Host: ' + NAME.encode() + b'\r\n', seen[1][1])
        self.assertEqual(V.proxy_header(('127.0.0.1', 5000), ('127.0.0.1', 443)),
                         b'\r\n\r\n\x00\r\nQUIT\n\x21\x11\x00\x0c\x7f\x00\x00\x01\x7f\x00\x00\x01\x13\x88\x01\xbb')

    def test_another_certificate_or_another_answer_fails_the_probe(self):
        address, _ = self.terminator()
        with self.assertRaisesRegex(ValueError, 'presents another certificate than the installed one'):
            V.probe(HOST, HOST, self.der(NAME), '100.64.0.10', address=address)
        address, _ = self.terminator(answer=b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n')
        with self.assertRaisesRegex(ValueError, "did not answer behind the terminator \\(got 'HTTP/1.1 200 OK'"):
            V.probe(NAME, NAME, self.der(NAME), '100.64.0.10', address=address)

    def test_a_generic_or_stale_403_cannot_prove_the_controller(self):
        for proof in (b'', b'X-OM-Viewer-Probe: ' + b'0' * 32 + b':main\r\n'):
            with self.subTest(proof=proof):
                reply = b'HTTP/1.1 403 Forbidden\r\n' + proof + b'Content-Length: 0\r\n\r\n'
                address, _ = self.terminator(answer=reply)
                with self.assertRaisesRegex(ValueError, 'no fresh proof from the expected controller'):
                    V.probe(NAME, NAME, self.der(NAME), '100.64.0.10', address=address)

    def test_a_fresh_403_from_another_controller_cannot_prove_the_listener(self):
        address, _ = self.terminator(controller='other')
        with self.assertRaisesRegex(ValueError, 'no fresh proof from the expected controller'):
            V.probe(NAME, NAME, self.der(NAME), '100.64.0.10', address=address)

    def test_prove_terminator_asks_each_origin_with_its_port_and_retries_a_starting_service(self):
        store = self.tmp / 'store'
        with patch.object(certs, 'OWNER_UID', os.getuid()), patch.object(V, 'STORE', store):
            for label, name in (('dev', NAME),):
                chain, key = self.chains[name]
                certs.install(label, chain.read_text(), key.read_text(), root=store)
            m = {'origins': ['https://' + NAME + ':8444'],
                 'node': {'host': HOST, 'addresses': ['fd7a:115c:a1e0::1', '100.64.0.10']}}
            calls = []

            def flaky(name, host, expected, source):
                calls.append((name, host, expected, source))
                if len(calls) == 1:
                    raise ConnectionRefusedError('starting')
                return 'HTTP/1.1 403 Forbidden'
            with patch.object(V, 'probe', flaky), patch.object(V.time, 'sleep'):
                self.assertEqual(V.prove_terminator(m), [NAME + ': HTTP/1.1 403 Forbidden'])
            self.assertEqual(calls[1:], [(NAME, NAME + ':8444', self.der(NAME), '100.64.0.10')],
                             'the probe names this machine\'s tailnet IPv4: the terminator refuses any other source')
            with patch.object(V, 'probe', side_effect=ConnectionRefusedError('down')), patch.object(V.time, 'sleep'):
                with self.assertRaisesRegex(ValueError, NAME + ': the terminator does not serve \\(ConnectionRefusedError'):
                    V.prove_terminator(m)
            with self.assertRaisesRegex(ValueError, 'no tailnet IPv4 of this machine'):
                V.prove_terminator(dict(m, node={'host': HOST, 'addresses': ['fd7a:115c:a1e0::1']}))


class EdgeCallTests(unittest.TestCase):
    """The signing call to ce-edge: its exact argv and confinement, only the request on stdin, bounded output and
    time, and plain reasons. No unshare, setpriv or ssh runs here: run_bounded is exercised with harmless children."""

    def test_the_call_has_a_fixed_argv_in_its_own_confinement(self):
        ssh = ['/usr/bin/ssh', '-F', '/etc/ce-edge/client.conf', '-T', '-oBatchMode=yes',
               '-oStrictHostKeyChecking=yes', '-oIdentitiesOnly=yes', '-oIdentityAgent=none',
               '-oForwardAgent=no', '-oForwardX11=no', '-oClearAllForwardings=yes',
               '-oControlMaster=no', '-oControlPath=none', '-oConnectTimeout=10', 'gateway']
        owner = ['/usr/bin/setpriv', '--no-new-privs', f'--reuid={om_core.OWNER}', f'--regid={om_core.OWNER}', '--init-groups',
                 '--inh-caps=-all', '--ambient-caps=-all', '--', '/usr/bin/env', '-i', f'HOME={om_core.HOME}',
                 f'USER={om_core.OWNER}', f'LOGNAME={om_core.OWNER}', 'PATH=/usr/bin']
        head = ['/usr/bin/unshare', '--mount', '--pid', '--fork', '--mount-proc', '--kill-child', '--propagation',
                'private', '--', '/usr/bin/bash', '-c', V.EDGE_SCRIPT, 'om-viewer-cert']
        self.assertEqual(V.edge_command(), head + owner + ssh)
        script = V.EDGE_SCRIPT
        for text in ('set -e;', 'for d in /run/user /run/dbus;', 'mount -t tmpfs', 'mount -t devpts -o newinstance',
                     '/dev/tty* /dev/console', 'mount --bind /dev/null', 'exec /usr/bin/setsid -w "$@"', 'exit 70'):
            self.assertIn(text, script)
        self.assertNotIn('.ssh', script, 'ssh needs the dedicated key, its configuration and the pinned host key')
        self.assertEqual(subprocess.run(['bash', '-n', '-c', script]).returncode, 0)
        as_owner = V.edge_command()[len(head):]
        self.assertFalse({'/usr/bin/bash', 'bash', 'sh', '/bin/sh', '-c'} & set(as_owner), 'no shell runs as the owner')

    def test_stdin_carries_only_the_request_and_stderr_keeps_its_end(self):
        script = ('import sys; data = sys.stdin.buffer.read(); sys.stdout.buffer.write(data.upper()); '
                  'sys.stderr.write("x" * 10000 + "the end")')
        rc, out, err = V.run_bounded([sys.executable, '-B', '-c', script], b'-----begin certificate request-----', 30)
        self.assertEqual((rc, out), (0, b'-----BEGIN CERTIFICATE REQUEST-----'))
        self.assertEqual(len(err), V.SIGN_ERR_KEEP)
        self.assertTrue(err.endswith(b'the end'))
        rc, out, err = V.run_bounded([sys.executable, '-B', '-c', 'import sys; sys.stderr.write("no"); sys.exit(3)'], b'', 30)
        self.assertEqual((rc, out, err), (3, b'', b'no'))

    def gone(self, pidfile):
        for _ in range(50):
            if pidfile.exists() and pidfile.read_text():
                break
            time.sleep(0.02)
        pid = int(pidfile.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_more_than_64_kib_is_refused_and_the_call_stopped(self):
        with tempfile.TemporaryDirectory() as d:
            pidfile = pathlib.Path(d) / 'pid'
            script = ('import os, sys, time; open(sys.argv[1], "w").write(str(os.getpid())); '
                      'sys.stdout.buffer.write(b"-" * 70000); sys.stdout.flush(); time.sleep(60)')
            with self.assertRaisesRegex(ValueError, 'more than 64 KiB; refused'):
                V.run_bounded([sys.executable, '-B', '-c', script, str(pidfile)], b'', 30)
            self.gone(pidfile)

    def test_the_time_limit_stops_the_call(self):
        with tempfile.TemporaryDirectory() as d:
            pidfile = pathlib.Path(d) / 'pid'
            script = 'import os, sys, time; open(sys.argv[1], "w").write(str(os.getpid())); time.sleep(60)'
            began = time.monotonic()
            with self.assertRaisesRegex(ValueError, 'did not answer within .* the call was stopped'):
                V.run_bounded([sys.executable, '-B', '-c', script, str(pidfile)], b'', 1)
            self.assertLess(time.monotonic() - began, 20)
            self.gone(pidfile)

    def test_signing_errors_hide_all_far_end_text(self):
        reasons = ('Request refused.', 'Certificate issued.', 'Unrecognized credential setting.')
        sentinel = os.urandom(24).hex()
        for reason in reasons:
            with self.subTest(reason=reason):
                err = (sentinel + '\nApiKey=' + sentinel + '\nerror: \x1b[31m' + reason + '\x00\x1b[0m\n' + sentinel).encode()
                message = V.edge_failure(2, err)
                self.assertEqual(message, 'Gateway signing failed (exit 2).')
                self.assertNotIn(sentinel, message)
                self.assertNotRegex(message, r'[\x00-\x1f\x7f]')
                # A near-match with arbitrary text must not become a relayed reason.
                self.assertNotIn(sentinel, V.edge_failure(2, ('error: ' + reason + ' ' + sentinel).encode()))

    def test_other_ssh_failures_name_the_protected_configuration_without_remote_text(self):
        sentinel = os.urandom(24).hex()
        for line in (f'Bad owner or permissions on {om_core.HOME}/.ssh/config',
                     f'ssh: Could not resolve hostname {EDGE}: Name or service not known',
                     'kex_exchange_identification: read: Connection reset by peer',
                     'Connection closed by 100.64.0.50 port 22', sentinel):
            with self.subTest(line=line):
                message = V.edge_failure(255, ('ApiKey=' + sentinel + '\n' + line).encode())
                self.assertEqual(message, 'Gateway SSH connection failed. Check the dedicated key and host pin in '
                                 'the protected gateway configuration in /etc/ce-edge/client.conf.')
                self.assertNotIn(sentinel, message)

    def test_success_ignores_all_gateway_stderr(self):
        sentinel = os.urandom(24).hex()
        for line in ('Certificate issued and checked for ' + NAME, 'Permission denied (publickey).', sentinel):
            with self.subTest(line=line), patch('sys.stderr', StringIO()) as err, \
                    patch.object(V, 'run_bounded', return_value=(0, signing_reply(CHAIN), line.encode())) as call:
                self.assertEqual(V.edge_sign(CSR), CHAIN)
                self.assertEqual(err.getvalue(), '')
                self.assertEqual(call.call_count, 1)

    def test_unknown_signing_outcome_is_reported_once_without_an_automatic_retry(self):
        for failure in (OSError('transport interrupted'), ValueError('reply too large')):
            with self.subTest(failure=failure), patch.object(V, 'run_bounded', side_effect=failure) as call, \
                    self.assertRaises(ValueError) as refused:
                V.edge_sign(CSR)
            self.assertEqual(str(refused.exception), UNKNOWN)
            self.assertEqual(call.call_count, 1)

    def test_ssh_failures_distinguish_the_host_key_network_and_authentication(self):
        sentinel = os.urandom(24).hex()
        cases = (('Host key verification failed.', 'Gateway SSH host-key verification failed.', False),
                 ('WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!', 'Gateway SSH host-key verification failed.', False),
                 (f'ssh: connect to host {EDGE} port 22: Connection refused', 'ce-edge is unreachable', False),
                 (f'ssh: connect to host {EDGE} port 22: Connection timed out', 'ce-edge is unreachable', False),
                 (f'Timeout, server {EDGE} not responding.', 'ce-edge is unreachable', False),
                 (DENIED, 'dedicated key (permission denied)', True),
                 ('Connection closed by remote host', 'Gateway SSH connection failed.', False),
                 ('agent: arbitrary error', 'Gateway SSH connection failed.', False))
        for reason, expected, authentication in cases:
            with self.subTest(reason=reason):
                message = V.edge_failure(255, ('ApiKey=' + sentinel + '\n' + sentinel + '\n\x1b[31m' + reason
                                                + '\x00\x1b[0m\n').encode())
                self.assertIn(expected, message)
                self.assertEqual('(permission denied)' in message, authentication)
                self.assertNotIn(sentinel, message)
                self.assertNotRegex(message, r'[\x00-\x1f\x7f]')

    def test_failures_say_what_to_do(self):
        cases = ((255, DENIED.encode(), 'dedicated key and host pin'),
                 (255, b'ssh: connect to host 100.64.0.50 port 22: Connection timed out',
                  'ce-edge is unreachable over SSH'),
                 (255, b'Host key verification failed.',
                  'Gateway SSH host-key verification failed. Check the dedicated key and host pin'),
                 (3, b'refused: The request\'s key must be EC P-256.',
                  'Gateway signing failed (exit 3).'),
                 (2, b'certificate was not installed.', 'Gateway signing failed (exit 2).'),
                 (70, b'om-viewer-cert: cannot hide /run/user', 'confinement failure. Check the local namespace setup.'))
        for rc, err, expected in cases:
            with self.subTest(rc=rc, err=err):
                self.assertIn(expected, V.edge_failure(rc, err))

    def test_an_unrecognised_refusal_cannot_relay_arbitrary_far_end_text(self):
        sentinel = os.urandom(24).hex()
        for rc in (2, 3, 70, 255):
            text = V.edge_failure(rc, ('ApiKey=' + sentinel + '\x00\x1b[31m\n' + 'z' * 10000).encode())
            self.assertNotIn(sentinel, text)
            self.assertNotRegex(text, r'[\x00-\x1f\x7f]')
            self.assertLessEqual(len(text), V.MESSAGE_MAX)
        self.assertEqual('Gateway signing failed (exit 3).', V.edge_failure(3, b'untrusted text'))
        number = str(int.from_bytes(os.urandom(24), 'big'))
        self.assertNotIn(number, V.edge_failure(2, ('error: signing exited ' + number).encode()))

    def test_persistent_renewal_is_ordered_after_the_network_and_tailscaled(self):
        import configparser
        unit = configparser.ConfigParser()
        unit.read(pathlib.Path(__file__).resolve().parents[1] / 'kit/templates/om-browser-tls-renew.service')
        self.assertIn('Wants', unit['Unit'])
        self.assertIn('After', unit['Unit'])
        self.assertIn('network-online.target', unit['Unit']['Wants'].split())
        self.assertEqual(set(unit['Unit']['After'].split()), {'network-online.target', 'tailscaled.service'})

    def test_only_a_pem_chain_for_the_requested_host_is_taken_from_the_gateway(self):
        request = json.dumps(signing_request(CSR), separators=(',', ':')).encode()
        with patch.object(V, 'run_bounded', return_value=(0, signing_reply(CHAIN), b'')) as call:
            self.assertEqual(V.edge_sign(CSR), CHAIN)
        call.assert_called_once_with(V.edge_command(), request, 7300)
        self.assertEqual((V.SIGN_TIMEOUT, V.SIGN_OUT_MAX), (7300, 65536))
        for answer in (b'', CHAIN.encode(), b'Certificate issued\n' + CHAIN.encode(), b'\xff\xfe',
                       signing_reply(CHAIN, 'other.example'), signing_reply(''), signing_reply(None),
                       signing_reply('Certificate issued\n' + CHAIN), signing_reply(CHAIN + 'extra data'),
                       signing_reply(CHAIN + '-----BEGIN PRIVATE KEY-----\n'),
                       b'{"api_version":"ce-edge/v1","ok":false,"result":{}}',
                       signing_reply(CHAIN).replace(b'ce-edge/v1', b'ce-edge/v2'),
                       signing_reply(CHAIN).replace(b'"ok": true', b'"ok": true, "ok": true'),
                       signing_reply(CHAIN).replace(b'"ok": true', b'"ok": true, "error": "private"')):
            with self.subTest(answer), patch.object(V, 'run_bounded', return_value=(0, answer, b'')) as call, \
                    self.assertRaises(ValueError) as refused:
                V.edge_sign(CSR)
            self.assertIn(UNKNOWN, str(refused.exception))
            self.assertNotIn('private', str(refused.exception))
            call.assert_called_once_with(V.edge_command(), request, 7300)
        with patch.object(V, 'run_bounded', return_value=(255, b'', b'Permission denied (publickey).')) as call, \
                self.assertRaisesRegex(ValueError, 'dedicated key') as refused:
            V.edge_sign(CSR)
        self.assertIn(UNKNOWN, str(refused.exception))
        call.assert_called_once_with(V.edge_command(), request, 7300)
        for csr, name in ((b'csr', NAME), (CSR + b'x' * 8192, NAME), (CSR, 'other.example')):
            with self.subTest(name=name), patch.object(V, 'run_bounded') as call, self.assertRaises(ValueError):
                V.edge_sign(csr, name=name)
            call.assert_not_called()


class DoorModeTests(NameBase):
    """Direct door certificate target (`cert_target`) and door-mode status/enable/renew behavior."""

    def setUp(self):
        super().setUp()
        self.door_root = self.tmp / 'door-certs'
        self.door_dir = self.door_root / NAME
        self.patch(V, 'CERT_TARGET_ROOT', self.door_root)

    def set_cert_target(self, target):
        doc = json.loads(self.settings.read_text())
        if target is None:
            doc.pop('cert_target', None)
        else:
            doc['cert_target'] = str(target)
        self.settings.write_text(json.dumps(doc))

    def activate_door(self):
        self.units({
            'om-browser-tls.socket': {'enabled': False, 'active': False},
            'om-browser-tls.service': {'enabled': False, 'active': False},
            V.DOOR_SOCKET: {'enabled': True, 'active': True},
            'om-browser-tls-renew.timer': {'enabled': True, 'active': True},
        })

    def test_old_cert_due_and_door_cert_fresh_keeps_without_ordering(self):
        import datetime

        self.name_mode()
        new_chain, new_key = self.pki.pair(NAME, days=300)
        certs.install_pair(self.door_dir, new_chain.read_text(), new_key.read_text())
        self.set_cert_target(self.door_dir)

        later = V.now() + datetime.timedelta(days=70)
        self.assertEqual(V.certificate_state(self.current('dev')['chain'], NAME, moment=later)['state'], 'due')
        before_orders = list(self.orders)
        with patch.object(V, 'now', return_value=later):
            code, out = self.run_main('renew', 'apply')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.orders, before_orders)
        self.assertRegex(out, NAME + r': kept: \d+ of 300 days left')
        self.assertEqual(certs.pair_current(self.door_dir)['chain'].read_text(), new_chain.read_text())

    def test_door_cert_missing_orders_and_installs_pair(self):
        self.name_mode()
        self.set_cert_target(self.door_dir)
        before_orders = list(self.orders)
        old_version = self.current('dev')['version']

        code, out = self.run_main('renew', 'apply')
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.orders), len(before_orders) + 1)
        self.assertIn('renewed through ce-edge (there is none)', out)
        pair = certs.pair_current(self.door_dir)
        self.assertIsNotNone(pair)
        self.assertEqual(stat.S_IMODE(self.door_dir.lstat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(pair['chain'].lstat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(pair['key'].lstat().st_mode), 0o600)
        V.check_chain(pair['chain'], pair['key'], NAME)
        self.assertEqual(self.current('dev')['version'], old_version)

        code2, out2 = self.run_main('renew', 'apply')
        self.assertEqual((code2, len(self.orders)), (0, len(before_orders) + 1))
        self.assertRegex(out2, NAME + r': kept: \d+ of 90 days left')

    def test_install_pair_cutoff_between_renames_and_write_failure(self):
        self.name_mode()
        orig_chain, orig_key = self.pki.pair(NAME)
        orig_chain_text, orig_key_text = orig_chain.read_text(), orig_key.read_text()
        certs.install_pair(self.door_dir, orig_chain_text, orig_key_text)
        self.set_cert_target(self.door_dir)

        other_chain, other_key = self.pki.pair(NAME)
        real_stage = certs._stage_file

        def fail_chain_stage(directory, name, text):
            if name == certs.CHAIN:
                raise OSError(28, 'No space left on device')
            return real_stage(directory, name, text)

        with patch.object(certs, '_stage_file', fail_chain_stage):
            with self.assertRaises(OSError):
                certs.install_pair(self.door_dir, other_chain.read_text(), other_key.read_text())
        self.assertEqual((self.door_dir / certs.KEY).read_text(), orig_key_text)
        self.assertEqual((self.door_dir / certs.CHAIN).read_text(), orig_chain_text)
        self.assertEqual(sorted(p.name for p in self.door_dir.iterdir()), [certs.CHAIN, certs.KEY])

        before_orders = list(self.orders)
        real_replace = os.replace

        def fail_chain_replace(src, dst):
            if pathlib.Path(dst) == self.door_dir / certs.CHAIN:
                raise OSError(5, 'Input/output error')
            return real_replace(src, dst)

        with patch.object(os, 'replace', fail_chain_replace):
            with self.assertRaisesRegex(ValueError, 'installing the certificate ce-edge issued for ' + re.escape(NAME) + ' failed'):
                self.run_main('renew', '--force', 'apply')
        self.assertEqual(len(self.orders), len(before_orders) + 1)
        self.assertIsNotNone(V.take_pending(NAME))
        with self.assertRaises(ValueError):
            V.check_chain(self.door_dir / certs.CHAIN, self.door_dir / certs.KEY, NAME)

        code, out = self.run_main('renew', 'apply')
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.orders), len(before_orders) + 1)
        self.assertIn('installed the certificate ce-edge had issued earlier (no new order)', out)
        self.assertIsNone(V.take_pending(NAME))
        V.check_chain(self.door_dir / certs.CHAIN, self.door_dir / certs.KEY, NAME)

    def test_wrong_cert_target_is_refused(self):
        self.name_mode()
        self.set_cert_target(self.tmp / 'elsewhere' / NAME)
        with self.assertRaisesRegex(ValueError, 'cert_target for ' + re.escape(NAME) + ' must be'):
            self.run_main('status')

    def test_door_status_recognizes_gateway_door_and_enable_refuses(self):
        self.name_mode()
        chain, key = self.pki.pair(NAME)
        certs.install_pair(self.door_dir, chain.read_text(), key.read_text())
        self.set_cert_target(self.door_dir)
        self.activate_door()

        code, out = self.run_main('status')
        self.assertEqual(code, 0, out)
        self.assertIn('door mode: ' + NAME, out)
        self.assertIn('Door               gateway-door.socket enabled, active', out)
        self.assertNotIn('om-browser-tls.socket', out)
        self.assertNotIn('  ! ', out)

        for argv in (('enable',), ('enable', 'apply')):
            with self.subTest(argv=argv), self.assertRaisesRegex(Refused, 'gateway-door\\.socket'):
                self.run_main(*argv)

        self.units({
            V.DOOR_SOCKET: {'enabled': False, 'active': False},
            'om-browser-tls-renew.timer': {'enabled': False, 'active': False},
        })
        code, out = self.run_main('status')
        self.assertEqual(code, 1, out)
        self.assertIn('the door (gateway-door.socket) is not enabled and running', out)
        self.assertIn('renewal is not scheduled (om-browser-tls-renew.timer is not enabled and running)', out)
        self.assertNotIn(V.ENABLE, out)

    def test_door_mode_status_ignores_historical_failed_enable_record(self):
        self.name_mode()
        chain, key = self.pki.pair(NAME)
        certs.install_pair(self.door_dir, chain.read_text(), key.read_text())
        self.set_cert_target(self.door_dir)
        self.activate_door()
        V.write_record(enable={'at': '2026-01-01T00:00:00+00:00', 'ok': False, 'message': 'earlier failure', 'mode': 'name'})

        code, out = self.run_main('status')
        self.assertEqual(code, 0, out)
        self.assertNotIn('the last enable failed', out)

    def test_cert_target_without_names_stays_in_serve_mode(self):
        self.serve_mode()
        self.set_cert_target(self.door_dir)

        code, out = self.run_main('status')
        self.assertEqual(code, 0, out)
        self.assertIn('Serve mode', out)
        self.assertNotIn('door mode', out)
        self.assertNotIn('gateway-door.socket', out)
        self.assertNotIn('  ! ', out)

    def test_door_mode_renew_messages_omit_old_store_and_enable(self):
        self.name_mode()
        chain, key = self.pki.pair(NAME)
        certs.install_pair(self.door_dir, chain.read_text(), key.read_text())
        self.set_cert_target(self.door_dir)
        self.activate_door()
        self.state(serve=json.loads(json.dumps(OTHER)))

        code, out = self.run_main('renew', 'apply')
        self.assertEqual(code, 0, out)
        self.assertNotIn('not mapped yet', out)
        self.assertNotIn(str(self.store), out)
        self.assertNotIn(V.ENABLE, out)

        self.sign_error = 'gateway offline'
        with self.assertRaises(ValueError) as err:
            self.run_main('renew', '--force', 'apply')
        self.assertIn('The door keeps serving the installed certificates.', str(err.exception))
        self.assertNotIn(V.ENABLE, str(err.exception))
        self.assertNotIn('The terminator keeps serving', str(err.exception))

    def test_settings_change_during_signing_retains_pending_and_avoids_legacy_store(self):
        self.name_mode()
        self.set_cert_target(self.door_dir)
        old_version = self.current('dev')['version']

        def sign_and_remove_target(csr):
            chain = self.sign(csr)
            self.set_cert_target(None)
            return chain

        with patch.object(V, 'edge_sign', sign_and_remove_target):
            with self.assertRaisesRegex(ValueError, 'cert_target changed during renewal'):
                self.run_main('renew', 'apply')
        self.assertIsNotNone(V.take_pending(NAME))
        self.assertEqual(self.current('dev')['version'], old_version)
        self.assertIsNone(certs.pair_current(self.door_dir))

        orders_after_first = len(self.orders)
        self.set_cert_target(self.door_dir)
        code, out = self.run_main('renew', 'apply')
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.orders), orders_after_first)
        self.assertIn('installed the certificate ce-edge had issued earlier (no new order)', out)
        self.assertIsNotNone(certs.pair_current(self.door_dir))

        valid_settings = self.settings.read_text()

        def sign_and_corrupt_settings(csr):
            chain = self.sign(csr)
            self.settings.write_text('{not-valid-json')
            return chain

        with patch.object(V, 'edge_sign', sign_and_corrupt_settings):
            with self.assertRaisesRegex(ValueError, 'viewer settings became unusable during renewal'):
                self.run_main('renew', '--force', 'apply')
        self.assertIsNotNone(V.take_pending(NAME))
        self.assertEqual(self.current('dev')['version'], old_version)

        orders_after_second = len(self.orders)
        self.settings.write_text(valid_settings)
        code, out = self.run_main('renew', 'apply')
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.orders), orders_after_second)
        self.assertIn('installed the certificate ce-edge had issued earlier (no new order)', out)
        self.assertIsNone(V.take_pending(NAME))

    def test_door_mode_disable_refuses_without_touching_timer_or_mappings(self):
        self.name_mode()
        chain, key = self.pki.pair(NAME)
        certs.install_pair(self.door_dir, chain.read_text(), key.read_text())
        self.set_cert_target(self.door_dir)
        self.activate_door()
        self.state(serve=json.loads(json.dumps(OTHER)))

        for argv in (('disable',), ('disable', 'apply')):
            with self.subTest(argv=argv):
                mark = self.mark()
                with self.assertRaisesRegex(Refused, 'gateway-door\\.socket'):
                    self.run_main(*argv)
                self.assertEqual(self.events(mark), [])
                self.assertTrue(self.unit('om-browser-tls-renew.timer')['active'])
                self.assertTrue(self.unit(V.DOOR_SOCKET)['active'])

    def test_unprivileged_status_tags_certificate_readback_by_target(self):
        self.name_mode()
        self.set_cert_target(self.door_dir)
        with patch.object(V, 'store_readable', return_value=False):
            status = V.model()
            self.assertEqual(status['certificates']['dev']['state'], 'unknown')
            code, plan_out = self.run_main('renew')
            self.assertEqual(code, 0, plan_out)
            self.assertNotIn('keep the certificate', plan_out)
            self.assertIn('now: unknown', plan_out)

        code, out = self.run_main('renew', 'apply')
        self.assertEqual(code, 0, out)
        recorded = json.loads(V.RECORD.read_text())['certificates']['dev']
        self.assertEqual(recorded['cert_target'], str(self.door_dir))
        with patch.object(V, 'store_readable', return_value=False):
            self.assertEqual(V.model()['certificates']['dev']['state'], 'valid')

        self.set_cert_target(None)
        with patch.object(V, 'store_readable', return_value=False):
            self.assertEqual(V.model()['certificates']['dev']['state'], 'unknown')

    def test_invalid_cert_target_refuses_renew_instead_of_serve_noop(self):
        self.name_mode()
        for bad in ('relative/path', str(self.door_root / '..' / 'other')):
            self.set_cert_target(bad)
            for argv in (('renew',), ('renew', 'apply')):
                with self.subTest(bad=bad, argv=argv):
                    with self.assertRaisesRegex(Refused, 'settings file is not usable'):
                        self.run_main(*argv)

    def test_door_mode_address_change_guidance_does_not_recommend_enable(self):
        self.name_mode()
        chain, key = self.pki.pair(NAME)
        certs.install_pair(self.door_dir, chain.read_text(), key.read_text())
        self.set_cert_target(self.door_dir)
        self.activate_door()
        status = self.state()['status']
        status['Self']['TailscaleIPs'] = list(SELF_IPS) + ['100.64.0.99']
        self.state(status=status)

        code, out = self.run_main('status')
        self.assertEqual(code, 1, out)
        self.assertIn('update ' + str(self.settings), out)
        self.assertNotIn(V.ENABLE, out)

    def test_enable_readback_ignores_mid_enable_cert_target_addition(self):
        self.name_mode()
        real_record = V.record_certificates
        real_state = V.certificate_state
        injected = []

        def record_with_target_edit(*args, **kwargs):
            def state_and_add_target(path, name):
                if not injected:
                    self.set_cert_target(self.door_dir)
                    injected.append(str(path))
                return real_state(path, name)

            with patch.object(V, 'certificate_state', side_effect=state_and_add_target):
                return real_record(*args, **kwargs)

        with patch.object(V, 'record_certificates', side_effect=record_with_target_edit):
            code, out = self.run_main('enable', 'apply')
        self.assertEqual(code, 0, out)
        self.assertEqual(len(injected), 1)
        self.assertNotIn('  ! ', out)
        recorded = json.loads(V.RECORD.read_text())['certificates']['dev']
        self.assertNotIn('cert_target', recorded)
        with patch.object(V, 'store_readable', return_value=False):
            self.assertEqual(V.model()['certificates']['dev']['state'], 'unknown')

    def test_invalid_settings_refuses_renew_even_when_tailnet_host_is_missing(self):
        self.name_mode()
        status = status_doc()
        status['Self']['DNSName'] = ''
        self.state(status=status)
        for case, corrupt in (('invalid_cert_target', lambda: self.set_cert_target('relative/path')),
                              ('broken_json', lambda: self.settings.write_text('{not-json'))):
            corrupt()
            for argv in (('renew',), ('renew', 'apply')):
                with self.subTest(case=case, argv=argv):
                    with self.assertRaisesRegex(Refused, 'settings file is not usable'):
                        self.run_main(*argv)


if __name__ == '__main__':
    unittest.main()
