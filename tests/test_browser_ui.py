"""OM Browser's private UI (om_browser_ui), mocked: the real server on a Unix socket in a temporary folder, a
fake controller facade, a fake TigerVNC speaking RFB 3.8, and raw HTTP and WebSocket clients.

What must hold: only peer uid 0 and the configured owner login are served; pages, API calls and WebSockets
need the session cookie, the CSRF header and the origin as documented; every answer carries the security
headers; the RFB proxy forwards input only while the owner holds control, asked per message, and closes a
viewer that sends anything unknown; uploads stream and downloads never leave the folder; Password Manager
values appear only in a reveal answer, never in logs, error answers, other answers or the events stream.
Nothing of this machine is read: sockets, folders and settings are in the test folder.
"""
import asyncio
import base64
import contextlib
import gzip
import hashlib
import json
import logging
import os
import pathlib
import re
import socket
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from html import unescape
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import Mock, patch

import support  # noqa: F401  (kit/lib on the path)
from support import ROOT
import importlib.util
import om_core
import om_ws
import om_browser_ui
from om_browser_ui import rfb, server, settings as ui_settings, web
import om_browser_instances as instances
import zlib
from om_browser_ctl.control import Control, Session
from om_browser_ctl.facade import UiFacade
from om_browser_ctl.peers import Principal

GATEWAY = om_core.EDGE_HOST or 'test-gateway'


def setUpModule():
    """Exercise both kit machines even when the deployment has no gateway."""
    gateway = dict(om_core._DEPLOY['gateway'], enabled=True, host=GATEWAY, lan=om_core.EDGE_LAN or '192.0.2.21')
    unittest.enterModuleContext(patch.object(om_core, '_DEPLOY', dict(om_core._DEPLOY, gateway=gateway)))
    unittest.enterModuleContext(patch.object(om_core, 'EDGE_HOST', GATEWAY))
    unittest.enterModuleContext(patch.object(om_core, 'EDGE_LAN', gateway['lan']))
    unittest.enterModuleContext(patch.object(om_core, 'HOSTS', dict(om_core.HOSTS, edge=GATEWAY)))
    # Compute the import-time lists with the real settings module without replacing
    # Source and Invalid, which the server and other tests already imported.
    spec = ui_settings.__spec__
    configured = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(configured)
    for module in (ui_settings, server):
        unittest.enterModuleContext(patch.multiple(
            module, KIT_PEERS=configured.KIT_PEERS, KIT_MACHINES=configured.KIT_MACHINES))


LOGIN = 'owner@example.com'
HOST = 'dev.example.ts.net'
ORIGIN = 'https://' + HOST
SENTINEL = 'S3NT1NEL-pw-é-never-shown'
SENTINEL_CODE = '918273'
ACCOUNT = '/personal/example/demo/'
#: The client address Tailscale Serve writes for the owner's device, a tailnet peer; not one of this machine's own.
PEER = '100.64.0.3'
#: What a stand-in `tailscale whois` names for the owner's device: untagged, the owner's, not one of the kit's machines.
OWNER_NODE = {'name': 'owners-phone.tail0000.ts.net.', 'hostname': "Owner's phone", 'tags': [], 'login': LOGIN}
SETTINGS = {'schema_version': 1, 'owner_login': LOGIN, 'origin': ORIGIN, 'port': 443, 'frame_ancestors': [],
            'self_addresses': ['100.64.0.10', 'fd7a:115c:a1e0::1', '127.0.0.1', '::1'],
            'refused_peers': {GATEWAY: ['100.64.0.16']}}
SERVER_INIT = struct.pack('>HH', 1024, 768) + bytes(16) + struct.pack('>I', 4) + b'ce47'
UI = ROOT / 'kit' / 'browser' / 'ui'
#: The Passwords page's ids (om_pm_store's forms), a proposal's old password and its nonce (which never reaches a page).
ACCOUNT_ID = '6c1e1c1e-0000-4000-8000-000000000001'
ENTRY_OLD, ENTRY_NEW = 'e000000000000001a', 'e000000000000002b'
PROPOSAL_ID, ITEM_ID = 'p00000000000000a1', 'r00000000000000b2'
SENTINEL_OLD = 'S3NT1NEL-old-pw-ü-never-logged'
NONCE = '4e4f4e43452d6e657665722d73686f77'
#: While a list, every path this process opens for writing, however it opens it: the import's body must never reach
#: a file (R3). An audit hook sees every open, also one of a file written and removed again before a scan could look.
WRITES = None
WRITING = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
FILE_ACCESSES = None


def _audit(event, args):
    if (FILE_ACCESSES is not None and event in ('open', 'os.listdir', 'os.scandir')
            and isinstance(args[0], (str, bytes, os.PathLike))):
        FILE_ACCESSES.append(pathlib.Path(os.fsdecode(args[0])))
    if event == 'open' and WRITES is not None and isinstance(args[0], (str, bytes, os.PathLike)):
        path, mode, flags = args
        if (isinstance(mode, str) and set(mode) & set('wax+')) or (isinstance(flags, int) and flags & WRITING):
            WRITES.append(os.fsdecode(path))


sys.addaudithook(_audit)


def shown(raw) -> str:
    """A JSON answer's text as a page reads it. The server escapes é (json.dumps), so a search of the raw bytes
    for SENTINEL would never find it."""
    return json.dumps(json.loads(raw), ensure_ascii=False)


class Coded(Exception):
    """What a facade error looks like: a code word, and a message that must never reach a page."""

    def __init__(self, code):
        super().__init__('refused with ' + SENTINEL)
        self.code = code


class FakeFacade:
    def __init__(self, downloads: pathlib.Path):
        self.dir = downloads
        self.control = False
        self.control_script = None          # a list of answers consumed by owner_has_control, then self.control
        self.calls = []
        self.queue = asyncio.Queue()
        self.uploads = []
        self.first_chunk = asyncio.Event()
        self.download_override = None
        self.writes = []
        self.submitted = []
        self.saves = []
        self.fills = []
        self.pm_calls = []

    async def status(self):
        """The controller's status shape (om_browser_ctl.server.Controller.status), with value-shaped keys added."""
        return {'controller': {'version': '1', 'since': '2026-10-14T09:00:00+00:00', 'pid': 4242},
                'browser': {'version': '154.0.8037.97', 'pages': 2, 'open_dialogs': [], 'value': SENTINEL},
                'engine': {'state': 'connected', 'detail': '', 'blocking_pages': []},
                'key_store': {'backend': 'secret-service', 'detail': 'observed', 'values': {'0': 1}},
                'control': {'epoch': 7, 'epoch_reason': 'resume', 'mode': 'agents', 'mode_since': None,
                            'mode_by': None, 'credential_flow': None,
                            'lease': {'session': 's3', 'principal': 'orca_agent', 'label': 'codex term_1',
                                      'purpose': 'checkout flow', 'since': '2026-10-14T10:00:00+00:00',
                                      'expires_in_s': 40, 'credential_flow': False, 'secret': SENTINEL}},
                'auth_waits': [{'request_id': 'r1', 'kind': 'code', 'state': 'pending', 'reply': SENTINEL_CODE}],
                'downloads': {'folder': str(self.dir), 'tracked': 1, 'in_progress': 0},
                'extensions': {'registered': [], 'errors': {}}, 'sessions': [], 'events': 12}

    async def subscribe(self):
        while True:
            yield await self.queue.get()

    async def owner_has_control(self):
        self.calls.append('owner_has_control')
        if self.control_script:
            return self.control_script.pop(0)
        return self.control

    async def takeover(self, confirm=False):
        self.calls.append('takeover')
        if confirm:
            self.calls.append(('takeover_confirmed', True))
        self.control = True
        return {'epoch': 8}

    async def answer_request(self, request_id, answer):
        self.calls.append(('answer_request', request_id, answer))
        return {'epoch': 8}

    async def resume(self):
        self.calls.append('resume')
        self.control = False
        return {'epoch': 9}

    async def stop_agents(self):
        self.calls.append('stop_agents')
        return {'epoch': 10, 'stopped': True}

    async def viewer_open(self):
        return object()

    async def viewer_close(self, viewer):
        pass

    async def viewer_report(self, viewer, event, visible, focused):
        return {'epoch': 8, 'owner_has_control': self.control}

    async def downloads(self):
        return [{'name': 'report.pdf', 'size': 5, 'state': 'complete', 'completed_at': '2026-10-14T10:00:00Z'}]

    async def download_path(self, name):
        self.calls.append(('download_path', name))
        if self.download_override is not None:
            return self.download_override
        path = self.dir / name
        return str(path) if os.path.lexists(path) else None

    async def accept_upload(self, filename, chunks, size_hint):
        self.calls.append(('accept_upload', filename, size_hint, type(chunks).__name__))
        data, count = bytearray(), 0
        try:
            async for chunk in chunks:
                data += chunk
                count += 1
                self.first_chunk.set()
        except Exception:
            # As the controller's facade does (om_browser_ctl.facade): the body ended early, nothing is kept, and the
            # refusal is `partial`.
            self.uploads.append(('interrupted', filename, len(data)))
            raise Coded('partial') from None
        final = self.dir / filename
        final.write_bytes(bytes(data))
        self.uploads.append(('complete', filename, len(data), count))
        return str(final)

    async def auth_waits(self):
        return [{'request_id': 'r1', 'kind': 'code', 'state': 'pending', 'service_label': 'GitHub',
                 'value': SENTINEL_CODE}]

    async def submit_auth_input(self, request_id, value):
        self.submitted.append((request_id, value))
        if request_id == 'gone':
            raise Coded('expired')
        return {'state': 'delivered', 'code': SENTINEL_CODE}

    async def pm_tree(self):
        return {'source': {'partition': 'prod', 'generation': 9}, 'fetched_at': '2026-10-14T10:00:00Z', 'complete': True,
                'partial_reasons': [{'reason': 'adoption_partial'}], 'accounts': [
                    {'id': '6c1e1c1e-0000-4000-8000-000000000001', 'path': ACCOUNT, 'label': 'Demo', 'service': 'Example',
                     'username': 'demo', 'site': 'example.com', 'origins': ['https://example.com', {'value': SENTINEL}],
                     'login_url': None, 'auth': 'password', 'idp_account': None, 'has_note': True,
                     'default': 'e000000000000000a', 'default_confirmed': True, 'revision': 3,
                     'versions': {'ACCOUNT': 1, 'PASSWORD': 3, 'TOTP_SEED': 2}, 'names': ['EXAMPLE_DEMO'],
                     'record': {'label': 'Demo', 'value': SENTINEL}, 'note': SENTINEL,
                     'totp': {'has_seed': True, 'auto': False, 'seed': SENTINEL},
                     'sync': {'marked': True, 'state': 'synced', 'last': {'outcome': 'updated', 'at': None,
                                                                      'pending': False, 'future': SENTINEL}},
                     'last_use': {'at': '2026-10-14T09:00:00Z', 'principal': 'owner_ui', 'op': 'fill'},
                     'history': [{'id': 'e000000000000000a', 'source': 'import', 'added_at': '2026-10-14T08:00:00Z',
                                  'added_by': {'source': 'import'}, 'default': True, 'value': SENTINEL,
                                  'last_login': {'at': '2026-10-14T09:00:00Z', 'outcome': 'success',
                                                 'principal': 'owner_ui'}}],
                     'cert_exceptions': [{'host': 'nas.lan', 'sha256': 'a' * 64, 'error': None, 'accepted_at': None,
                                          'accepted_by': {'principal': 'controller', 'on_behalf': 'owner_ui',
                                                          'label': 'LAN', 'future': SENTINEL}}]}],
                'backup': {'pending_changes': 2, 'generation': 9}, 'removed_count': 10,
                'proposals': [{'id': 'p000000000000000a', 'state': 'pending', 'kind': 'switch',
                               'account': {'label': 'Demo', 'path': ACCOUNT}, 'old_value': SENTINEL}],
                'unresolved_writes': [{'id': 'j1', 'status': 'unknown', 'action': 'set', 'accounts': [ACCOUNT],
                                       'field': 'PASSWORD', 'step': 'set', 'time': '2026-10-14T09:00:00Z'}]}

    async def pm_get(self, account, field):
        self.calls.append(('pm_get', account, field))
        if account != ACCOUNT:
            raise Coded('absent')
        return {'value': SENTINEL}

    # The viewer's Password Manager panel (om_browser_ctl.facade: native.owner_offers, owner_confirm, fill.OwnerFill), with
    # value-shaped keys the server must drop.
    async def pm_offers(self):
        return {'offers': [{'offer_id': 'O1', 'frame_origin': 'https://example.com', 'username': 'demo', 'state': 'open',
                            'login': 'success', 'action': 'update', 'password': SENTINEL,
                            'update': [{'account_id': 'A1', 'label': 'Demo', 'path': ACCOUNT, 'password_version': 3}],
                            'create': {'path': '/web/example-com/demo/', 'label': 'example.com (demo)'}}]}

    async def pm_offer_save(self, request):
        self.saves.append(dict(request))
        if request.get('expected_version') == 99:
            raise Coded('conflict')
        return {'outcome': 'updated', 'account_id': 'A1', 'value': SENTINEL}

    async def pm_offer_dismiss(self, offer_id):
        self.calls.append(('pm_offer_dismiss', offer_id))
        if offer_id == 'gone':
            raise Coded('no_offer')
        return {}

    async def fill_tabs(self):
        return [{'tab': 'T1', 'origin': 'https://example.com', 'title': 'Sign in', 'value': SENTINEL}]

    async def fill_accounts(self, tab):
        self.calls.append(('fill_accounts', tab))
        return {'tab': tab, 'origin': 'https://example.com', 'document': 'L1', 'epoch': 7,
                'login_origins': ['https://example.com'],
                'accounts': [{'account_id': 'A1', 'label': 'Demo', 'username': 'demo', 'password': SENTINEL}]}

    async def fill_login(self, tab, account_id, epoch, document):
        self.fills.append((tab, account_id, epoch, document))
        if epoch != 7:
            raise Coded('control_changed')
        return {'tab': tab, 'origin': 'https://example.com', 'filled': ['username', 'password'], 'submitted': False,
                'value': SENTINEL}

    async def pm_write(self, request):
        self.writes.append(dict(request))
        if request.get('action') == 'set' and request.get('expected_version') == 99:
            raise Coded('conflict')
        return {'action': request['action'], 'account': request['account'], 'verified': True,
                'values_emitted': False, 'version': 4, 'value_b64': request.get('value_b64')}

    # The Passwords page (PES #149 R18): om_browser_ctl.facade's answers, each with value-shaped keys the server must
    # drop, except the value and proposal answers, which carry exactly their values.
    async def pm_search(self, query):
        self.pm_calls.append(('pm_search', query))
        return {'accounts': [{'id': ACCOUNT_ID, 'path': ACCOUNT, 'label': 'Demo', 'has_note': True, 'note': SENTINEL}],
                'matched': {ACCOUNT_ID: ['note']}}

    async def pm_value(self, account, field, entry):
        self.pm_calls.append(('pm_value', account, field, entry))
        if account not in (ACCOUNT, ACCOUNT_ID):
            raise Coded('absent')
        return {'value': SENTINEL, 'field': field, 'entry': entry or ENTRY_OLD, 'default': entry in (None, ENTRY_OLD)}

    async def pm_pending(self):
        self.pm_calls.append(('pm_pending',))
        return {'proposals': 2, 'nonce': NONCE}

    async def pm_audit(self, account, limit):
        self.pm_calls.append(('pm_audit', account, limit))
        return {'entries': [{'at': '2026-10-16T05:00:00Z', 'principal': 'hermes', 'op': 'pm.confirm', 'outcome': 'ok',
                             'channel': 'telegram', 'account': ACCOUNT_ID, 'value': SENTINEL}]}

    async def pm_removed(self):
        self.pm_calls.append(('pm_removed',))
        return {'items': [{'item': ITEM_ID, 'kind': 'entry', 'account': {'id': ACCOUNT_ID, 'path': ACCOUNT},
                           'entry': {'id': ENTRY_OLD, 'source': 'import', 'value': SENTINEL},
                           'removed_at': '2026-10-15T05:00:00Z', 'purge_after': '2026-11-14T05:00:00Z'}]}

    async def pm_sync(self, account, action):
        self.pm_calls.append(('pm_sync', account, action))
        return {'account': account, 'outcome': 'added', 'changed': {'password': True, 'fields': []},
                'versions': {'before': {'PASSWORD': None}, 'after': {'PASSWORD': 1}}, 'password': SENTINEL}

    async def pm_sync_bulk(self, accounts, action):
        self.pm_calls.append(('pm_sync_bulk', list(accounts), action))
        return {'action': action, 'results': [{'account': a, 'ok': i != 1, **({'result': {'outcome': 'unchanged',
                'value': SENTINEL}} if i != 1 else {'code': 'rate_limited'})} for i, a in enumerate(accounts)]}

    async def pm_import(self, mode, chunks, preview_sha256):
        import om_pm_api
        data, count = bytearray(), 0
        async for chunk in chunks:
            if len(data) + len(chunk) > om_pm_api.MAX_CSV:
                raise Coded('too_large')
            data += chunk
            count += 1
        self.pm_calls.append(('pm_import', mode, bytes(data), count, preview_sha256, type(chunks).__name__))
        return {'mode': mode, 'csv_sha256': hashlib.sha256(data).hexdigest(), 'reading': 'header',
                'counts': {'records': 3, 'rows_valid': 2, 'rows_refused': 1, 'accounts_new': 1}, 'values_emitted': False,
                'refused': [{'row': 3, 'reason': 'bad_quoting'}], 'csv_b64': base64.b64encode(data).decode()}

    # Private-host certificate exceptions (PES #149 R12 c): metadata only, with a value-shaped key the server drops.
    async def pm_cert_list(self):
        self.pm_calls.append(('pm_cert_list',))
        return {'accounts': [{'id': ACCOUNT_ID, 'path': ACCOUNT, 'label': 'NAS', 'alias': 'password-manager-dev',
                              'partition': 'dev', 'cert_exceptions': [{'host': '192.168.99.20', 'sha256': 'a' * 64}],
                              'password': SENTINEL, 'note': SENTINEL}]}

    async def cert_tabs(self):
        self.pm_calls.append(('cert_tabs',))
        return {'tabs': [{'tab': 'TAB1', 'host': '192.168.99.20', 'sha256': 'a' * 64, 'error': 'net::ERR_CERT_AUTHORITY_INVALID',
                          'private': True, 'accounts': [{'alias': 'password-manager', 'id': ACCOUNT_ID, 'label': 'NAS',
                                                         'path': ACCOUNT, 'username': 'user1', 'password': SENTINEL}]}]}

    async def cert_accept(self, tab, account):
        self.pm_calls.append(('cert_accept', tab, account))
        return {'host': '192.168.99.20', 'sha256': 'a' * 64, 'account': {'id': account, 'label': 'NAS'},
                'accepted': 'added', 'proceeded': True, 'why': 'proceeded', 'page_shown': True, 'value': SENTINEL}

    async def pm_cert_revoke(self, account, host):
        self.pm_calls.append(('pm_cert_revoke', account, host))
        return {'action': 'revoke', 'account_id': account, 'host': host, 'removed': 1, 'values_emitted': False,
                'value_b64': SENTINEL}

    async def pm_proposal_card(self, proposal):
        self.pm_calls.append(('pm_proposal_card', proposal))
        if proposal != PROPOSAL_ID:
            raise Coded('absent')
        return {'proposal': {'id': proposal, 'state': 'pending', 'kind': 'switch', 'binding': {'nonce': NONCE},
                             'nonce': NONCE, 'account': {'id': ACCOUNT_ID, 'label': 'Demo', 'username': 'user1'},
                             'old_entry': ENTRY_OLD, 'new_entry': ENTRY_NEW, 'proposer': {'principal': 'hermes'},
                             'expires_at': '2026-10-16T05:15:00Z'},
                'old': {'entry': ENTRY_OLD, 'value': SENTINEL_OLD}, 'new': {'entry': ENTRY_NEW, 'value': SENTINEL}}

    async def pm_confirm(self, proposal, decision, shown):
        self.pm_calls.append(('pm_confirm', proposal, decision, dict(shown)))
        if shown['old_entry'] != ENTRY_OLD:
            raise Coded('binding_mismatch')
        return {'state': 'applied' if decision == 'confirm' else 'declined', 'account': ACCOUNT_ID, 'revision': 5,
                'sync': None, 'nonce': NONCE}


class FakeVNC:
    """TigerVNC as far as the proxy can tell: RFB 3.8, security type None, the proxy's own clipboard negotiation,
    then it records what arrives."""

    def __init__(self, path):
        self.path = path
        self.clients = []
        self.arrived = asyncio.Event()

    async def start(self):
        self.server = await asyncio.start_unix_server(self.handle, path=str(self.path))

    async def stop(self):
        self.server.close()
        for c in self.clients:
            c['writer'].close()
        await self.server.wait_closed()

    async def handle(self, reader, writer):
        c = {'writer': writer, 'received': bytearray(), 'handshake': b'', 'negotiation': b'', 'ready': asyncio.Event()}
        self.clients.append(c)
        try:
            writer.write(b'RFB 003.008\n')
            await writer.drain()
            c['handshake'] += await reader.readexactly(12)
            writer.write(b'\x01\x01')
            await writer.drain()
            c['handshake'] += await reader.readexactly(1)
            writer.write(b'\x00\x00\x00\x00')
            await writer.drain()
            c['handshake'] += await reader.readexactly(1)
            writer.write(SERVER_INIT)
            await writer.drain()
            # Bounded: a proxy that stops sending it fails the tests that wait on ready, never hangs them (R447A-1).
            c['negotiation'] = await asyncio.wait_for(reader.readexactly(len(rfb.NEGOTIATION)), 5)
            c['ready'].set()
            while True:
                data = await reader.read(65536)
                if not data:
                    return
                c['received'] += data
                self.arrived.set()
        except (asyncio.IncompleteReadError, ConnectionError):
            return


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


# ---------- clients ----------

def request_bytes(method, path, *, login=LOGIN, host=HOST, cookie=None, csrf=None, origin=None, headers=(),
                  body=b'', content_type=None, length=True, forwarded_for=PEER):
    lines = [method + ' ' + path + ' HTTP/1.1', 'Host: ' + host]
    if forwarded_for is not None:
        lines.append('X-Forwarded-For: ' + forwarded_for)
    if login is not None:
        lines.append('Tailscale-User-Login: ' + login)
    if cookie:
        lines.append('Cookie: ' + cookie)
    if csrf:
        lines.append('X-OM-CSRF: ' + csrf)
    if origin:
        lines.append('Origin: ' + origin)
    if content_type:
        lines.append('Content-Type: ' + content_type)
    if length and (body or method == 'POST'):
        lines.append('Content-Length: ' + str(len(body)))
    lines += [k + ': ' + v for k, v in headers]
    return ('\r\n'.join(lines) + '\r\n\r\n').encode('utf-8') + body


async def read_response(reader):
    head = await reader.readuntil(b'\r\n\r\n')
    lines = head.decode('latin-1').split('\r\n')
    status = int(lines[0].split(' ')[1])
    headers = {}
    for line in lines[1:]:
        if line:
            name, _, value = line.partition(':')
            headers.setdefault(name.strip().lower(), []).append(value.strip())
    length = int(headers.get('content-length', ['0'])[0])
    body = await reader.readexactly(length) if length else b''
    return status, headers, body


class Harness(unittest.IsolatedAsyncioTestCase):
    """The server under test, a fake facade and a fake VNC server, all in one temporary folder."""

    settings = SETTINGS
    transport = 'serve'
    persist_sessions = False

    async def asyncSetUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix='om-ui-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(self.tmp, ignore_errors=True))
        self.downloads = self.tmp / 'Downloads'
        self.downloads.mkdir()
        self.facade = self.make_facade()
        self.vnc = FakeVNC(self.tmp / 'vnc.sock')
        await self.vnc.start()
        self.sock_path = self.tmp / 'ui.sock'
        self.peer = patch.object(server, 'PEER_UID', os.getuid())
        self.peer.start()
        self.enterContext(support.isolate_om_projection(self.tmp))
        self.log = LogCapture()
        logger = logging.getLogger('om_browser_ui')
        logger.addHandler(self.log)
        logger.setLevel(logging.DEBUG)
        self.addCleanup(logger.removeHandler, self.log)
        self.sockets = []
        await self.start_ui()

    async def start_ui(self):
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(self.sock_path))
        listener.listen(16)
        listener.setblocking(False)
        self.task = asyncio.ensure_future(om_browser_ui.serve(
            listener, self.facade, self.settings, transport=self.transport, downloads=self.downloads,
            connect_vnc=lambda: rfb.open_vnc(str(self.vnc.path)), local_addresses=lambda: [],
            whois=lambda client: self.fake_whois(client),
            session_state=self.tmp / 'sessions.json' if self.persist_sessions else None))
        await asyncio.sleep(0)

    async def restart_ui(self):
        self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.task
        self.sock_path.unlink(missing_ok=True)
        await self.start_ui()

    def make_facade(self):
        facade = FakeFacade(self.downloads)
        if getattr(self, 'instance', None) is not None:
            facade.ctl = SimpleNamespace(config=SimpleNamespace(instance=self.instance))
        return facade

    def fake_whois(self, client):
        """The stand-in `tailscale whois`: every address is the owner's device unless a test says otherwise."""
        return dict(OWNER_NODE)

    async def asyncTearDown(self):
        for ws in self.sockets:
            if not ws.closed:
                await ws.close(timeout=1)
        await asyncio.sleep(0.05)
        self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.task
        await self.vnc.stop()
        self.peer.stop()
        for line in self.log.lines:
            self.assertNotIn(SENTINEL, line)
            self.assertNotIn(SENTINEL_CODE, line)

    async def raw(self, data: bytes, *, socket_path=None):
        reader, writer = await asyncio.open_unix_connection(str(socket_path or self.sock_path))
        try:
            writer.write(data)
            await writer.drain()
            return await asyncio.wait_for(read_response(reader), 5)
        finally:
            writer.close()

    async def call(self, method, path, **kw):
        return await self.raw(request_bytes(method, path, **kw))

    async def session(self):
        status, headers, body = await self.call(
            'GET', '/browser' if getattr(self, 'instance', instances.MAIN) == instances.MAIN else '/')
        self.assertEqual(status, 200)
        cookie = headers['set-cookie'][0].split(';')[0]
        csrf = re.search(rb'name="om-csrf" content="([^"]+)"', body).group(1).decode()
        return cookie, csrf

    async def api(self, method, path, doc=None, *, cookie, csrf, origin=ORIGIN, **kw):
        body = json.dumps(doc).encode() if doc is not None else b''
        status, headers, raw = await self.call(method, path, cookie=cookie, csrf=csrf,
                                               origin=origin if method != 'GET' else None, body=body,
                                               content_type='application/json' if doc is not None else None, **kw)
        return status, headers, (json.loads(raw) if raw and headers.get('content-type') == ['application/json'] else raw)

    async def assert_retired_practice_routes(self, origin):
        cookie, csrf = await self.session()
        for path in ('/api/practice/save', '/api/practice/open'):
            with self.subTest(path=path):
                self.assertEqual((await self.call('POST', path, origin=origin))[0], 403)
                self.assertEqual((await self.api('POST', path, {}, cookie=cookie, csrf='wrong', origin=origin))[0], 403)
                self.assertEqual((await self.api('POST', path, {}, cookie=cookie, csrf=csrf, origin='https://wrong.test'))[0], 403)
                self.assertEqual((await self.api('POST', path, {}, cookie=cookie, csrf=csrf, origin=origin))[0], 404)

    async def websocket(self, path, *, cookie, origin=ORIGIN, host=HOST, login=LOGIN, forwarded_for=PEER):
        reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
        request, key = om_ws.client_request(path, host)
        extra = ('X-Forwarded-For: ' + forwarded_for + '\r\nTailscale-User-Login: ' + login + '\r\nOrigin: ' + origin
                 + '\r\nCookie: ' + cookie + '\r\n')
        writer.write(request[:-2] + extra.encode() + b'\r\n')
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 5)
        status = int(head.split(b' ')[1])
        if status != 101:
            writer.close()
            return status, None
        om_ws.check_response(head, key)
        ws = om_ws.AsyncConnection(reader, writer, client=True)
        self.sockets.append(ws)
        return 101, ws


# ---------- identity ----------

class InstanceUiTests(unittest.IsolatedAsyncioTestCase):
    async def test_process_instance_selects_settings_cookie_downloads_and_vnc(self):
        for instance in (instances.MAIN,):
            with self.subTest(instance=instance.name):
                facade = SimpleNamespace(ctl=SimpleNamespace(config=SimpleNamespace(instance=instance)))
                app = server.App(facade, None, local_addresses=lambda: [])
                self.assertEqual(app.settings.path, instance.ui_settings)
                self.assertEqual(app.downloads, instance.downloads)
                self.assertEqual(app.cookie_name, '__Host-om-browser' + instance.cookie_suffix)
                value, session = app.sessions.create(LOGIN, ORIGIN)
                request = web.Request('GET', '/', {'cookie': app.cookie_name + '=' + value}, b'')
                self.assertIs(app.sessions.find(request, LOGIN, ORIGIN), session)
                request.headers['cookie'] = '__Host-om-browser-other=' + value
                self.assertIsNone(app.sessions.find(request, LOGIN, ORIGIN))
                self.assertEqual(web.set_cookie('fixture', name=app.cookie_name)[1], app.cookie_name
                    + '=fixture; Path=/; Max-Age=604800; Secure; HttpOnly; SameSite=Lax')

    async def test_titles_and_one_segmented_switcher_stay_in_the_bar(self):
        assets = server.Assets()
        text = assets.page(server.BROWSER_PAGE, 'fixture-csrf', LOGIN, instance=instances.MAIN).decode()
        title = 'OM Browser'
        self.assertIn('<title>' + title + '</title>', text)
        self.assertNotIn('{{', text)
        routes_match = re.search(r'data-om-routes="([^"]+)"', text)
        self.assertIsNotNone(routes_match)
        routes = json.loads(unescape(routes_match.group(1)))
        self.assertEqual(routes['Work'], '/')
        self.assertEqual(routes['Browser'], '/browser')
        self.assertEqual(routes['Phone'], '/phone')
        main = assets.page(server.BROWSER_PAGE, 'fixture-csrf', LOGIN).decode()
        main_alone = json.loads(unescape(re.search(r'data-om-routes="([^"]+)"', main).group(1)))
        self.assertEqual(set(main_alone), {'Work', 'Browser', 'Phone'})
        self.assertIn('<title>OM Browser</title>', main)
        self.assertNotIn('/rehearsal', server.PAGES)

    async def test_slice4_slots_start_hidden_in_the_bar_and_optional_modules_never_throw(self):
        """Browser and Phone mount on the shared template, with no legacy inline phone view."""
        assets = server.Assets()
        self.assertFalse((UI / 'pages' / 'index.html').exists())
        self.assertFalse((UI / 'static' / 'boot.js').exists())
        self.assertNotIn('index.html', assets.pages)
        browser = assets.page(server.BROWSER_PAGE, 'fixture-csrf', LOGIN, instance=instances.MAIN).decode()
        self.assertIn('data-om-mount="browser"', browser)
        self.assertIn(f'<script type="module" src="{assets.prefix}app/om-browser.js"></script>', browser)
        phone = assets.page(server.PHONE_PAGE, 'fixture-csrf', LOGIN, instance=instances.MAIN).decode()
        self.assertIn('data-om-mount="phone"', phone)
        self.assertIn(f'<link rel="stylesheet" href="{assets.prefix}app/om-phone.css">', phone)
        self.assertIn(f'<script type="module" src="{assets.prefix}app/om-phone.js"></script>', phone)
        script = (UI / 'static' / 'viewer.js').read_text()
        for retired in ("import('./phone-view.js')", 'mountPhoneView'):
            self.assertNotIn(retired, script)


class InertRehearsalTests(Harness):
    async def test_rehearsal_is_404_and_api_keeps_auth_origin_session_and_csrf_checks(self):
        self.assertEqual((await self.call('GET', '/rehearsal'))[0], 404)
        for method in ('GET', 'POST'):
            self.assertEqual((await self.call(method, '/api/rehearsal'))[0], 403)
            cookie, csrf = await self.session()
            self.assertEqual((await self.api(method, '/api/rehearsal', cookie=cookie, csrf=csrf))[0], 404)
            self.assertEqual((await self.api(method, '/api/rehearsal/state', cookie=cookie, csrf='wrong'))[0], 403)
        self.assertEqual(self.facade.pm_calls, [])

    async def test_main_has_no_persona_link_or_route(self):
        status, _, body = await self.call('GET', '/')
        self.assertEqual(status, 200)
        self.assertNotIn(b'href="/personas"', body)
        self.assertEqual((await self.call('GET', '/personas'))[0], 404)
        await self.assert_retired_practice_routes(ORIGIN)


class OneFrameTests(unittest.TestCase):
    """#526 slice 2: every page has the one frame: the switch with this place marked and back to this place."""

    def render(self, name, instance, **kw):
        main = dict(SETTINGS, names=[om_core.VIEWER_NAME])
        app = server.App(SimpleNamespace(), main, instance=instance)
        return app.assets.page(name, 'fixture-csrf', LOGIN, instance=instance, **kw).decode()

    def test_secondary_pages_give_the_shared_bar_the_instance_navigation(self):
        for instance, place, home in ((instances.MAIN, 'browser', '/browser'),):
            for name in (server.FILES_PAGE, server.PASSWORDS_PAGE, server.NOT_FOUND_PAGE):
                with self.subTest(instance=instance.name, page=name):
                    text = self.render(name, instance)
                    self.assertNotIn('{{', text)
                    match = re.search(r'data-om-place="([^"]+)" data-om-routes="([^"]+)"', text)
                    self.assertIsNotNone(match)
                    self.assertEqual(match[1], place)
                    routes = json.loads(unescape(match[2]))
                    self.assertEqual(set(routes), {'Work', 'Browser', 'Phone'})
                    self.assertEqual(routes[place.title()], home)
                    self.assertEqual(routes['Work'], '/')
                    self.assertEqual(routes['Phone'], '/phone')
                    for icon in ('globe', 'phone', 'work-opt1'):
                        self.assertIn(f'<symbol id="ic-{icon}"', text)
                    if name == server.NOT_FOUND_PAGE:
                        self.assertIn(f'class="btn" href="{home}">Back to {place.title()}</a>', text)

    def test_every_page_has_the_red_globe_site_icon(self):
        assets = server.Assets()
        links = re.findall(r'<link rel="(icon|apple-touch-icon)" href="([^"]+)"', assets.icons)
        self.assertEqual([rel for rel, _ in links], ['icon', 'icon', 'apple-touch-icon'])
        # The tab icons are inline (no request a page makes); the touch icon is a served file.
        self.assertTrue(links[0][1].startswith('data:image/svg+xml;base64,'))
        self.assertTrue(links[1][1].startswith('data:image/png;base64,'))
        icon32 = base64.b64decode(links[1][1].split(',', 1)[1])
        self.assertEqual((icon32[:8], int.from_bytes(icon32[16:20])), (b'\x89PNG\r\n\x1a\n', 32))
        touch, kind = assets.static(links[2][1])
        self.assertEqual((kind, touch[:8], int.from_bytes(touch[16:20])), ('image/png', b'\x89PNG\r\n\x1a\n', 180))
        svg = base64.b64decode(links[0][1].split(',', 1)[1]).decode()
        # The PNGs are drawn from the SVG's geometry; the repository holds no binary file.
        self.assertFalse(list((server.UI_ROOT / 'static').glob('*.png')))
        rgb = zlib.decompress(touch[33:].split(b'IDAT', 1)[1][:-12])
        self.assertIn(bytes((0x10, 0x0c, 0x0c)), rgb[:200])                # the theme's dark ground at the corner
        self.assertIn(bytes((0xe5, 0x39, 0x35)), rgb)                      # the globe's red
        for number in ('r="5.5"', 'M2.5 8h11', 'M8 2.5c2 2 2 9 0 11c-2-2-2-9 0-11z', 'stroke-width="1.5"'):
            self.assertIn(number, svg)                                     # the geometry globe_png draws
        self.assertIn('stroke="#e53935"', svg)                     # the theme's red (j3w1/theme --accent)
        self.assertIn('<circle cx="8" cy="8" r="5.5"/>', svg)       # the Browser segment's globe
        for name in dict.fromkeys((*server.PAGES.values(), *server.MAIN_ROUTES.values(),
                                   *server.SECONDARY_TEMPLATE_PAGES)):
            for instance in (instances.MAIN,):
                with self.subTest(page=name, instance=instance.name):
                    text = assets.page(name, 'c', LOGIN, instance=instance).decode()
                    self.assertIn(assets.icons, text)
                    self.assertNotIn('href="data:,"', text)

    def test_the_not_found_page_shows_the_missing_path_escaped_and_cut(self):
        text = self.render(server.NOT_FOUND_PAGE, instances.MAIN, missing='/<b>' + 'x' * 200)
        self.assertIn('There is no page at <code class="notfound-path">/&lt;b&gt;', text)
        self.assertIn('x…</code>', text)
        self.assertNotIn('<b>', text.split('<main', 1)[1])
        self.assertNotRegex(text, r'<script\b(?! src=)')

class OneFrameHttpTests(Harness):
    async def test_browser_phone_and_work_documents_use_the_existing_session_boundary(self):
        cookie, csrf = await self.session()
        image = (('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Dest', 'image'))
        for path in ('/', '/agents', '/releases', '/steps', '/usage',
                     '/browser', '/phone', '/phone/dev-phone', '/phone/device'):
            with self.subTest(path=path):
                status, headers, body = await self.call('GET', path, cookie=cookie)
                self.assertEqual(status, 200)
                self.assertNotIn('set-cookie', headers)
                self.assertIn(f'content="{csrf}"'.encode(), body)
                self.assertEqual((await self.call('GET', path, headers=image))[0], 403)
                self.assertEqual((await self.call('GET', path, login=None))[0], 403)
                self.assertEqual((await self.call('GET', path, host='other.example.com'))[0], 403)
                self.assertEqual((await self.call('POST', path, cookie=cookie))[0], 405)
        self.assertEqual((await self.call('POST', '/api/phone', origin=ORIGIN))[0], 403)
        self.assertEqual(server.MAIN_LEGACY_REDIRECTS, {})
        for retired in ('/work/agents', '/om/agents', '/work/releases', '/om/releases', '/work/steps', '/om/steps'):
            with self.subTest(retired=retired):
                status, headers, _ = await self.call('GET', retired)
                self.assertEqual(status, 404)
                self.assertNotIn('location', headers)
                self.assertNotIn('set-cookie', headers)
        status, headers, _ = await self.call('GET', '/phone/unknown')
        self.assertEqual(status, 303)
        self.assertEqual(headers['location'], ['/phone'])
        self.assertNotIn('set-cookie', headers)
        self.assertEqual((await self.call('GET', '/phone/unknown', headers=image))[0], 404)

    async def test_dashboard_uses_the_template_and_legacy_home_paths_return_not_found(self):
        status, headers, body = await self.call('GET', '/')
        self.assertEqual(status, 200)
        self.assertIn(b'data-om-mount="dashboard"', body)
        self.assertNotIn(b'id="om-board"', body)
        head = body.split(b'</head>', 1)[0]
        self.assertEqual(re.findall(rb'<link rel="stylesheet" href="[^"]+/app/([^"]+)">', head),
                         [b'om-font.css', b'om-ui.css', b'om-dashboard.css'])
        self.assertEqual(re.findall(rb'<script(?: type="module")? src="[^"]+/app/([^"]+)"></script>', body),
                         [b'om-ui.js', b'om-site.js', b'om-dashboard.js'])
        self.assertNotIn(b'<style', body)
        self.assertIn("script-src 'self';", headers['content-security-policy'][0])
        for path in ('/work', '/work/work', '/om', '/om/work', '/work/unknown', '/om/unknown'):
            with self.subTest(path=path):
                status, headers, body = await self.call('GET', path)
                self.assertEqual(status, 404)
                self.assertIn(f'<code class="notfound-path">{path}</code>'.encode(), body)
                self.assertNotIn('location', headers)
                self.assertNotIn('set-cookie', headers)

    async def test_workboard_top_level_routes_do_not_collide_with_reserved_main_path_families(self):
        # Tie exact collision checks to the live route registrations so a future competing exact path cannot be
        # hidden by route precedence, while retaining explicit prefix and same-handler checks.
        workboard_routes = {path for path, page in server.MAIN_ROUTES.items() if page == 'om.html'}
        non_workboard_main = {path for path, page in server.MAIN_ROUTES.items() if page != 'om.html'}
        shared_non_root_pages = set(server.PAGES) - {'/'}
        legacy_redirects = set(server.MAIN_LEGACY_REDIRECTS)
        api_paths = {path for _, path in server.API}
        self.assertEqual(workboard_routes, {f'/{section}' for section in server.WORKBOARD_SECTIONS})
        self.assertEqual(workboard_routes, set())
        self.assertTrue(set(server.MAIN_ROUTES).isdisjoint(shared_non_root_pages))
        self.assertTrue(set(server.MAIN_ROUTES).isdisjoint(legacy_redirects))
        self.assertTrue(set(server.PAGES).isdisjoint(legacy_redirects))
        self.assertTrue(set(server.MAIN_ROUTES).isdisjoint(api_paths))
        self.assertTrue(legacy_redirects.isdisjoint(api_paths))
        reserved_exact = (
            {'/files', '/passwords', '/phone', '/browser', '/api', '/ws', '/static'} | set(server.RENOVATION_ROUTES)
            | shared_non_root_pages | non_workboard_main | legacy_redirects | api_paths
        )
        reserved_prefixes = ('/files/', '/passwords/', '/phone/', '/api/', '/ws/', '/static/')
        self.assertTrue(workboard_routes.isdisjoint(reserved_exact))
        for route in workboard_routes:
            self.assertNotIn(route, reserved_exact)
            self.assertFalse(route.startswith(reserved_prefixes), route)
            self.assertFalse(any(prefix.startswith(route + '/') for prefix in reserved_prefixes), route)
        # Every reserved main-origin path keeps its own handler and never falls through to Workboard.
        cookie, _ = await self.session()
        for path, marker in (('/browser', b'data-om-mount="browser"'), *((path, b'data-om-mount="phone"') for path in server.PHONE_ROUTES),
                             ('/files', b'data-om-mount="files"'),
                             *((path, b'data-om-mount="passwords"') for path in server.PASSWORDS_ROUTES)):
            status, _, body = await self.call('GET', path, cookie=cookie)
            self.assertEqual(status, 200, path)
            self.assertIn(marker, body, path)
            self.assertNotIn(b'id="om-board"', body, path)

    async def test_main_agents_serves_the_agent_map(self):
        main_cfg = dict(SETTINGS, names=[om_core.VIEWER_NAME])
        main_app = server.App(self.facade, main_cfg, instance=instances.MAIN)
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock())
        req = web.Request('GET', '/agents', {}, b'')
        req.origin = ui_settings.UNIFIED_MAIN_ORIGIN
        self.assertEqual(await main_app.route(req, writer, main_cfg, LOGIN), 200)
        self.assertIn(b'data-om-mount="agents-page"', writer.write.call_args.args[0])
        self.assertNotIn(b'id="om-board"', writer.write.call_args.args[0])
    async def test_main_viewer_probe_moves_to_browser(self):
        nonce = 'a' * 32
        main_cfg = dict(SETTINGS, names=[om_core.VIEWER_NAME])
        main_app = server.App(self.facade, main_cfg, transport='proxy', instance=instances.MAIN)
        with patch.object(server, 'tailscale_addresses', return_value={'100.64.0.10': 'this machine'}):
            for app, cfg, host, target, expected_proof in (
                    (main_app, main_cfg, om_core.VIEWER_NAME, '/browser', nonce + ':main'),
                    (main_app, main_cfg, om_core.VIEWER_NAME, '/', None)):
                with self.subTest(instance=app.instance.name, target=target):
                    req = web.Request('GET', target, {'host': host, web.VIEWER_PROBE_HEADER: nonce}, b'')
                    req.proxy = ui_settings.address('100.64.0.10'), om_core.VIEWER_NAME
                    with self.assertRaises(web.HTTPError) as caught:
                        await app.identity(req, cfg)
                    self.assertEqual(caught.exception.status, 403)
                    headers = dict(caught.exception.headers)
                    self.assertEqual(headers.get(web.VIEWER_PROBE_HEADER), expected_proof)

    async def test_an_owner_unknown_page_is_the_framed_not_found_without_a_session(self):
        status, headers, body = await self.call('GET', '/oldpage')
        self.assertEqual(status, 404)
        self.assertIn(b'There is no page at <code class="notfound-path">/oldpage</code>', body)
        self.assertIn(b'data-om-place="browser"', body)
        self.assertNotIn('set-cookie', headers)
        for path, extra in (('/oldpage', (('Sec-Fetch-Dest', 'image'),)), ('/oldpage', (('Sec-Fetch-Site', 'cross-site'),)),
                            ('/api/nothing', ())):
            with self.subTest(path=path, headers=extra):
                status, _, body = await self.call('GET', path, headers=extra)
                self.assertIn(status, (403, 404))
                self.assertNotIn(b'shell-bar', body)
        status, _, body = await self.call('POST', '/oldpage', origin=ORIGIN)
        self.assertNotIn(b'shell-bar', body)

    async def test_browser_base_place_menu_styles(self):
        secondary_css = (support.ROOT / 'kit/browser/ui/static/om-secondary.css').read_text(encoding='utf-8')
        base_menu = re.search(r'(?m)^\s*\.utb-nav\[data-place-menu\]\s*\{([^}]*)\}', secondary_css)
        self.assertIsNotNone(base_menu)
        self.assertIn('top: 100%;', base_menu.group(1))
        self.assertNotIn('box-shadow:', base_menu.group(1))
        self.assertIsNone(re.search(r'(?m)^\s*\.utb-nav\[data-place-menu\]\s+\.utb-link\[aria-current="page"\]', secondary_css))
        self.assertIsNone(re.search(r'(?m)^\s*\.vp\[data-touch\]\s+\.utb-nav\[data-place-menu\]', secondary_css))


class PeerTests(Harness):
    async def test_only_uid_0_is_served_by_default(self):
        self.assertEqual(self.peer.temp_original, 0)

    async def test_a_peer_with_another_uid_is_closed_unanswered(self):
        with patch.object(server, 'PEER_UID', os.getuid() + 1):
            reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
            writer.write(request_bytes('GET', '/'))
            await writer.drain()
            try:
                answer = await asyncio.wait_for(reader.read(), 5)
            except ConnectionResetError:        # closed with the request unread
                answer = b''
            writer.close()
            self.assertEqual(answer, b'')
        self.assertTrue(any('refused a connection from uid' in line for line in self.log.lines))

    async def test_the_configured_peer_is_served(self):
        self.assertEqual((await self.call('GET', '/'))[0], 200)


class IdentityTests(Harness):
    async def test_the_owner_login_header_is_required(self):
        for login in (None, '', 'someone@example.com', LOGIN.upper()):
            with self.subTest(login=login):
                status, headers, body = await self.call('GET', '/', login=login)
                self.assertEqual(status, 403)
                self.assertEqual(body, b'Forbidden\n')
                self.assertNotIn('set-cookie', headers)

    async def test_a_repeated_login_header_is_refused(self):
        status, _, _ = await self.call('GET', '/', headers=[('Tailscale-User-Login', LOGIN)])
        self.assertEqual(status, 400)

    async def test_the_host_must_be_the_serve_origin(self):
        self.assertEqual((await self.call('GET', '/', host='evil.example'))[0], 403)
        status, _, _ = await self.call('GET', '/', host='localhost', headers=[('X-Forwarded-Host', HOST)])
        self.assertEqual(status, 200)
        status, _, _ = await self.call('GET', '/', headers=[('X-Forwarded-Host', 'evil.example')])
        self.assertEqual(status, 403)

    async def test_every_path_needs_the_login_static_files_too(self):
        static = server.Assets().prefix + 'app/ui.css'
        for path in ('/', '/files', '/passwords', static, '/api/status', '/ws/events', '/files/download/x'):
            with self.subTest(path=path):
                self.assertEqual((await self.call('GET', path, login='intruder@example.com'))[0], 403)

    async def test_framing_that_could_smuggle_a_request_is_refused(self):
        status, _, _ = await self.raw(request_bytes('POST', '/api/status', body=b'x', headers=[('Transfer-Encoding', 'chunked')]))
        self.assertEqual(status, 400)
        status, _, _ = await self.raw(b'GET / HTTP/1.0\r\nHost: ' + HOST.encode() + b'\r\n\r\n')
        self.assertEqual(status, 400)


class ViewerSelfOriginTests(Harness):
    notice = b"You're viewing this from the device itself; open it from your computer."

    def make_facade(self):
        from om_browser_ctl.fold import FoldSpec

        facade = super().make_facade()
        fold = FoldSpec('100.64.0.4', 5900, ACCOUNT_ID)
        facade.ctl = SimpleNamespace(config=SimpleNamespace(fold=fold))
        self.fold_ip = fold.address
        self.fold_ipv6 = 'fd7a:115c:a1e0::104'
        return facade

    async def test_browser_self_navigation_stays_refused_without_starting_a_session(self):
        source = '100.64.0.10'
        status, headers, body = await self.call('GET', '/browser', forwarded_for=source)
        self.assertEqual((status, body), (403, self.notice))
        self.assertEqual(headers['content-type'], ['text/plain; charset=utf-8'])
        self.assertNotIn('set-cookie', headers)
        reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
        try:
            writer.write(request_bytes('HEAD', '/browser', forwarded_for=source))
            writer.write_eof()
            head, body = (await asyncio.wait_for(reader.read(), 5)).split(b'\r\n\r\n', 1)
        finally:
            writer.close()
            await writer.wait_closed()
        self.assertTrue(head.startswith(b'HTTP/1.1 403 '))
        self.assertIn(b'Content-Length: ' + str(len(self.notice)).encode() + b'\r\n', head + b'\r\n')
        self.assertEqual(body, b'')
        for path, options in (('/', {}), ('/phone', {}), ('/browser', {'host': 'wrong.test'}),
                              ('/browser', {'headers': [('Sec-Fetch-Site', 'cross-site'),
                                                        ('Sec-Fetch-Dest', 'iframe')]})):
            status, _, body = await self.call('GET', path, forwarded_for=source, **options)
            self.assertEqual((status, body), (403, b'Forbidden\n'))
        cookie, _ = await self.session()
        self.assertEqual((await self.websocket('/ws/vnc', cookie=cookie, forwarded_for=source))[0], 403)
        self.assertEqual((await self.websocket('/ws/vnc', cookie=cookie))[0], 101)

    async def test_browser_address_change_uses_current_self_before_refresh(self):
        from test_browser_ui_proxy import NAME, proxy_frame

        source = '100.64.0.18'
        self.fake_whois = lambda client: dict(OWNER_NODE, hostname=om_core.DEV_HOST) if client == source else dict(OWNER_NODE)

        async def request(path):
            if self.transport == 'serve':
                return await self.call('GET', path, forwarded_for=source)
            body = request_bytes('GET', path, host=NAME, login=None, forwarded_for=None)
            return await self.raw(proxy_frame(source) + body)

        for transport in ('serve', 'proxy'):
            with self.subTest(transport=transport):
                if transport == 'proxy':
                    self.transport = transport
                    self.settings = dict(SETTINGS, names=[NAME])
                    await self.restart_ui()
                with patch.object(server, 'tailscale_addresses', return_value={source: 'this machine'}) as current:
                    status, headers, body = await request('/browser')
                    self.assertEqual((status, body), (403, self.notice))
                    self.assertNotIn('set-cookie', headers)
                    current.assert_called_once_with()
                    status, _, body = await request('/')
                    self.assertEqual((status, body), (403, b'Forbidden\n'))
                    current.assert_called_once_with()
                with patch.object(server, 'tailscale_addresses', return_value={'100.64.0.19': 'this machine'}):
                    status, headers, body = await request('/browser')
                    self.assertEqual((status, body), (403, b'Forbidden\n'))
                    self.assertNotIn('set-cookie', headers)

    async def test_fold_navigation_needs_exact_fold_source_and_keeps_owner_checks(self):
        node = {'Name': OWNER_NODE['name'], 'Addresses': [self.fold_ip + '/32', self.fold_ipv6 + '/128']}
        reply = {'Node': node, 'UserProfile': {'LoginName': LOGIN}}

        def whois(client):
            if client != self.fold_ipv6:
                return dict(OWNER_NODE)
            result = subprocess.CompletedProcess([], 0, json.dumps(reply), '')
            with patch.object(server.subprocess, 'run', return_value=result):
                return server.tailscale_whois(client)

        self.fake_whois = whois
        marker = b'<meta name="om-self-viewer" content="/phone /phone/device">'
        for path in ('/', '/browser'):
            status, _, body = await self.call('GET', path, forwarded_for=self.fold_ipv6)
            self.assertEqual(status, 200)
            self.assertIn(marker, body)
            self.assertNotIn(marker, (await self.call('GET', path))[2])
        for path in ('/phone', '/phone/device'):
            for source in (self.fold_ip, self.fold_ipv6):
                with self.subTest(path=path, source=source):
                    status, headers, body = await self.call('GET', path, forwarded_for=source)
                    self.assertEqual((status, body), (403, self.notice))
                    self.assertNotIn('set-cookie', headers)
            status, headers, body = await self.call('GET', path, headers=[('User-Agent', 'phone Android')])
            self.assertEqual(status, 200)
            self.assertIn('set-cookie', headers)
            self.assertIn(b'name="om-csrf"', body)
        status, _, body = await self.call('GET', '/phone/dev-phone', forwarded_for=self.fold_ip)
        self.assertEqual(status, 200)
        self.assertIn(b'data-om-mount="phone"', body)
        self.assertIn(marker, body)
        for options in ({'login': 'someone@example.com'}, {'host': 'wrong.test'}, {'origin': 'https://wrong.test'}):
            status, _, body = await self.call('GET', '/phone', forwarded_for=self.fold_ip, **options)
            self.assertEqual((status, body), (403, b'Forbidden\n'))

    async def test_fold_direct_frame_and_stream_refuse_before_start(self):
        cookie, csrf = await self.session()
        tab = 'f' * 32
        start = {'action': 'frame', 'phone': 'phone', 'view': tab, 'lifetime': 1, 'refresh': True, 'stream': True}
        view = SimpleNamespace(request=AsyncMock(return_value={'stream': True}), view_id=Mock(return_value=(tab, 1)),
                               selections={tab: (1, 'phone')}, streams={}, check_stream=Mock())
        self.facade.ctl.owner_phone_view = view
        sharpen = {'action': 'profile', 'phone': 'phone', 'profile': 'sharp', 'epoch': 1,
                   'view': tab, 'lifetime': 1}
        for doc in (start, dict(start, stream=False), sharpen):
            status, _, _ = await self.api('POST', '/api/phone', doc, cookie=cookie, csrf=csrf, forwarded_for=self.fold_ip)
            self.assertEqual(status, 403)
        view.request.assert_not_awaited()
        status, _, body = await self.api('POST', '/api/phone', start, cookie=cookie, csrf=csrf)
        self.assertEqual((status, body), (200, {'ok': True, 'stream': True}))
        session = view.request.call_args.kwargs['session']
        view.streams[('phone', tab)] = SimpleNamespace(session=session, egress=None, connection=None, lifetime=(tab, 1))
        path = '/ws/phone?view=' + tab + '&lifetime=1'
        with patch.object(rfb, 'relay', AsyncMock(return_value={'ended': None})) as relay:
            self.assertEqual((await self.websocket(path, cookie=cookie, forwarded_for=self.fold_ip))[0], 403)
            relay.assert_not_awaited()
            self.assertEqual((await self.websocket(path, cookie=cookie))[0], 101)
            relay.assert_awaited_once()
        presence = '/ws/presence?phone=phone'
        self.assertEqual((await self.websocket(presence, cookie=cookie, forwarded_for=self.fold_ip))[0], 403)

    async def test_proxy_uses_exact_source_and_keeps_refusing_forwarded_headers(self):
        from test_browser_ui_proxy import NAME, proxy_frame

        self.transport = 'proxy'
        self.settings = dict(SETTINGS, names=[NAME])
        await self.restart_ui()
        for path, source in (('/browser', '100.64.0.10'), ('/phone/device', self.fold_ip)):
            request = request_bytes('GET', path, host=NAME, login=None, forwarded_for=None)
            status, headers, body = await self.raw(proxy_frame(source) + request)
            self.assertEqual((status, body), (403, self.notice))
            self.assertNotIn('set-cookie', headers)
            self.assertEqual((await self.raw(proxy_frame(PEER) + request))[0], 200)
            spoof = request_bytes('GET', path, host=NAME, login=None, forwarded_for=source)
            status, _, body = await self.raw(proxy_frame(PEER) + spoof)
            self.assertEqual((status, body), (403, b'Forbidden\n'))


class UnconfiguredTests(Harness):
    settings = dict(SETTINGS, owner_login=None)

    async def test_without_an_owner_login_every_request_is_refused(self):
        self.assertEqual((await self.call('GET', '/'))[0], 403)
        self.assertTrue(any('not configured' in line for line in self.log.lines))


class SettingsFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix='om-ui-settings-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(self.tmp, ignore_errors=True))
        self.path = self.tmp / 'browser-ui.json'
        patcher = patch.object(ui_settings, 'OWNER_UID', os.getuid())
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, doc, mode=0o644):
        self.path.write_text(json.dumps(doc))
        os.chmod(self.path, mode)

    def test_a_valid_file_is_read(self):
        self.write(SETTINGS)
        self.assertEqual(ui_settings.read(self.path), SETTINGS)

    def test_unsafe_files_are_refused(self):
        self.write(SETTINGS, 0o664)
        with self.assertRaisesRegex(ui_settings.Invalid, 'root'):
            ui_settings.read(self.path)
        self.write(SETTINGS)
        with patch.object(ui_settings, 'OWNER_UID', os.getuid() + 1), self.assertRaises(ui_settings.Invalid):
            ui_settings.read(self.path)
        link = self.tmp / 'link.json'
        link.symlink_to(self.path)
        with self.assertRaises(ui_settings.Invalid):
            ui_settings.read(link)
        with self.assertRaisesRegex(ui_settings.Invalid, 'absent'):
            ui_settings.read(self.tmp / 'missing.json')

    def test_malformed_settings_are_refused(self):
        bad = [dict(SETTINGS, extra=1), dict(SETTINGS, port=0), dict(SETTINGS, port='443'), dict(SETTINGS, origin='http://' + HOST),
               dict(SETTINGS, origin=ORIGIN + '/path'), dict(SETTINGS, owner_login='two words'),
               dict(SETTINGS, frame_ancestors=['https://a.example', 'https://a.example']),
               dict(SETTINGS, frame_ancestors=['*']), dict(SETTINGS, schema_version=2)]
        for doc in bad:
            with self.subTest(doc=doc), self.assertRaises(ui_settings.Invalid):
                ui_settings.checked(doc)
        ui_settings.checked(dict(SETTINGS, origin=ORIGIN + ':8443', port=8443))

    def test_a_port_changed_after_enable_keeps_the_ui_answering_at_its_origin(self):
        """The owner edits only `port` (REL-10): the file stays usable, and the UI keeps its origin until enable
        moves it."""
        self.write(dict(SETTINGS, port=8443))
        source = ui_settings.Source(path=self.path)
        self.assertEqual(source.current(), dict(SETTINGS, port=8443), source.error)
        self.assertTrue(ui_settings.moving(source.current()))
        self.assertFalse(ui_settings.moving(SETTINGS))
        self.assertFalse(ui_settings.moving(dict(SETTINGS, origin=None, port=8443)))

    def test_the_source_follows_the_file(self):
        self.write(SETTINGS)
        source = ui_settings.Source(path=self.path)
        self.assertEqual(source.current()['owner_login'], LOGIN)
        self.write(dict(SETTINGS, owner_login='other@example.com'))
        os.utime(self.path, ns=(1, 1))
        self.assertEqual(source.current()['owner_login'], 'other@example.com')
        os.chmod(self.path, 0o666)
        self.assertIsNone(source.current())
        self.assertIn('root', source.error)


# ---------- session, CSRF, origin ----------

class SessionTests(Harness):
    async def test_a_page_sets_a_lax_host_only_cookie_and_carries_the_csrf_token_in_the_page(self):
        status, headers, body = await self.call('GET', '/passwords')
        self.assertEqual(status, 200)
        cookie = headers['set-cookie'][0]
        self.assertTrue(cookie.startswith('__Host-om-browser='))
        for part in ('Path=/', 'Secure', 'HttpOnly', 'SameSite=Lax'):
            self.assertIn(part, cookie)
        self.assertNotIn('Domain', cookie)
        self.assertRegex(body, rb'<meta name="om-csrf" content="[A-Za-z0-9_-]{40,}">')

    async def test_the_session_is_reused_and_bound_to_the_login(self):
        cookie, csrf = await self.session()
        status, headers, _ = await self.call('GET', '/files', cookie=cookie)
        self.assertNotIn('set-cookie', headers)
        app_settings = dict(SETTINGS, owner_login='new@example.com')
        with patch.object(ui_settings.Source, 'current', lambda self: app_settings):
            status, _, _ = await self.api('GET', '/api/status', cookie=cookie, csrf=csrf, login='new@example.com')
        self.assertEqual(status, 403)

    async def test_api_calls_need_the_cookie_and_the_csrf_header(self):
        cookie, csrf = await self.session()
        self.assertEqual((await self.api('GET', '/api/status', cookie=cookie, csrf=csrf))[0], 200)
        self.assertEqual((await self.api('GET', '/api/status', cookie=None, csrf=csrf))[0], 403)
        self.assertEqual((await self.api('GET', '/api/status', cookie=cookie, csrf=None))[0], 403)
        self.assertEqual((await self.api('GET', '/api/status', cookie=cookie, csrf=csrf[:-2] + 'xx'))[0], 403)
        self.assertEqual((await self.api('GET', '/api/status', cookie='__Host-om-browser=forged', csrf=csrf))[0], 403)

    async def test_state_changing_calls_need_the_exact_origin(self):
        cookie, csrf = await self.session()
        for origin in (None, 'https://evil.example', 'http://' + HOST, ORIGIN + ':8443', 'null'):
            with self.subTest(origin=origin):
                status, _, _ = await self.api('POST', '/api/control/takeover', {}, cookie=cookie, csrf=csrf, origin=origin)
                self.assertEqual(status, 403)
        self.assertNotIn('takeover', self.facade.calls)
        self.assertEqual((await self.api('POST', '/api/control/takeover', {}, cookie=cookie, csrf=csrf))[0], 200)
        self.assertIn('takeover', self.facade.calls)

    async def test_a_cross_site_fetch_is_refused_even_with_a_session(self):
        cookie, csrf = await self.session()
        status, _, _ = await self.api('GET', '/api/status', cookie=cookie, csrf=csrf,
                                      headers=[('Sec-Fetch-Site', 'cross-site')])
        self.assertEqual(status, 403)

    async def test_another_site_cannot_crowd_out_the_owners_session(self):
        """A page open in the owner's own browser fires cross-site requests at the UI: each passes the login header
        and Host checks. Subresources cannot start sessions, and no flood ever pushes out a
        session the owner is using."""
        cookie, csrf = await self.session()
        self.assertEqual((await self.api('GET', '/api/status', cookie=cookie, csrf=csrf))[0], 200)
        for site, dest in (('cross-site', 'image'), ('cross-site', 'document'), ('cross-site', 'iframe'),
                           ('same-site', 'iframe'), ('same-site', 'document')):
            with self.subTest(site=site, dest=dest):
                status, headers, _ = await self.call('GET', '/', headers=[('Sec-Fetch-Site', site), ('Sec-Fetch-Dest', dest)])
                self.assertEqual(status, 403)
                self.assertNotIn('set-cookie', headers)
        for site in ('none', 'same-origin'):
            status, headers, _ = await self.call('GET', '/files', headers=[('Sec-Fetch-Site', site), ('Sec-Fetch-Dest', 'document')])
            self.assertEqual(status, 200)
            self.assertIn('set-cookie', headers)
        # A top-level deep link can start a session even when the client omits Sec-Fetch-User.
        for site in ('cross-site', 'same-site'):
            clicked = [('Sec-Fetch-Site', site), ('Sec-Fetch-Mode', 'navigate'), ('Sec-Fetch-Dest', 'document')]
            status, headers, _ = await self.call('GET', '/passwords', headers=clicked + [('Sec-Fetch-User', '?1')])
            self.assertEqual(status, 200)
            self.assertIn('set-cookie', headers)
            status, headers, _ = await self.call('GET', '/passwords', headers=clicked)
            self.assertEqual(status, 200)
            self.assertIn('set-cookie', headers)
        # Pages loaded without fetch metadata still get sessions, but never at the cost of one in use.
        for _ in range(web.Sessions().limit + 8):
            self.assertEqual((await self.call('GET', '/'))[0], 200)
        self.assertEqual((await self.api('POST', '/api/control/takeover', {}, cookie=cookie, csrf=csrf))[0], 200)

    async def test_a_link_from_another_site_keeps_the_browsers_session(self):
        """A cross-site top-level GET sends the Lax cookie and reuses the existing session."""
        cookie, csrf = await self.session()
        clicked = [('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Mode', 'navigate'), ('Sec-Fetch-Dest', 'document'),
                   ('Sec-Fetch-User', '?1')]
        status, headers, body = await self.call('GET', '/passwords?account=a%22b&x=%3Cs%3E', headers=clicked, cookie=cookie)
        self.assertEqual(status, 200)
        self.assertNotIn('set-cookie', headers, 'the open tabs keep their session')
        self.assertIn(csrf.encode(), body, 'the cross-site link reuses the same session')
        self.assertNotIn(b'<meta http-equiv="refresh"', body)
        self.assertNotIn(b'<s>', body)
        self.assertNotIn(b'a"b', body)
        again = [('Sec-Fetch-Site', 'same-origin'), ('Sec-Fetch-Mode', 'navigate'), ('Sec-Fetch-Dest', 'document')]
        status, headers, body = await self.call('GET', '/passwords?account=a%22b&x=%3Cs%3E', headers=again,
                                                cookie=cookie)
        self.assertEqual(status, 200)
        self.assertNotIn('set-cookie', headers)
        self.assertIn(csrf.encode(), body, 'the same session')
        self.assertEqual((await self.api('POST', '/api/control/takeover', {}, cookie=cookie, csrf=csrf))[0], 200)
        # A first visit from the viewer's own origin can still create a session.
        status, headers, _ = await self.call('GET', '/', headers=again)
        self.assertEqual(status, 200)
        self.assertIn('set-cookie', headers)

    async def test_a_full_session_table_is_logged(self):
        """DELTAB-14: a page refused because every session is in use says why in the log."""
        with patch.object(web.Sessions, 'create', return_value=None):
            status, headers, _ = await self.call('GET', '/')
        self.assertEqual(status, 403)
        self.assertIn('ui: a page was refused: all 64 sessions are in use '
                      '(each was seen recently or has an open viewer connection)', self.log.lines)
        self.log.lines.clear()
        status, _, _ = await self.call('GET', '/', headers=[('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Dest', 'image')])
        self.assertEqual(status, 403)
        self.assertEqual([line for line in self.log.lines if 'sessions are in use' in line], [], 'not a full table')

    async def test_websockets_need_the_origin_and_the_session(self):
        cookie, _ = await self.session()
        self.assertEqual((await self.websocket('/ws/events', cookie=cookie, origin='https://evil.example'))[0], 403)
        self.assertEqual((await self.websocket('/ws/events', cookie='__Host-om-browser=nope'))[0], 403)
        self.assertEqual((await self.websocket('/ws/vnc', cookie=cookie, login='intruder@example.com'))[0], 403)
        status, ws = await self.websocket('/ws/events', cookie=cookie)
        self.assertEqual(status, 101)
        await ws.close()

    async def test_no_token_or_value_travels_in_a_url(self):
        for path in (UI / 'pages').rglob('*.html'):
            text = path.read_text()
            self.assertNotRegex(text, r'\?(?:token|csrf|session)=')
        banned = ('innerHTML', 'outerHTML', 'insertAdjacentHTML', 'createContextualFragment', 'DOMParser',
                  'setHTML', 'parseHTML')
        for path in (UI / 'static').rglob('*.js'):
            text = path.read_text()
            with self.subTest(path.name):
                self.assertNotRegex(text, r'[?&](?:token|csrf|session|value)=')
                if path == UI / 'static' / 'om-site.js':
                    text = self.without_audited_template_sink(text)
                for sink in banned:
                    self.assertNotIn(sink, text)
                self.assertNotRegex(text, r'(?i)\bsrcdoc\b')
                self.assertNotRegex(text, r'''\bdocument\s*(?:\.\s*write(?:ln)?\b|\[\s*['"]write(?:ln)?['"]\s*\])''')
                self.assertNotIn('localStorage', text)
                self.assertNotIn('sessionStorage', text)

    def test_files_page_and_script_use_none_of_the_six_banned_html_sinks(self):
        banned = ('innerHTML', 'outerHTML', 'insertAdjacentHTML', 'createContextualFragment', 'DOMParser', 'document.write')
        for path in (UI / 'pages' / 'renovation' / 'files.html', UI / 'static' / 'om-files.js'):
            text = path.read_text()
            for sink in banned:
                with self.subTest(file=path.name, sink=sink):
                    self.assertNotIn(sink, text)
        files_js = (UI / 'static' / 'om-files.js').read_text()
        self.assertRegex(files_js, r"el\('h3',\s*\{\s*id:\s*'evidence-preview-title'")
        self.assertRegex(files_js, r"el\('pre',\s*\{\s*id:\s*'evidence-preview-body'")
        self.assertNotRegex(files_js, r'\b(?:title|body|summaryEl)\.textContent\s*=')

    def without_audited_template_sink(self, text):
        audited_export = (
            '  const { nodes } = window.CESite = Object.freeze({\n'
            '    nodes(markup) {\n'
            "      const holder = document.createElement('template');\n"
            '      holder.innerHTML = markup;\n'
            '      return holder.content;\n'
            '    },\n'
        )
        self.assertEqual(text.count('window.CESite ='), 1)
        self.assertEqual(text.count(audited_export), 1)
        return text.replace(audited_export, audited_export.replace('holder.innerHTML = markup;', ''), 1)

    def test_template_sink_exception_belongs_to_the_exported_method(self):
        source = (UI / 'static' / 'om-site.js').read_text()
        body = source.split('    nodes(markup) {\n', 1)[1].split('    },\n', 1)[0]
        relocated = source.replace(body, '      return null;\n', 1)
        relocated = relocated.replace(
            '  const { nodes } = window.CESite',
            '  const privateMethod = { nodes(markup) {\n' + body + '  } };\n'
            '  const { nodes } = window.CESite',
            1,
        )
        with self.assertRaises(AssertionError):
            self.without_audited_template_sink(relocated)
        extra = self.without_audited_template_sink(source + '\nother.innerHTML = markup;')
        self.assertIn('other.innerHTML = markup;', extra)


# ---------- headers ----------

class RefusalLogTests(Harness):
    def refusal_lines(self):
        return [line for line in self.log.lines if ' 403 client=' in line]

    async def test_identity_refusals_keep_logging_bounded_client_classes(self):
        path = '/api/auth/waits'
        for client, login, label in (('100.64.0.10', LOGIN, 'dev'), ('100.64.0.10', LOGIN, 'dev'),
                                     ('100.64.0.16', LOGIN, 'edge'), (PEER, 'other@example.com', 'other')):
            status, _, body = await self.call('GET', path, forwarded_for=client, login=login, cookie=SENTINEL_CODE)
            self.assertEqual((status, body), (403, b'Forbidden\n'))
            self.assertEqual(self.refusal_lines()[-1], f'ui: GET {path} 403 client={label} reason=identity')
        self.assertEqual(len(self.refusal_lines()), 4)
        self.assertEqual((await self.call('GET', '/' + SENTINEL_CODE, login=None))[0], 403)
        self.assertEqual(self.refusal_lines()[-1], 'ui: GET - 403 client=other reason=identity')
        self.transport = 'proxy'
        await self.restart_ui()
        with patch.object(server, 'read_proxy', AsyncMock(return_value=(ui_settings.address('100.64.0.16'), HOST))):
            self.assertEqual((await self.call('GET', path))[0], 403)
        self.assertEqual(self.refusal_lines()[-1], 'ui: request-head 403 client=edge reason=identity')

        app = server.App(self.facade, self.settings, transport='proxy')
        app.whois_node = AsyncMock(return_value=OWNER_NODE)
        request = web.Request('GET', '/browser', {'host': HOST, web.VIEWER_PROBE_HEADER: 'a' * 32}, b'')
        request.proxy = ui_settings.address(PEER), HOST

        async def address_refresh_during_probe(*args):
            app.started_addresses[PEER] = GATEWAY
            return {}

        with patch.object(asyncio, 'to_thread', address_refresh_during_probe):
            with self.assertRaises(web.HTTPError) as refused:
                await app.identity(request, self.settings)
        self.assertEqual(refused.exception.status, 403)
        self.assertEqual(request.client_class, 'edge')
        app.whois_node.assert_not_awaited()

    async def test_missing_session_on_an_owner_request_is_logged_as_session(self):
        self.assertEqual((await self.call('GET', '/api/status'))[0], 403)
        self.assertEqual(self.refusal_lines(), ['ui: GET /api/status 403 client=tailnet-owner reason=session'])

    async def test_wrong_csrf_on_an_existing_session_is_logged_as_csrf(self):
        cookie, _ = await self.session()
        status, _, body = await self.api('POST', '/api/control/takeover', {}, cookie=cookie, csrf=SENTINEL_CODE)
        self.assertEqual((status, body), (403, b'Forbidden\n'))
        self.assertEqual(self.refusal_lines(), ['ui: POST /api/control/takeover 403 client=tailnet-owner reason=csrf'])

    async def test_origin_and_fetch_metadata_refusals_are_logged_as_site(self):
        cookie, csrf = await self.session()
        status, _, _ = await self.api('POST', '/api/control/takeover', {}, cookie=cookie, csrf=csrf,
                                      origin='https://elsewhere.invalid')
        self.assertEqual(status, 403)
        status, _, _ = await self.api('GET', '/api/status', cookie=cookie, csrf=csrf,
                                      headers=[('Sec-Fetch-Site', 'cross-site')])
        self.assertEqual(status, 403)
        self.assertEqual(self.refusal_lines(), ['ui: POST /api/control/takeover 403 client=tailnet-owner reason=site',
                                                'ui: GET /api/status 403 client=tailnet-owner reason=site'])


class HeaderTests(Harness):
    def assert_security(self, headers, *, cached=False):
        csp = headers['content-security-policy'][0]
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("default-src 'self'", csp) if 'sandbox' not in csp else self.assertIn("default-src 'none'", csp)
        self.assertEqual(headers['x-content-type-options'], ['nosniff'])
        self.assertEqual(headers['referrer-policy'], ['no-referrer'])
        self.assertEqual(headers['x-frame-options'], ['DENY'])
        if not cached:
            self.assertEqual(headers['cache-control'], ['no-store'])

    async def test_pages_api_refusals_and_errors_carry_the_headers(self):
        cookie, csrf = await self.session()
        answers = [await self.call('GET', p, cookie=cookie) for p in ('/', '/files', '/passwords', '/nowhere')]
        answers.append(await self.call('GET', '/', login=None))
        answers.append(await self.api('GET', '/api/pm/tree', cookie=cookie, csrf=csrf))
        answers.append(await self.api('POST', '/api/pm/reveal', {'account': ACCOUNT, 'field': 'PASSWORD'},
                                      cookie=cookie, csrf=csrf))
        answers.append(await self.api('POST', '/api/pm/reveal', {'account': '/x/y/z/', 'field': 'PASSWORD'},
                                      cookie=cookie, csrf=csrf))
        for status, headers, _ in answers:
            with self.subTest(status=status):
                self.assert_security(headers)

    async def test_pages_use_no_inline_script_or_external_source(self):
        for path in (UI / 'pages').glob('*.html'):
            text = path.read_text()
            with self.subTest(path.name):
                self.assertNotRegex(text, r'<script(?![^>]*\bsrc=)[^>]*>')
                self.assertNotRegex(text, r'\son[a-z]+=')
                self.assertNotRegex(text, r'(?:src|href)="(?:https?:)?//')

    async def test_static_files_are_versioned_and_cacheable(self):
        prefix = server.Assets().prefix
        status, headers, body = await self.call('GET', prefix + 'novnc/core/rfb.js')
        self.assertEqual(status, 200)
        self.assertEqual(headers['content-type'], ['text/javascript; charset=utf-8'])
        self.assertIn('immutable', headers['cache-control'][0])
        self.assert_security(headers, cached=True)
        self.assertEqual((await self.call('GET', prefix + '../pages/renovation/browser.html'))[0], 404)
        self.assertEqual((await self.call('GET', '/static/0000000000000000/app/ui.css'))[0], 404)
        self.assertEqual((await self.call('GET', prefix + 'novnc/PROVENANCE.json'))[0], 404)

    async def test_phone_sheets_block_in_the_head_and_viewer_documents_keep_their_own_sheets(self):
        """Phone uses the common template with blocking sheets and the same self-only style policy."""
        prefix = server.Assets().prefix
        for path, sheets in (('/browser', ['om-font.css', 'om-ui.css', 'om-secondary.css', 'om-browser.css']),
                             ('/agents', ['om-font.css', 'om-ui.css', 'om-agents.css']),
                             *((path, ['om-font.css', 'om-ui.css', 'om-secondary.css', 'om-phone.css'])
                               for path in server.PHONE_ROUTES)):
            with self.subTest(path=path):
                status, headers, body = await self.call('GET', path)
                self.assertEqual(status, 200)
                head = body.split(b'</head>', 1)[0]
                links = re.findall(rb'<link rel="stylesheet" href="([^"]+)">', head)
                self.assertEqual([link.decode().removeprefix(ORIGIN) for link in links], [prefix + 'app/' + s for s in sheets])
                self.assertNotIn(b'<link rel="stylesheet"', body.split(b'</head>', 1)[1])
                self.assertNotIn(b'rel="preload"', body)
                if path not in server.PHONE_ROUTES:
                    self.assertNotIn(b'om-phone.css', body)
                self.assertNotIn(b'<style', body)
                policy = [part.strip() for part in headers['content-security-policy'][0].split(';')]
                self.assertIn("style-src 'self'", policy)
                self.assertEqual(headers['cache-control'], ['no-store'])
        for file in ('om-phone.css', 'theme.css', 'ui.css'):
            with self.subTest(file=file):
                status, headers, _ = await self.call('GET', prefix + 'app/' + file)
                self.assertEqual((status, headers['cache-control']), (200, ['private, max-age=31536000, immutable']))

    async def test_versioned_scripts_and_styles_offer_gzip_and_identity(self):
        prefix = server.Assets().prefix
        for file in ('om-page-agents.js', 'om-ui.css'):
            target = prefix + 'app/' + file
            with self.subTest(file=file):
                status, plain_headers, plain = await self.call('GET', target, headers=[('Accept-Encoding', 'gzip;q=0')])
                self.assertEqual(status, 200)
                self.assertEqual(plain, (UI / 'static' / file).read_bytes())
                self.assertNotIn('content-encoding', plain_headers)
                status, headers, zipped = await self.call('GET', target, headers=[('Accept-Encoding', 'br, gzip')])
                self.assertEqual(status, 200)
                self.assertEqual(headers['content-encoding'], ['gzip'])
                self.assertEqual(headers['vary'], plain_headers['vary'])
                self.assertEqual(headers['vary'], ['Accept-Encoding'])
                self.assertEqual(headers['cache-control'], ['private, max-age=31536000, immutable'])
                self.assertEqual(int(headers['content-length'][0]), len(zipped))
                self.assertEqual(gzip.decompress(zipped), plain)


class FramedHeaderTests(Harness):
    settings = dict(SETTINGS, frame_ancestors=['https://meta.example.ts.net'])

    async def test_frame_ancestors_come_from_the_settings(self):
        status, headers, _ = await self.call('GET', '/')
        self.assertIn('frame-ancestors https://meta.example.ts.net', headers['content-security-policy'][0])
        self.assertNotIn('x-frame-options', headers)

    async def test_a_same_site_frame_the_owner_allowed_starts_a_session(self):
        framed = [('Sec-Fetch-Site', 'same-site'), ('Sec-Fetch-Dest', 'iframe')]
        status, headers, _ = await self.call('GET', '/', headers=framed)
        self.assertEqual(status, 200)
        self.assertIn('set-cookie', headers)
        self.assertEqual((await self.call('GET', '/', headers=[('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Dest', 'iframe')]))[0],
                         403)


class SessionSocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_waiting_socket_observes_committed_eviction_and_revocation(self):
        sessions = web.Sessions(limit=1)
        _, original = sessions.create(LOGIN, ORIGIN)
        watcher = asyncio.create_task(sessions.wait_for_socket_end(original))
        await asyncio.sleep(0)
        self.assertFalse(watcher.done())
        _, replacement = sessions.create(LOGIN, ORIGIN)
        self.assertEqual(await asyncio.wait_for(watcher, 1), 'session evicted')

        with patch.object(sessions, '_save', return_value=False):
            self.assertFalse(sessions._replace({}))
            self.assertIsNone(sessions.socket_end_reason(replacement))
        self.assertTrue(sessions._replace({}))
        self.assertEqual(await sessions.wait_for_socket_end(replacement), 'session revoked')

    def test_socket_activity_renews_idle_and_never_the_lifetime(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(web.time, 'time') as clock:
            clock.return_value = 10_000
            path = pathlib.Path(tmp) / 'sessions.json'
            sessions = web.Sessions(idle=10, lifetime=15, state=path)
            value, session = sessions.create(LOGIN, ORIGIN)
            clock.return_value += 9
            sessions.touch_socket(session)
            self.assertTrue(sessions.dirty)
            sessions.flush()
            clock.return_value += 1
            restored = web.Sessions(idle=10, lifetime=15, state=path)
            request = web.Request('GET', '/api/status', {'cookie': f'{web.COOKIE}={value}'}, b'')
            self.assertIsNotNone(restored.find(request, LOGIN, ORIGIN))
            self.assertIsNone(sessions.socket_end_reason(session))
            clock.return_value += 5
            sessions.touch_socket(session)
            self.assertEqual(session.seen, 10_009)
            self.assertEqual(sessions.socket_end_reason(session), 'session lifetime expired')

    def test_socket_idle_expiry_at_the_deadline_cannot_be_renewed(self):
        with patch.object(web.time, 'time', return_value=10_000) as clock:
            sessions = web.Sessions(idle=10)
            _, session = sessions.create(LOGIN, ORIGIN)
            clock.return_value += 10
            sessions.touch_socket(session)
            self.assertEqual(session.seen, 10_000)
            self.assertEqual(sessions.socket_end_reason(session), 'session idle expired')

    async def test_eviction_expiry_and_flush_never_block_on_worker_commit_lock(self):
        import threading
        import time

        for mode in ('evict', 'expire', 'flush'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                path = pathlib.Path(tmp) / 'sessions.json'
                now = [10_000.0]
                with patch.object(web.time, 'time', side_effect=lambda: now[0]):
                    sessions = web.Sessions(idle=10, limit=1 if mode == 'evict' else 4, state=path)
                    old_cookie, old_session = sessions.create(LOGIN, ORIGIN)
                    entered = threading.Event()
                    release = threading.Event()

                    def worker():
                        ctx = sessions.commit_election(old_session) if hasattr(sessions, 'commit_election') else old_session.commit_lock
                        with ctx:
                            entered.set()
                            release.wait(timeout=0.25)

                    thread = threading.Thread(target=worker, daemon=True)
                    thread.start()
                    try:
                        self.assertTrue(await asyncio.to_thread(entered.wait, 5.0))
                        t0 = time.monotonic()
                        new_cookie = None
                        if mode == 'evict':
                            created = sessions.create(LOGIN, ORIGIN)
                            self.assertIsNotNone(created)
                            new_cookie, _ = created
                        elif mode == 'expire':
                            now[0] += 11
                            req = web.Request('GET', '/api/status', {'cookie': f'{web.COOKIE}={old_cookie}'}, b'')
                            self.assertIsNone(sessions.find(req, LOGIN, ORIGIN))
                        else:
                            sessions.touch_socket(old_session)
                            now[0] += 11
                            sessions.flush()
                        elapsed = time.monotonic() - t0
                        self.assertLess(elapsed, 0.05)
                        self.assertTrue(old_session.revoked.is_set())
                        self.assertTrue(old_session.removed.is_set())
                        self.assertFalse(sessions.live_grant_ok(
                            old_session, digest=old_session.digest, login=LOGIN, origin=ORIGIN,
                            admitted_seen=10_000.0, admitted_deadline=10_010.0,
                        ))
                    finally:
                        release.set()
                        await asyncio.to_thread(thread.join, 5.0)

                    # Durable state reflects removal after writer settles.
                    restored = web.Sessions(idle=10, limit=4, state=path)
                    old_req = web.Request('GET', '/api/status', {'cookie': f'{web.COOKIE}={old_cookie}'}, b'')
                    self.assertIsNone(restored.find(old_req, LOGIN, ORIGIN))
                    if new_cookie is not None:
                        new_req = web.Request('GET', '/api/status', {'cookie': f'{web.COOKIE}={new_cookie}'}, b'')
                        self.assertIsNotNone(restored.find(new_req, LOGIN, ORIGIN))

    async def test_a34_1_contended_eviction_persists_promptly_after_settle_write_failure_or_io_lock_race(self):
        import threading
        import time

        # 1. Transient write failure in worker settle_pending recovers promptly without 60s flush or viewer stall.
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'sessions-fail.json'
            now = [20_000.0]
            with patch.object(web.time, 'time', side_effect=lambda: now[0]):
                sessions = web.Sessions(idle=60, limit=1, state=path)
                old_cookie, old_session = sessions.create(LOGIN, ORIGIN)
                entered = threading.Event()
                release = threading.Event()
                real_save = sessions._save
                save_calls = {'n': 0}

                def flaky_save(table):
                    save_calls['n'] += 1
                    if save_calls['n'] == 1:
                        sessions.write_failed = True
                        sessions.dirty = True
                        return False
                    return real_save(table)

                def worker():
                    with sessions.commit_election(old_session):
                        entered.set()
                        release.wait(timeout=0.5)

                with patch.object(sessions, '_save', side_effect=flaky_save):
                    thread = threading.Thread(target=worker, daemon=True)
                    thread.start()
                    try:
                        self.assertTrue(await asyncio.to_thread(entered.wait, 5.0))
                        t0 = time.monotonic()
                        new_cookie, _ = sessions.create(LOGIN, ORIGIN)
                        self.assertLess(time.monotonic() - t0, 0.05)
                    finally:
                        release.set()
                        await asyncio.to_thread(thread.join, 5.0)

                    # Do NOT call flush(): prompt async retry must settle durability quickly without blocking the loop.
                    deadline = time.monotonic() + 1.0
                    while sessions._pending_settlement and time.monotonic() < deadline:
                        loop = asyncio.get_running_loop()
                        hb = loop.create_future()
                        t_hb = time.monotonic()
                        loop.call_soon(lambda: hb.set_result(time.monotonic() - t_hb))
                        self.assertLess(await asyncio.wait_for(hb, timeout=0.5), 0.05)
                        await asyncio.sleep(0.02)

                self.assertFalse(sessions._pending_settlement)
                self.assertFalse(sessions.write_failed)
                self.assertGreaterEqual(save_calls['n'], 2)
                restored = web.Sessions(idle=60, limit=1, state=path)
                old_req = web.Request('GET', '/api/status', {'cookie': f'{web.COOKIE}={old_cookie}'}, b'')
                new_req = web.Request('GET', '/api/status', {'cookie': f'{web.COOKIE}={new_cookie}'}, b'')
                self.assertIsNone(restored.find(old_req, LOGIN, ORIGIN))
                self.assertIsNotNone(restored.find(new_req, LOGIN, ORIGIN))

        # 2. _io_lock exit race leaving _pending_settlement set also persists promptly without 60s flush.
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'sessions-race.json'
            now = [21_000.0]
            with patch.object(web.time, 'time', side_effect=lambda: now[0]):
                sessions = web.Sessions(idle=60, limit=1, state=path)
                old_cookie, _ = sessions.create(LOGIN, ORIGIN)
                io_held = threading.Event()
                release_io = threading.Event()

                def hold_io_and_exit():
                    with sessions._io_lock:
                        io_held.set()
                        release_io.wait(timeout=0.5)

                thread = threading.Thread(target=hold_io_and_exit, daemon=True)
                thread.start()
                try:
                    self.assertTrue(await asyncio.to_thread(io_held.wait, 5.0))
                    t0 = time.monotonic()
                    new_cookie, _ = sessions.create(LOGIN, ORIGIN)
                    self.assertLess(time.monotonic() - t0, 0.05)
                    self.assertTrue(sessions._pending_settlement)
                finally:
                    release_io.set()
                    await asyncio.to_thread(thread.join, 5.0)

                deadline = time.monotonic() + 1.0
                while sessions._pending_settlement and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)

                self.assertFalse(sessions._pending_settlement)
                restored = web.Sessions(idle=60, limit=1, state=path)
                old_req = web.Request('GET', '/api/status', {'cookie': f'{web.COOKIE}={old_cookie}'}, b'')
                new_req = web.Request('GET', '/api/status', {'cookie': f'{web.COOKIE}={new_cookie}'}, b'')
                self.assertIsNone(restored.find(old_req, LOGIN, ORIGIN))
                self.assertIsNotNone(restored.find(new_req, LOGIN, ORIGIN))

    async def test_a34_3_touch_nondeferred_returns_without_blocking_when_settle_pending_holds_io_lock(self):
        import threading
        import time

        self.assertIsNotNone(web.Sessions._touch.__doc__)
        self.assertIn('_io_lock', web.Sessions._touch.__doc__)
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'sessions-touch.json'
            now = [30_000.0]
            with patch.object(web.time, 'time', side_effect=lambda: now[0]):
                sessions = web.Sessions(idle=60, limit=4, state=path)
                cookie, session = sessions.create(LOGIN, ORIGIN)
                now[0] += 5.0
                sessions.touch_socket(session)
                self.assertTrue(sessions._pending_settlement)

                in_save = threading.Event()
                release_save = threading.Event()
                real_save = sessions._save
                save_calls = {'n': 0}

                def slow_first_save(table):
                    save_calls['n'] += 1
                    if save_calls['n'] == 1:
                        in_save.set()
                        release_save.wait(timeout=0.5)
                    return real_save(table)

                with patch.object(sessions, '_save', side_effect=slow_first_save):
                    worker = threading.Thread(target=sessions.settle_pending, daemon=True)
                    worker.start()
                    try:
                        self.assertTrue(await asyncio.to_thread(in_save.wait, 5.0))
                        now[0] += 10.0
                        t0 = time.monotonic()
                        # Non-deferred touch while settle_pending holds _io_lock returns immediately without blocking.
                        sessions.touch(session, used=True, defer=False)
                        elapsed = time.monotonic() - t0
                        self.assertLess(elapsed, 0.05)
                        self.assertEqual(session.seen, 30_015.0)
                        self.assertTrue(sessions._pending_settlement)
                    finally:
                        release_save.set()
                        await asyncio.to_thread(worker.join, 5.0)

                self.assertFalse(sessions._pending_settlement)
                self.assertGreaterEqual(save_calls['n'], 2)
                restored = web.Sessions(idle=60, limit=4, state=path)
                req = web.Request('GET', '/api/status', {'cookie': f'{web.COOKIE}={cookie}'}, b'')
                found = restored.find(req, LOGIN, ORIGIN)
                self.assertIsNotNone(found)
                self.assertEqual(found.seen, 30_015.0)

    async def test_a36_6_schedule_settle_retry_after_loop_closed_spawns_no_timer_threads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'sessions-closed-loop.json'
            sessions = web.Sessions(idle=60, limit=4, state=path)
            _, session = sessions.create(LOGIN, ORIGIN)
            closed_loop = asyncio.new_event_loop()
            closed_loop.close()
            self.assertTrue(closed_loop.is_closed())
            with sessions._state_lock:
                sessions._loop = closed_loop
                sessions._version += 1
                sessions._pending_settlement = True
                sessions._retry_scheduled = False
                sessions._retry_attempts = 0
            with patch.object(web.threading, 'Timer') as timer_cls:
                sessions._schedule_settle_retry(delay=0.01)
                timer_cls.assert_not_called()
            self.assertFalse(sessions._retry_scheduled)


class SessionLimitTests(unittest.TestCase):
    def test_a_new_session_never_pushes_out_one_in_use(self):
        sessions = web.Sessions(limit=3)
        made = [sessions.create('owner@example.com', ORIGIN) for _ in range(3)]
        for _, s in made[:2]:
            s.used = True
        made[2][1].seen -= 10
        self.assertIsNotNone(sessions.create('owner@example.com', ORIGIN))
        self.assertNotIn(made[2][1], sessions.by_digest.values(), 'the unused one gave way')
        for s in sessions.by_digest.values():
            s.used = True
        self.assertIsNone(sessions.create('owner@example.com', ORIGIN), 'none gives way when every session is in use')
        self.assertEqual({s for _, s in made[:2]} <= set(sessions.by_digest.values()), True)

    def test_oldest_idle_is_evicted_durably_before_recent_or_connected_sessions(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(web.time, 'time') as clock:
            path = pathlib.Path(tmp) / 'sessions.json'
            clock.return_value = 10_000
            sessions = web.Sessions(limit=4, state=path)
            active_socket, connected = sessions.create(LOGIN, ORIGIN)
            sessions.touch(connected, used=True)
            connected.connections += 1
            clock.return_value += 1
            oldest_idle, idle = sessions.create(LOGIN, ORIGIN)
            sessions.touch(idle, used=True)
            clock.return_value += 1
            newer_idle, _ = sessions.create(LOGIN, ORIGIN)
            clock.return_value += web.SESSION_ACTIVE
            recent, used = sessions.create(LOGIN, ORIGIN)
            sessions.touch(used, used=True)
            newest, _ = sessions.create(LOGIN, ORIGIN)

            self.assertNotIn(web.Sessions._digest(oldest_idle), json.loads(path.read_text())['sessions'])
            restored = web.Sessions(limit=4, state=path)
            for value in (active_socket, newer_idle, recent, newest):
                self.assertIsNotNone(restored.find(self.request(value), LOGIN, ORIGIN))
            self.assertIsNone(restored.find(self.request(oldest_idle), LOGIN, ORIGIN))

    def test_restart_keeps_the_original_cookie_and_csrf_and_the_age_limits(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(web.time, 'time') as clock:
            path = pathlib.Path(tmp) / 'sessions.json'
            clock.return_value = 10_000
            sessions = web.Sessions(idle=10, lifetime=21, state=path)
            value, session = sessions.create(LOGIN, ORIGIN)
            idle_value, _ = sessions.create(LOGIN, ORIGIN)
            request = self.request(value, csrf=session.csrf)
            key = path.with_suffix('.key')
            key_bytes = key.read_bytes()
            for file in (key, path):
                self.assertEqual(file.stat().st_mode & 0o777, 0o600)
                self.assertNotIn(value, file.read_text())
                self.assertNotIn(session.csrf, file.read_text())

            clock.return_value += 9
            sessions.touch(session, used=True)
            clock.return_value += 2
            restarted = web.Sessions(idle=10, lifetime=21, state=path)
            self.assertIsNone(restarted.find(request, 'intruder@example.com', ORIGIN))
            self.assertIsNone(restarted.find(request, LOGIN, ORIGIN + ':8443'))
            alive = restarted.find(request, LOGIN, ORIGIN)
            self.assertTrue(web.csrf_ok(request, alive))
            self.assertEqual(key.read_bytes(), key_bytes)
            self.assertIsNone(restarted.find(self.request(idle_value), LOGIN, ORIGIN))
            self.assertNotIn(web.Sessions._digest(idle_value), json.loads(path.read_text())['sessions'])

            clock.return_value += 7
            restarted.touch(alive, used=True)
            clock.return_value += 4
            self.assertIsNone(restarted.find(request, LOGIN, ORIGIN))
            self.assertEqual(json.loads(path.read_text())['sessions'], {})
            self.assertIsNone(web.Sessions(state=path).find(request, LOGIN, ORIGIN))

    def test_unreadable_or_corrupt_state_fails_closed(self):
        for cause in ('corrupt', 'too deeply nested', 'not private', 'missing key'):
            with self.subTest(cause=cause), tempfile.TemporaryDirectory() as tmp:
                path = pathlib.Path(tmp) / 'sessions.json'
                value, _ = web.Sessions(state=path).create(LOGIN, ORIGIN)
                if cause == 'corrupt':
                    path.write_text('{"version":')
                elif cause == 'too deeply nested':
                    path.write_text('[' * 1100 + ']' * 1100)
                elif cause == 'not private':
                    path.chmod(0o644)
                else:
                    path.with_suffix('.key').unlink()
                self.assertIsNone(web.Sessions(state=path).find(self.request(value), LOGIN, ORIGIN))
                if cause == 'missing key':
                    self.assertIsNone(web.Sessions(state=path).find(self.request(value), LOGIN, ORIGIN))

    def test_failed_eviction_write_keeps_the_previous_session_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'sessions.json'
            sessions = web.Sessions(limit=1, state=path)
            value, _ = sessions.create(LOGIN, ORIGIN)
            before = path.read_bytes()
            with patch.object(web, '_write_private_json', side_effect=OSError), self.assertLogs('om_browser_ui', 'WARNING'):
                with self.assertRaises(web.HTTPError) as failure:
                    sessions.create(LOGIN, ORIGIN)
            self.assertEqual(failure.exception.status, 503)
            self.assertEqual(path.read_bytes(), before)
            self.assertIsNotNone(sessions.find(self.request(value), LOGIN, ORIGIN))
            self.assertIsNotNone(web.Sessions(limit=1, state=path).find(self.request(value), LOGIN, ORIGIN))

    def test_expiry_is_definitive_only_after_its_removal_is_saved(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(web.time, 'time') as clock:
            path = pathlib.Path(tmp) / 'sessions.json'
            clock.return_value = 10_000
            sessions = web.Sessions(idle=10, state=path)
            value, _ = sessions.create(LOGIN, ORIGIN)
            request = self.request(value)
            clock.return_value += 11
            with patch.object(web, '_write_private_json', side_effect=OSError), self.assertLogs('om_browser_ui', 'WARNING'):
                for active in (sessions, web.Sessions(idle=10, state=path)):
                    with self.assertRaises(web.HTTPError) as failed:
                        active.find(request, LOGIN, ORIGIN)
                    self.assertEqual(failed.exception.status, 503)
            clock.return_value -= 5
            restarted = web.Sessions(idle=10, state=path)
            self.assertIsNotNone(restarted.find(request, LOGIN, ORIGIN))
            clock.return_value += 6
            self.assertIsNone(restarted.find(request, LOGIN, ORIGIN))
            clock.return_value -= 5
            self.assertIsNone(web.Sessions(idle=10, state=path).find(request, LOGIN, ORIGIN))

    def test_permissive_staging_names_are_never_used_to_write_private_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'sessions.json'
            files = (path, path.with_suffix('.key'))
            stale = [p.with_name('.' + p.name + '.new') for p in files]
            for temp in stale:
                temp.write_text('old staging file')
                temp.chmod(0o644)
            sessions = web.Sessions(state=path)
            value, _ = sessions.create(LOGIN, ORIGIN)
            for live, temp in zip(files, stale):
                self.assertEqual(live.stat().st_mode & 0o777, 0o600)
                self.assertEqual(live.stat().st_uid, os.geteuid())
                self.assertEqual(temp.read_text(), 'old staging file')
            self.assertIsNotNone(web.Sessions(state=path).find(self.request(value), LOGIN, ORIGIN))

    @staticmethod
    def request(value, csrf=''):
        return web.Request('GET', '/api/status', {'cookie': f'{web.COOKIE}={value}', web.CSRF_HEADER: csrf}, b'')


# ---------- the RFB filter, no I/O ----------

def key_event(down=1, keysym=0x61):
    return struct.pack('>BBHI', 4, down, 0, keysym)


def qemu_key(down=1, keysym=0x61, keycode=30):
    return struct.pack('>BBHII', 255, 0, down, keysym, keycode)


def pointer_event(mask=1, x=10, y=20):
    return struct.pack('>BBHH', 5, mask, x, y)


def fb_request(incremental=1):
    return struct.pack('>BBHHHH', 3, incremental, 0, 0, 1024, 768)


def cut_text(text=b'hello'):
    return struct.pack('>BxxxI', 6, len(text)) + text


def extended_clipboard(action, extra=b''):
    payload = struct.pack('>I', action | 1) + extra
    return struct.pack('>Bxxxi', 6, -len(payload)) + payload


HANDSHAKE = b'RFB 003.008\n' + b'\x01' + b'\x00'
EXTENDED_CLIPBOARD = -1063131698      # the extended clipboard pseudo-encoding, 0xc0a1e5ce


class FilterTests(unittest.TestCase):
    def run_filter(self, data, chunks=None):
        f = rfb.ClientFilter()
        out = []
        for part in (chunks or [data]):
            f.feed(part)
            out += f.items()
        return out

    def test_the_handshake_passes_with_the_shared_flag_forced(self):
        items = self.run_filter(HANDSHAKE)
        self.assertEqual([(k, d) for k, d, _ in items],
                         [('pass', b'RFB 003.008\n'), ('pass', b'\x01'), ('pass', b'\x01' + rfb.NEGOTIATION)])

    def test_the_clipboard_is_negotiated_before_anything_the_viewer_sends(self):
        """VIEWER13-1: a viewer that sends no SetEncodings keeps Raw and the plain clipboard, which Xvnc pushes at every
        change; the proxy's own SetEncodings and capabilities go with ClientInit."""
        caps = struct.pack('>BxxxiII', 6, -8, rfb.CLIP_CAPS | rfb.CLIP_REQUEST | rfb.CLIP_PEEK | rfb.CLIP_NOTIFY
                           | rfb.CLIP_PROVIDE | 1, 0)
        self.assertEqual(rfb.NEGOTIATION, struct.pack('>BxHii', 2, 2, 0, EXTENDED_CLIPBOARD) + caps)

    def test_a_handshake_other_than_rfb_3_7_or_3_8_with_none_is_refused(self):
        for data in (b'RFB 003.003\n', b'RFB 003.889\n', b'HTTP/1.1 200\n', b'RFB 003.008\n\x02'):
            with self.subTest(data=data), self.assertRaises(rfb.Violation):
                self.run_filter(data)
        self.run_filter(b'RFB 003.007\n\x01\x00')

    def test_messages_are_classified(self):
        encodings = struct.pack('>BxH', 2, 3) + struct.pack('>iii', 7, -316, -239)
        fence = struct.pack('>BxxxIB', 248, 0x80000000, 4) + b'abcd'
        desktop = struct.pack('>BxHHBx', 251, 800, 600, 1) + bytes(16)
        qemu = struct.pack('>BBHII', 255, 0, 1, 0x61, 30)
        stream = (HANDSHAKE + bytes([0]) + bytes(19) + encodings + fb_request() + key_event() + pointer_event()
                  + cut_text() + struct.pack('>BBHHHH', 150, 1, 0, 0, 10, 10) + fence + struct.pack('>BxBB', 250, 1, 2)
                  + desktop + qemu)
        names = [(k, n) for k, _, n in self.run_filter(stream)[3:]]
        self.assertEqual(names, [('pass', 'SetPixelFormat'), ('pass', 'SetEncodings'),
                                 ('pass', 'FramebufferUpdateRequest'), ('input', 'KeyEvent'), ('input', 'PointerEvent'),
                                 ('input', 'ClientCutText'), ('pass', 'EnableContinuousUpdates'), ('pass', 'ClientFence'),
                                 ('input', 'xvp'), ('drop', 'SetDesktopSize'), ('input', 'QEMUExtendedKeyEvent')])

    def test_a_stream_split_anywhere_parses_the_same(self):
        stream = HANDSHAKE + key_event() + cut_text(b'x' * 300) + pointer_event() + fb_request()
        whole = self.run_filter(stream)
        for size in (1, 2, 3, 7, 64):
            with self.subTest(size=size):
                parts = [stream[i:i + size] for i in range(0, len(stream), size)]
                self.assertEqual(self.run_filter(None, parts), whole)

    def test_extended_mouse_buttons_are_never_negotiated(self):
        encodings = struct.pack('>BxH', 2, 5) + struct.pack('>iiiii', 7, -316, -305, -239, EXTENDED_CLIPBOARD)
        (_, data, _), = self.run_filter(HANDSHAKE + encodings)[3:]
        self.assertEqual(data, struct.pack('>BxH', 2, 3) + struct.pack('>iii', 7, -239, EXTENDED_CLIPBOARD)
                         + rfb.CLIPBOARD_CAPS)

    def test_every_set_encodings_negotiates_the_extended_clipboard_with_no_unsolicited_text(self):
        """DELTA12A-2: without the extended clipboard Xvnc pushes its clipboard to the viewer as plain text, and
        with it but no capabilities it assumes unsolicited text; both reach a viewer without control."""
        caps = struct.pack('>BxxxiII', 6, -8, rfb.CLIP_CAPS | rfb.CLIP_REQUEST | rfb.CLIP_PEEK | rfb.CLIP_NOTIFY
                           | rfb.CLIP_PROVIDE | 1, 0)
        self.assertEqual(rfb.CLIPBOARD_CAPS, caps)
        for asked in ([7], [7, EXTENDED_CLIPBOARD]):
            with self.subTest(asked=asked):
                message = struct.pack('>BxH', 2, len(asked)) + struct.pack('>' + 'i' * len(asked), *asked)
                (kind, data, _), = self.run_filter(HANDSHAKE + message)[3:]
                self.assertEqual(kind, 'pass')
                self.assertEqual(data, struct.pack('>BxHii', 2, 2, 7, EXTENDED_CLIPBOARD) + caps)

    def test_the_viewers_capabilities_reach_the_server_only_as_the_proxys_own(self):
        """DELTA12A-2, R447B-1: a size accepts unsolicited data, and without notify among the actions Xvnc sends a change
        at once; whatever a viewer advertises, the server gets CLIPBOARD_CAPS (noVNC's own, byte for byte)."""
        A = rfb.CLIP_CAPS
        for actions, formats, sizes in ((rfb.CLIP_NOTIFY, 1, [1 << 20]), (rfb.CLIP_NOTIFY, 1 | 2 | 4, [5, 6, 7]), (0, 1, [0]),
                                        (rfb.CLIP_PROVIDE, 1, [0]), (rfb.CLIP_REQUEST | rfb.CLIP_PEEK | rfb.CLIP_PROVIDE, 1, [0]),
                                        (rfb.CLIP_REQUEST | rfb.CLIP_PEEK | rfb.CLIP_NOTIFY | rfb.CLIP_PROVIDE, 1, [0])):
            with self.subTest(actions=hex(actions), sizes=sizes):
                payload = struct.pack('>I', A | actions | formats) + struct.pack('>' + 'I' * len(sizes), *sizes)
                (kind, data, _), = self.run_filter(HANDSHAKE + struct.pack('>Bxxxi', 6, -len(payload)) + payload)[3:]
                self.assertEqual(kind, 'pass')
                self.assertEqual(data, rfb.CLIPBOARD_CAPS)
        for payload in (struct.pack('>II', rfb.CLIP_CAPS | 3, 5), struct.pack('>III', rfb.CLIP_CAPS | 1, 5, 6)):
            with self.subTest(payload=payload), self.assertRaises(rfb.Violation):   # a size per format, no more
                self.run_filter(HANDSHAKE + struct.pack('>Bxxxi', 6, -len(payload)) + payload)

    def test_extended_clipboard_negotiation_passes_and_content_needs_control(self):
        caps = extended_clipboard(rfb.CLIP_CAPS | rfb.CLIP_REQUEST | rfb.CLIP_NOTIFY | rfb.CLIP_PROVIDE, struct.pack('>I', 1 << 20))
        stream = HANDSHAKE + caps + extended_clipboard(rfb.CLIP_REQUEST) + extended_clipboard(rfb.CLIP_PEEK) \
            + extended_clipboard(rfb.CLIP_NOTIFY) + extended_clipboard(rfb.CLIP_PROVIDE, b'zlibdata')
        # Only the capabilities pass without control; a request or peek for the desktop's clipboard needs it too
        # (DELTA11B-1: the viewer writes what it gets to the owner's device).
        self.assertEqual([k for k, _, _ in self.run_filter(stream)[3:]], ['pass', 'input', 'input', 'input', 'input'])
        with self.assertRaises(rfb.Violation):
            self.run_filter(HANDSHAKE + extended_clipboard(rfb.CLIP_NOTIFY | rfb.CLIP_PROVIDE))
        with self.assertRaises(rfb.Violation):
            self.run_filter(HANDSHAKE + struct.pack('>Bxxxi', 6, -2) + b'ab')

    def test_unknown_or_oversized_messages_are_violations(self):
        for data in (bytes([1]) + bytes(20), bytes([7]) + bytes(20), bytes([253]) + bytes(20), bytes([127]) + bytes(8),
                     struct.pack('>BBH', 255, 1, 0) + bytes(8), struct.pack('>BxxxIB', 248, 0, 65) + bytes(65),
                     struct.pack('>BxxxI', 6, rfb.MAX_CUT_TEXT + 1)):
            with self.subTest(kind=data[0]), self.assertRaises(rfb.Violation):
                self.run_filter(HANDSHAKE + data)


# ---------- the RFB proxy, end to end ----------

class Viewer:
    """A WebSocket viewer speaking RFB through the proxy."""

    def __init__(self, ws):
        self.ws = ws
        self.buf = bytearray()

    async def read(self, n):
        while len(self.buf) < n:
            data = await asyncio.wait_for(self.ws.recv(), 5)
            if data is None:
                raise ConnectionError('closed')
            self.buf += data
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    async def handshake(self):
        assert await self.read(12) == b'RFB 003.008\n'
        await self.ws.send(b'RFB 003.008\n')
        assert await self.read(2) == b'\x01\x01'
        await self.ws.send(b'\x01')
        assert await self.read(4) == bytes(4)
        await self.ws.send(b'\x00')                     # shared flag 0: the proxy makes it 1
        assert await self.read(len(SERVER_INIT)) == SERVER_INIT


class ViewerSocketExpiryTests(Harness):
    async def start_ui(self):
        self.sessions = web.Sessions(idle=0.125, lifetime=0.5, cookie_name=getattr(self, 'cookie_name', web.COOKIE))
        with patch.object(web, 'Sessions', return_value=self.sessions):
            await super().start_ui()

    async def open_viewer_socket(self, path, cookie):
        status, ws = await self.websocket(path, cookie=cookie)
        self.assertEqual(status, 101)
        self.assertIsNotNone(ws)
        return ws

    async def assert_socket_end(self, ws, reason):
        self.assertIsNone(await asyncio.wait_for(ws.recv(), 2))
        self.assertEqual(ws.close_code, om_ws.POLICY)
        self.assertEqual(ws.state.close_reason, reason)

    async def test_quiet_desktop_status_and_presence_close_when_the_session_goes_idle(self):
        with patch.object(web.time, 'time', return_value=10_000) as clock:
            cookie, csrf = await self.session()
            desktop = await self.open_viewer_socket('/ws/vnc', cookie)
            events = await self.open_viewer_socket('/ws/events', cookie)
            presence = await self.open_viewer_socket('/ws/presence', cookie)
            self.assertEqual(await asyncio.wait_for(desktop.recv(), 1), b'RFB 003.008\n')
            self.assertEqual(json.loads(await asyncio.wait_for(events.recv(), 1))['type'], 'status')
            clock.return_value += self.sessions.idle
            for ws in (desktop, events, presence):
                await self.assert_socket_end(ws, 'session idle expired')
            self.assertEqual((await self.api('GET', '/api/status', cookie=cookie, csrf=csrf))[0], 403)

    async def test_phone_presence_is_released_when_revoked_during_disconnect(self):
        closed = asyncio.Event()
        releasing = asyncio.Event()
        finish_publisher = asyncio.Event()
        revoked = asyncio.Event()
        viewer = object()
        close_session = server.ViewerSocket.close_session

        async def updates(phone):
            try:
                yield {'phone': phone}
                await asyncio.Future()
            finally:
                releasing.set()
                await finish_publisher.wait()

        async def close(handle, phone):
            self.assertIs(handle, viewer)
            self.assertEqual(phone, 'dev phone')
            closed.set()

        async def observe_revocation(ws, reason):
            await close_session(ws, reason)
            revoked.set()

        self.facade.viewer_updates = updates
        self.facade.viewer_open = AsyncMock(return_value=viewer)
        self.facade.viewer_close = close
        with (patch.object(web.time, 'time', return_value=10_000),
              patch.object(server.ViewerSocket, 'close_session', observe_revocation)):
            cookie, _ = await self.session()
            ws = await self.open_viewer_socket('/ws/presence?phone=dev%20phone', cookie)
            self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 1)), {'phone': 'dev phone'})
            await ws.close()
            try:
                await asyncio.wait_for(releasing.wait(), 1)
                self.assertTrue(self.sessions._replace({}))
                await asyncio.wait_for(revoked.wait(), 1)
            finally:
                finish_publisher.set()
            await asyncio.wait_for(closed.wait(), 1)

    async def test_revocation_aborts_an_upstream_writer_already_waiting_to_close(self):
        closing = asyncio.Event()
        aborted = asyncio.Event()
        open_vnc = rfb.open_vnc

        async def connect(path):
            reader, writer = await open_vnc(path)
            abort = writer.transport.abort

            def observe_abort():
                abort()
                aborted.set()

            async def blocked_close():
                closing.set()
                await asyncio.Future()

            writer.transport.abort = observe_abort
            writer.wait_closed = blocked_close
            return reader, writer

        with (patch.object(web.time, 'time', return_value=10_000),
              patch.object(rfb, 'open_vnc', connect)):
            cookie, _ = await self.session()
            ws = await self.open_viewer_socket('/ws/vnc', cookie)
            self.assertEqual(await asyncio.wait_for(ws.recv(), 1), b'RFB 003.008\n')
            await ws.close()
            await asyncio.wait_for(closing.wait(), 1)
            self.assertTrue(self.sessions._replace({}))
            await asyncio.wait_for(aborted.wait(), 1)

    async def test_revocation_aborts_the_external_writer_during_its_close_flush(self):
        closing = asyncio.Event()
        finish_flush = asyncio.Event()
        aborted = asyncio.Event()
        upgrade = server.App.upgrade

        async def observe_upgrade(app, *args, **kwargs):
            ws = await upgrade(app, *args, **kwargs)
            abort = ws.writer.transport.abort
            wait_closed = ws.writer.wait_closed

            def observe_abort():
                abort()
                aborted.set()
                finish_flush.set()

            async def blocked_flush():
                closing.set()
                await finish_flush.wait()
                await wait_closed()

            ws.writer.transport.abort = observe_abort
            ws.writer.wait_closed = blocked_flush
            return ws

        with (patch.object(web.time, 'time', return_value=10_000),
              patch.object(server.App, 'upgrade', observe_upgrade)):
            cookie, _ = await self.session()
            ws = await self.open_viewer_socket('/ws/presence', cookie)
            await ws.close()
            try:
                await asyncio.wait_for(closing.wait(), 1)
                self.assertTrue(self.sessions._replace({}))
                await asyncio.wait_for(aborted.wait(), 1)
            finally:
                finish_flush.set()

    async def test_foreground_watching_renews_idle_but_hidden_heartbeats_do_not(self):
        with patch.object(web.time, 'time', return_value=10_000) as clock:
            cookie, _ = await self.session()
            presence = await self.open_viewer_socket('/ws/presence', cookie)
            session, = self.sessions.by_digest.values()

            async def heartbeat(seq, visible, focused):
                await presence.send(json.dumps({'seq': seq, 'event': 'heartbeat', 'visible': visible, 'focused': focused}))
                reply = json.loads(await asyncio.wait_for(presence.recv(), 1))
                self.assertEqual(reply['seq'], seq)
                self.assertTrue(reply['ok'])

            clock.return_value += 0.0625
            await heartbeat(1, True, True)
            self.assertEqual(session.seen, 10_000.0625)
            clock.return_value += 0.0625
            await heartbeat(2, False, False)
            self.assertEqual(session.seen, 10_000.0625)
            clock.return_value += 0.0625
            await self.assert_socket_end(presence, 'session idle expired')

    async def test_admitted_desktop_input_renews_idle_without_extending_the_lifetime(self):
        with patch.object(web.time, 'time', return_value=10_000) as clock:
            cookie, _ = await self.session()
            desktop = await self.open_viewer_socket('/ws/vnc', cookie)
            await Viewer(desktop).handshake()
            session, = self.sessions.by_digest.values()
            key = key_event()
            clock.return_value += 0.03125
            await desktop.send(key + fb_request(0))
            await asyncio.wait_for(self.vnc.arrived.wait(), 1)
            self.assertEqual(session.seen, 10_000)
            self.assertEqual(self.vnc.clients[0]['received'], fb_request(0))

            self.facade.control = True
            for i in range(1, 8):
                clock.return_value = 10_000 + i * 0.0625
                self.vnc.arrived.clear()
                await desktop.send(key)
                await asyncio.wait_for(self.vnc.arrived.wait(), 1)
                self.assertEqual(session.seen, 10_000 + i * 0.0625)
            self.assertEqual(self.vnc.clients[0]['received'], fb_request(0) + key * 7)
            clock.return_value += 0.0625
            await self.assert_socket_end(desktop, 'session lifetime expired')

    async def test_revocation_closes_a_status_socket_with_its_facade_call_blocked(self):
        publishing = asyncio.Event()
        cancelled = asyncio.Event()

        async def status():
            publishing.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        self.facade.status = status
        with patch.object(web.time, 'time', return_value=10_000):
            cookie, _ = await self.session()
            events = await self.open_viewer_socket('/ws/events', cookie)
            await asyncio.wait_for(publishing.wait(), 1)
            self.assertTrue(self.sessions._replace({}))
            await self.assert_socket_end(events, 'session revoked')
            await asyncio.wait_for(cancelled.wait(), 1)

    async def test_revocation_during_status_disconnect_still_closes_the_subscription(self):
        listening = asyncio.Event()
        releasing = asyncio.Event()
        finish_listener = asyncio.Event()
        revoked = asyncio.Event()
        closed = asyncio.Event()
        close_session = server.ViewerSocket.close_session

        class Subscription:
            def __aiter__(self):
                return self

            async def __anext__(self):
                listening.set()
                try:
                    await asyncio.Future()
                finally:
                    releasing.set()
                    await finish_listener.wait()

            async def aclose(self):
                closed.set()

        async def observe_revocation(ws, reason):
            await close_session(ws, reason)
            revoked.set()

        self.facade.subscribe = Subscription
        with (patch.object(web.time, 'time', return_value=10_000),
              patch.object(server.ViewerSocket, 'close_session', observe_revocation)):
            cookie, _ = await self.session()
            ws = await self.open_viewer_socket('/ws/events', cookie)
            self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 1))['type'], 'status')
            await asyncio.wait_for(listening.wait(), 1)
            await ws.close()
            try:
                await asyncio.wait_for(releasing.wait(), 1)
                self.assertTrue(self.sessions._replace({}))
                await asyncio.wait_for(revoked.wait(), 1)
            finally:
                finish_listener.set()
            await asyncio.wait_for(closed.wait(), 1)


class ProxyTests(Harness):
    async def viewer(self):
        cookie, _ = await self.session()
        status, ws = await self.websocket('/ws/vnc', cookie=cookie)
        self.assertEqual(status, 101)
        v = Viewer(ws)
        await v.handshake()
        return v

    async def until(self, client, marker):
        for _ in range(200):
            if client['received'].endswith(marker):
                return
            await asyncio.sleep(0.01)
        self.fail('the marker never reached the server: ' + repr(bytes(client['received'][-40:])))

    async def test_the_handshake_passes_both_ways(self):
        await self.viewer()
        await asyncio.wait_for(self.vnc.clients[0]['ready'].wait(), 10)
        self.assertEqual(self.vnc.clients[0]['handshake'], b'RFB 003.008\n\x01\x01')
        self.assertEqual(self.vnc.clients[0]['negotiation'], rfb.NEGOTIATION)

    async def test_input_is_dropped_without_control_and_forwarded_with_it(self):
        v = await self.viewer()
        c = self.vnc.clients[0]
        marker = fb_request(0)
        await v.ws.send(key_event() + pointer_event() + cut_text() + marker)
        await self.until(c, marker)
        self.assertEqual(bytes(c['received']), marker)
        self.facade.control = True
        await v.ws.send(key_event(1, 0x62) + pointer_event() + fb_request(1))
        await self.until(c, fb_request(1))
        self.assertEqual(bytes(c['received']), marker + key_event(1, 0x62) + pointer_event() + fb_request(1))

    async def test_a_takeover_revokes_input_at_the_next_message(self):
        v = await self.viewer()
        c = self.vnc.clients[0]
        self.facade.control_script = [True, False, False]
        await v.ws.send(key_event(1, 0x41) + key_event(1, 0x42) + pointer_event() + fb_request(0))
        await self.until(c, fb_request(0))
        self.assertEqual(bytes(c['received']), key_event(1, 0x41) + fb_request(0))
        self.assertEqual(self.facade.calls.count('owner_has_control'), 3)

    async def test_after_control_ends_only_releases_of_keys_the_viewer_held_pass(self):
        """DELTAB-7: control can end elsewhere (Resume on another device, the CLI, a controller restart) while this
        viewer holds Ctrl. Its release must still reach the desktop, or the agents' next click is a Ctrl+click; nothing
        else of this viewer passes, and another viewer cannot release what it did not press."""
        v = await self.viewer()
        other = await self.viewer()
        c, oc = self.vnc.clients
        ctrl = 0xffe3
        self.facade.control = True
        held = key_event(1, ctrl) + qemu_key(1, 0x61, 30) + key_event(1, 0x62) + key_event(0, 0x62)
        await v.ws.send(held + fb_request(0))
        await self.until(c, fb_request(0))
        self.facade.control = False
        await other.ws.send(key_event(0, ctrl) + fb_request(0))
        await self.until(oc, fb_request(0))
        await v.ws.send(key_event(0, ctrl) + key_event(0, ctrl) + qemu_key(0, 0x61, 31) + qemu_key(0, 0x61, 30)
                        + key_event(0, 0x62) + key_event(1, ctrl) + key_event(0, 0x63) + pointer_event(0)
                        + qemu_key(0, 0x61, 30) + fb_request(1))
        await self.until(c, fb_request(1))
        self.assertEqual(bytes(c['received']), held + fb_request(0) + key_event(0, ctrl) + qemu_key(0, 0x61, 30)
                         + fb_request(1))
        self.assertEqual(bytes(oc['received']), fb_request(0), 'only the viewer that pressed it releases it')

    async def test_an_unknown_message_closes_that_viewer_only(self):
        v = await self.viewer()
        other = await self.viewer()
        self.facade.control = True
        await v.ws.send(bytes([7]) + b'smuggled-bytes')
        self.assertIsNone(await asyncio.wait_for(v.ws.recv(), 5))
        self.assertEqual(v.ws.close_code, om_ws.POLICY)
        await other.ws.send(key_event() + fb_request(0))
        await self.until(self.vnc.clients[1], fb_request(0))
        self.assertNotIn(b'smuggled', bytes(self.vnc.clients[0]['received']))
        self.assertTrue(any('viewer closed' in line for line in self.log.lines))

    async def test_server_bytes_reach_every_viewer_untouched(self):
        first, second = await self.viewer(), await self.viewer()
        payload = os.urandom(200_000)
        for c, v in zip(self.vnc.clients, (first, second)):
            c['writer'].write(payload)
            await c['writer'].drain()
            self.assertEqual(await v.read(len(payload)), payload)

    async def test_a_text_message_or_an_absent_desktop_ends_the_viewer(self):
        v = await self.viewer()
        await v.ws.send('text')
        self.assertIsNone(await asyncio.wait_for(v.ws.recv(), 5))
        await self.vnc.stop()
        self.vnc.path.unlink(missing_ok=True)
        cookie, _ = await self.session()
        status, ws = await self.websocket('/ws/vnc', cookie=cookie)
        self.assertEqual(status, 101)
        self.assertIsNone(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual(ws.close_code, om_ws.INTERNAL)
        self.vnc.server = await asyncio.start_unix_server(self.vnc.handle, path=str(self.vnc.path))


# ---------- controls and status ----------

class ControlTests(Harness):
    async def test_takeover_accepts_optional_boolean_confirmation_and_rejects_other_fields(self):
        cookie, csrf = await self.session()
        status, _, _ = await self.api('POST', '/api/control/takeover', {'confirm': True}, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertIn(('takeover_confirmed', True), self.facade.calls)
        self.facade.calls.clear()
        for doc in ({}, {'confirm': False}, None):
            self.assertEqual((await self.api('POST', '/api/control/takeover', doc,
                                             cookie=cookie, csrf=csrf))[0], 200)
        self.assertNotIn(('takeover_confirmed', True), self.facade.calls)
        self.facade.calls.clear()
        for doc in ({'confirm': 1}, {'confirm': 'true'}, {'confirm': None},
                    {'extra': True}, {'confirm': True, 'extra': True}, []):
            with self.subTest(doc=doc):
                self.assertEqual((await self.api('POST', '/api/control/takeover', doc,
                                                 cookie=cookie, csrf=csrf))[0], 400)
        self.assertNotIn('takeover', self.facade.calls)

    async def test_control_answers_require_exact_shape_session_csrf_and_origin(self):
        cookie, csrf = await self.session()
        route = '/api/control/request'
        for answer in ('let', 'not_now', 'later'):
            status, _, _ = await self.api('POST', route, {'request_id': 'r1', 'answer': answer}, cookie=cookie, csrf=csrf)
            self.assertEqual(status, 200)
            self.assertIn(('answer_request', 'r1', answer), self.facade.calls)
        self.facade.calls.clear()
        for doc in ({}, {'request_id': 'r1'}, {'request_id': '', 'answer': 'let'},
                    {'request_id': 1, 'answer': 'let'}, {'request_id': 'r1', 'answer': 'approve'},
                    {'request_id': 'r1', 'answer': 'let', 'session': 's1'}):
            with self.subTest(doc=doc):
                self.assertEqual((await self.api('POST', route, doc, cookie=cookie, csrf=csrf))[0], 400)
        valid = {'request_id': 'r1', 'answer': 'let'}
        for auth_cookie, token, origin in ((None, csrf, ORIGIN), (cookie, None, ORIGIN),
                                            (cookie, csrf, 'https://wrong.test')):
            self.assertEqual((await self.api('POST', route, valid, cookie=auth_cookie, csrf=token, origin=origin))[0], 403)
        self.assertFalse(any(isinstance(c, tuple) and c[0] == 'answer_request' for c in self.facade.calls))

    async def test_presence_accepts_input_confirmed_without_new_fields(self):
        cookie, _ = await self.session()
        status, ws = await self.websocket('/ws/presence', cookie=cookie)
        self.assertEqual(status, 101)
        await ws.send(json.dumps({'seq': 1, 'event': 'input_confirmed', 'visible': True, 'focused': True}))
        answer = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual((answer['seq'], answer['ok']), (1, True))

    async def test_the_three_controls_call_the_facade(self):
        cookie, csrf = await self.session()
        for path, call in (('takeover', 'takeover'), ('resume', 'resume'), ('stop', 'stop_agents')):
            with self.subTest(path):
                status, _, doc = await self.api('POST', '/api/control/' + path, {}, cookie=cookie, csrf=csrf)
                self.assertEqual(status, 200)
                self.assertTrue(doc['ok'])
                self.assertIn(call, self.facade.calls)
        self.assertEqual((await self.api('GET', '/api/control/stop', cookie=cookie, csrf=csrf))[0], 405)

    async def test_stop_control_comes_from_the_controller_status(self):
        cookie, csrf = await self.session()
        original_status = self.facade.status

        for mode, resuming, expected in (
                ('agents', False, {'available': True, 'stopped': False}),
                ('owner', True, {'available': True, 'stopped': False}),
                ('stopped', False, {'available': True, 'stopped': True}),
                ('stopped', True, {'available': False, 'stopped': True}),
                ('unknown', False, None)):
            with self.subTest(mode=mode, resuming=resuming):
                async def controller_status():
                    doc = await original_status()
                    doc['control'].update(mode=mode, resuming=resuming)
                    return doc

                self.facade.status = controller_status
                status, _, doc = await self.api('GET', '/api/status', cookie=cookie, csrf=csrf)
                self.assertEqual(status, 200)
                self.assertEqual(doc.get('stop_control'), expected)

    async def test_status_is_scrubbed_of_value_shaped_keys(self):
        cookie, csrf = await self.session()
        status, headers, raw = await self.call('GET', '/api/status', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertNotIn(SENTINEL, shown(raw))
        self.assertNotIn(SENTINEL_CODE.encode(), raw)
        doc = json.loads(raw)
        self.assertEqual(doc['status']['control']['lease']['principal'], 'orca_agent')
        self.assertEqual(doc['status']['control']['lease']['purpose'], 'checkout flow')
        self.assertNotIn('secret', doc['status']['control']['lease'])
        self.assertNotIn('values', doc['status']['key_store'])
        self.assertFalse(doc['owner_has_control'])


class PanelApiTests(Harness):
    """The Browser page's Password Manager panel: its calls take the UI's session, CSRF token and origin like every
    other, carry ids and versions only, and their answers carry no value."""

    async def test_offers_are_listed_saved_and_dismissed_without_a_value(self):
        cookie, csrf = await self.session()
        status, headers, raw = await self.call('GET', '/api/pm/offers', cookie=cookie, csrf=csrf)
        self.assertEqual((status, headers['cache-control']), (200, ['no-store']))
        self.assertNotIn(SENTINEL, json.dumps(json.loads(raw), ensure_ascii=False))
        [offer] = json.loads(raw)['offers']
        self.assertNotIn('password', offer)
        self.assertEqual((offer['username'], offer['action'], offer['update'][0]['password_version']), ('demo', 'update', 3))
        update = {'offer_id': 'O1', 'account': 'A1', 'expected_version': 3}
        status, _, doc = await self.api('POST', '/api/pm/offers/save', update, cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc), (200, {'ok': True, 'result': {'outcome': 'updated', 'account_id': 'A1'}}),
                         'the value-shaped key the facade added is dropped')
        new = {'offer_id': 'O1', 'new': {'path': '/web/example-com/demo/', 'label': 'Example'}}
        self.assertEqual((await self.api('POST', '/api/pm/offers/save', new, cookie=cookie, csrf=csrf))[0], 200)
        self.assertEqual(self.facade.saves, [update, new])
        status, _, doc = await self.api('POST', '/api/pm/offers/save', dict(update, expected_version=99), cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc), (409, {'ok': False, 'code': 'conflict'}))
        for bad in ({'offer_id': 'O1'}, {'offer_id': 'O1', 'account': 'A1'}, dict(update, expected_version='3'),
                    dict(update, new=new['new']), {'offer_id': 'O1', 'new': {'path': '/a/b/c/'}},
                    {'offer_id': 'O1', 'new': {'path': '', 'label': 'x'}}, {'offer_id': '../x', 'new': new['new']},
                    dict(update, password=SENTINEL)):
            with self.subTest(bad=bad):
                self.assertEqual((await self.api('POST', '/api/pm/offers/save', bad, cookie=cookie, csrf=csrf))[0], 400)
        self.assertEqual(len(self.facade.saves), 3, 'nothing malformed reached the facade')
        self.assertEqual((await self.api('POST', '/api/pm/offers/dismiss', {'offer_id': 'O1'}, cookie=cookie, csrf=csrf))[2],
                         {'ok': True})
        self.assertEqual((await self.api('POST', '/api/pm/offers/dismiss', {'offer_id': 'gone'}, cookie=cookie, csrf=csrf))[2],
                         {'ok': False, 'code': 'no_offer'})
        self.assertEqual((await self.api('POST', '/api/pm/offers/dismiss', {'offer_id': 'O1', 'x': 1}, cookie=cookie,
                                         csrf=csrf))[0], 400)
        self.assertEqual((await self.api('GET', '/api/pm/offers/save', cookie=cookie, csrf=csrf))[0], 405)

    async def test_a_fill_is_asked_with_the_look_it_was_made_on_and_answers_no_value(self):
        cookie, csrf = await self.session()
        status, _, raw = await self.call('GET', '/api/fill/tabs', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)['tabs'], [{'tab': 'T1', 'origin': 'https://example.com', 'title': 'Sign in'}])
        status, _, look = await self.api('POST', '/api/fill/accounts', {'tab': 'T1'}, cookie=cookie, csrf=csrf)
        self.assertEqual((status, look['document'], look['epoch']), (200, 'L1', 7))
        self.assertEqual(look['accounts'], [{'account_id': 'A1', 'label': 'Demo', 'username': 'demo'}])
        fill = {'tab': 'T1', 'account_id': 'A1', 'epoch': 7, 'document': 'L1'}
        status, _, raw = await self.call('POST', '/api/fill', cookie=cookie, csrf=csrf, origin=ORIGIN,
                                         body=json.dumps(fill).encode(), content_type='application/json')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)['result'], {'tab': 'T1', 'origin': 'https://example.com',
                                                     'filled': ['username', 'password'], 'submitted': False})
        status, _, doc = await self.api('POST', '/api/fill', dict(fill, epoch=6), cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc), (409, {'ok': False, 'code': 'control_changed'}))
        self.assertEqual(self.facade.fills, [('T1', 'A1', 7, 'L1'), ('T1', 'A1', 6, 'L1')])
        for bad in ({'tab': 'T1', 'account_id': 'A1', 'epoch': 7}, dict(fill, epoch='7'), dict(fill, epoch=-1),
                    dict(fill, document=''), dict(fill, tab='T 1'), dict(fill, value=SENTINEL)):
            with self.subTest(bad=bad):
                self.assertEqual((await self.api('POST', '/api/fill', bad, cookie=cookie, csrf=csrf))[0], 400)
        self.assertEqual((await self.api('POST', '/api/fill/accounts', {'tab': 'T1', 'x': 1}, cookie=cookie, csrf=csrf))[0], 400)
        self.assertEqual(len(self.facade.fills), 2, 'nothing malformed reached the facade')

    async def test_the_panels_calls_need_the_session_the_csrf_token_and_the_origin(self):
        cookie, csrf = await self.session()
        fill = json.dumps({'tab': 'T1', 'account_id': 'A1', 'epoch': 7, 'document': 'L1'}).encode()
        save = json.dumps({'offer_id': 'O1', 'account': 'A1', 'expected_version': 3}).encode()
        for path, body in (('/api/fill', fill), ('/api/pm/offers/save', save), ('/api/fill/accounts', b'{"tab": "T1"}'),
                           ('/api/pm/offers/dismiss', b'{"offer_id": "O1"}')):
            with self.subTest(path=path):
                for kw in ({'csrf': csrf, 'origin': ORIGIN}, {'cookie': cookie, 'origin': ORIGIN},
                           {'cookie': cookie, 'csrf': csrf, 'origin': 'https://evil.example'}, {'cookie': cookie, 'csrf': csrf}):
                    status, _, _ = await self.call('POST', path, body=body, content_type='application/json', **kw)
                    self.assertEqual(status, 403, kw)
        for path in ('/api/fill/tabs', '/api/pm/offers'):
            self.assertEqual((await self.call('GET', path, cookie=cookie))[0], 403, 'no CSRF token')
        self.assertEqual((self.facade.fills, self.facade.saves), ([], []))


class FailureTests(Harness):
    async def test_a_facade_error_is_answered_by_its_code_and_logged_without_its_text(self):
        cookie, csrf = await self.session()

        async def broken():
            raise Coded('unavailable')
        self.facade.status = broken
        status, headers, doc = await self.api('GET', '/api/status', cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc), (502, {'ok': False, 'code': 'unavailable'}))
        self.assertEqual(headers['cache-control'], ['no-store'])
        self.assertTrue(any('status failed (Coded: unavailable)' in line for line in self.log.lines))

    async def test_an_internal_error_is_logged_without_its_text(self):
        async def route(*args):
            raise ValueError('boom ' + SENTINEL)
        with patch.object(server.App, 'route', route):
            reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
            writer.write(request_bytes('GET', '/'))
            await writer.drain()
            self.assertEqual(await asyncio.wait_for(reader.read(), 5), b'')
            writer.close()
        self.assertTrue(any(line.startswith('ui: internal error (ValueError at ') for line in self.log.lines))

    async def test_a_failing_control_check_drops_input_and_keeps_the_viewer(self):
        cookie, _ = await self.session()
        status, ws = await self.websocket('/ws/vnc', cookie=cookie)
        v = Viewer(ws)
        await v.handshake()

        async def broken():
            raise Coded('unavailable')
        self.facade.owner_has_control = broken
        await ws.send(key_event() + fb_request(0))
        c = self.vnc.clients[0]
        for _ in range(200):
            if c['received']:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(bytes(c['received']), fb_request(0))
        self.assertFalse(ws.closed)


class EventsTests(Harness):
    async def test_events_carry_status_and_never_a_value(self):
        cookie, _ = await self.session()
        status, ws = await self.websocket('/ws/events', cookie=cookie)
        self.assertEqual(status, 101)
        first = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual(first['type'], 'status')
        self.facade.control = True
        event_code = 'synthetic-event-code-must-stay-private'
        await self.facade.queue.put({'type': 'auth_delivered', 'value': SENTINEL, 'code': event_code})
        await self.facade.queue.put({'type': 'Not A Word ' + SENTINEL})
        second = await asyncio.wait_for(ws.recv(), 5)
        third = await asyncio.wait_for(ws.recv(), 5)
        for raw in (second, third):
            self.assertNotIn(SENTINEL, shown(raw))
            self.assertNotIn(event_code, raw)
            self.assertNotIn(json.dumps(SENTINEL_CODE), raw)
        self.assertEqual(json.loads(second)['type'], 'auth_delivered')
        self.assertTrue(json.loads(second)['owner_has_control'])
        self.assertEqual(json.loads(third)['type'], 'changed')
        await ws.close()


class ControlEventsTests(Harness):
    instance = instances.MAIN

    def make_facade(self):
        control = Control(self.tmp / 'control.json')
        ctl = SimpleNamespace(config=SimpleNamespace(downloads=self.downloads, instance=self.instance),
                              broker=None, control=control, auth=SimpleNamespace(expire=Mock(), waits={}),
                              status=lambda: {'control': control.state(), 'engine': {'state': 'connected'}})
        return UiFacade(ctl)

    async def check_change_during_first_snapshot(self, change, mode, epoch_change):
        status, headers, _ = await self.call('GET', '/')
        self.assertEqual(status, 200)
        cookie = headers['set-cookie'][0].split(';')[0]

        async def connect():
            status, ws = await self.websocket('/ws/events', cookie=cookie, host=HOST,
                                              origin=self.settings['origin'])
            self.assertEqual(status, 101)
            return ws

        async def receive(ws, kind, expected_mode, epoch, held):
            doc = json.loads(await asyncio.wait_for(ws.recv(), 2))
            self.assertEqual(doc['type'], kind)
            control = doc['status']['control']
            self.assertEqual((control['mode'], control['epoch']), (expected_mode, epoch))
            self.assertEqual(control['lease'] is not None, held)
            self.assertEqual(doc['owner_has_control'], expected_mode == 'stopped')
            return doc['status_sample']

        control = self.facade.ctl.control
        agent = Session('agent', Principal('orca_agent', 'fixture', os.getuid(), os.getpid()))
        control.acquire(agent, 'fixture turn')
        epoch = control.epoch
        snapshot_paused, resume_snapshot = asyncio.Event(), asyncio.Event()
        send = server.ViewerSocket.send

        async def pause_first_snapshot(socket, message):
            if not snapshot_paused.is_set() and json.loads(message)['type'] == 'status':
                snapshot_paused.set()
                await resume_snapshot.wait()
            await send(socket, message)

        with patch.object(server.ViewerSocket, 'send', pause_first_snapshot):
            ws = await connect()
            try:
                await asyncio.wait_for(snapshot_paused.wait(), 2)
                if change == 'release':
                    self.assertTrue(control.release(agent))
                else:
                    control.stop_agents('owner')
            finally:
                resume_snapshot.set()
            initial = await receive(ws, 'status', 'agents', epoch, True)
            changed = await receive(ws, 'control', mode, epoch + epoch_change, False)
            self.assertLess(initial, changed)
            await ws.close()

        refreshed = await connect()
        self.assertLess(changed, await receive(refreshed, 'status', mode, epoch + epoch_change, False))
        await refreshed.close()

    async def test_release_during_initial_status_send_is_delivered_and_refreshed(self):
        await self.check_change_during_first_snapshot('release', 'agents', 0)

    async def test_stop_during_initial_status_send_is_delivered_and_refreshed(self):
        await self.check_change_during_first_snapshot('stop', 'stopped', 1)


# ---------- files ----------

class UploadTests(Harness):
    async def upload_raw(self, cookie, csrf, name, body, *, close_after=None, headers=()):
        reader, writer = await asyncio.open_unix_connection(str(self.sock_path))
        head = request_bytes('POST', '/api/files/upload', cookie=cookie, csrf=csrf, origin=ORIGIN, length=False,
                             headers=[('Content-Length', str(len(body))), ('X-OM-Filename', name),
                                      ('Content-Type', 'application/octet-stream'), *headers])
        writer.write(head)
        return reader, writer

    async def test_an_upload_streams_into_the_facade(self):
        cookie, csrf = await self.session()
        body = os.urandom(3 * web.CHUNK + 17)
        reader, writer = await self.upload_raw(cookie, csrf, 'big.bin', body)
        writer.write(body[:web.CHUNK])
        await writer.drain()
        await asyncio.wait_for(self.facade.first_chunk.wait(), 5)     # the facade has bytes before the rest is sent
        self.assertEqual(self.facade.uploads, [])
        writer.write(body[web.CHUNK:])
        await writer.drain()
        status, headers, raw = await asyncio.wait_for(read_response(reader), 5)
        writer.close()
        doc = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertEqual((doc['complete'], doc['name'], doc['size']), (True, 'big.bin', len(body)))
        self.assertEqual((self.downloads / 'big.bin').read_bytes(), body)
        kind, name, size, chunks = self.facade.uploads[0]
        self.assertGreater(chunks, 1)
        self.assertIn(('accept_upload', 'big.bin', len(body), 'async_generator'), self.facade.calls)
        self.assertEqual(headers['cache-control'], ['no-store'])

    async def test_names_are_sanitized(self):
        cookie, csrf = await self.session()
        cases = {'..%2F..%2Fetc%2Fpasswd': 'passwd', '.bashrc': 'bashrc', 'a%5Cb%5Cc.txt': 'c.txt',
                 'evil%E2%80%AEfdp.exe': 'evil_fdp.exe', '%2E%2E': 'upload', 'line%0Abreak.txt': 'line_break.txt',
                 'caf%C3%A9.txt': 'café.txt', 'x' * 300 + '.pdf': 'x' * 196 + '.pdf'}
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                reader, writer = await self.upload_raw(cookie, csrf, raw, b'data')
                writer.write(b'data')
                status, _, body = await asyncio.wait_for(read_response(reader), 5)
                writer.close()
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)['name'], expected)
        self.assertEqual(sorted(p.name for p in self.downloads.iterdir()), sorted(set(cases.values())))

    async def test_an_interrupted_upload_is_partial_and_not_kept(self):
        cookie, csrf = await self.session()
        reader, writer = await self.upload_raw(cookie, csrf, 'cut.bin', b'x' * 1000)
        writer.write(b'x' * 10)
        await writer.drain()
        await asyncio.wait_for(self.facade.first_chunk.wait(), 5)
        writer.close()
        for _ in range(200):
            if self.facade.uploads:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(self.facade.uploads, [('interrupted', 'cut.bin', 10)])
        self.assertFalse((self.downloads / 'cut.bin').exists())
        self.assertTrue(any('interrupted after 10 of 1000 bytes (partial)' in line for line in self.log.lines))

    async def test_a_facade_that_lets_the_interruption_through_is_interrupted_too(self):
        cookie, csrf = await self.session()

        async def passing(name, chunks, size):
            async for _ in chunks:
                pass
        self.facade.accept_upload = passing
        reader, writer = await self.upload_raw(cookie, csrf, 'cut.bin', b'x' * 1000)
        writer.write(b'x' * 10)
        await writer.drain()
        writer.close()
        for _ in range(200):
            if any('interrupted after 10 of 1000 bytes (failed)' in line for line in self.log.lines):
                break
            await asyncio.sleep(0.01)
        self.assertTrue(any('interrupted after 10 of 1000 bytes (failed)' in line for line in self.log.lines))

    async def test_an_upload_larger_than_the_free_space_is_refused_before_reading(self):
        cookie, csrf = await self.session()
        with patch.object(server.App, 'free_bytes', lambda self: 100):
            reader, writer = await self.upload_raw(cookie, csrf, 'big.bin', b'x' * 1000)
            status, _, body = await asyncio.wait_for(read_response(reader), 5)
            writer.close()
        self.assertEqual(status, 507)
        self.assertEqual(json.loads(body)['code'], 'no_space')
        self.assertEqual(self.facade.uploads, [])

    async def test_a_facade_failure_answers_partial(self):
        cookie, csrf = await self.session()

        async def failing(name, chunks, size):
            async for _ in chunks:
                raise Coded('disk_full')
        self.facade.accept_upload = failing
        reader, writer = await self.upload_raw(cookie, csrf, 'f.bin', b'x' * 10)
        writer.write(b'x' * 10)
        status, _, body = await asyncio.wait_for(read_response(reader), 5)
        writer.close()
        doc = json.loads(body)
        self.assertEqual((status, doc['complete'], doc['code']), (409, False, 'disk_full'))
        self.assertNotIn(SENTINEL, shown(body))

    async def test_expect_continue_is_answered_before_the_body(self):
        cookie, csrf = await self.session()
        reader, writer = await self.upload_raw(cookie, csrf, 'e.txt', b'abc', headers=[('Expect', '100-continue')])
        self.assertEqual(await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 5), b'HTTP/1.1 100 Continue\r\n\r\n')
        writer.write(b'abc')
        status, _, body = await asyncio.wait_for(read_response(reader), 5)
        writer.close()
        self.assertEqual((status, json.loads(body)['size']), (200, 3))

    async def test_a_chunked_upload_works_and_needs_csrf_and_origin(self):
        cookie, csrf = await self.session()
        body = b'5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n'
        data = request_bytes('POST', '/api/files/upload', cookie=cookie, csrf=csrf, origin=ORIGIN, length=False,
                             headers=[('Transfer-Encoding', 'chunked'), ('X-OM-Filename', 'c.txt')]) + body
        status, _, raw = await self.raw(data)
        self.assertEqual((status, json.loads(raw)['size']), (200, 11))
        self.assertEqual((self.downloads / 'c.txt').read_bytes(), b'hello world')
        refused = request_bytes('POST', '/api/files/upload', cookie=cookie, origin=ORIGIN, body=b'x',
                                headers=[('X-OM-Filename', 'n.txt')])
        self.assertEqual((await self.raw(refused))[0], 403)
        self.assertFalse((self.downloads / 'n.txt').exists())


class DownloadTests(Harness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        (self.downloads / 'report.pdf').write_bytes(b'%PDF-')
        (self.tmp / 'secret.txt').write_text('outside')

    async def test_files_are_listed_with_free_space(self):
        cookie, csrf = await self.session()
        status, _, doc = await self.api('GET', '/api/files', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(doc['downloads'][0]['name'], 'report.pdf')
        self.assertIsInstance(doc['free_bytes'], int)

    async def test_an_apostrophe_in_a_download_name_reaches_the_file(self):
        name = "owner's notes.txt"
        (self.downloads / name).write_bytes(b'fixture file')
        cookie, _ = await self.session()
        status, headers, body = await self.call('GET', "/files/download/owner's%20notes.txt", cookie=cookie,
                                                headers=[('Sec-Fetch-Site', 'same-origin')])
        self.assertEqual((status, body), (200, b'fixture file'))
        self.assertTrue(headers['content-disposition'][0].startswith('attachment;'))
        self.assertIn(('download_path', name), self.facade.calls)

    async def test_a_download_is_an_attachment_and_a_range_is_honoured(self):
        cookie, _ = await self.session()
        status, headers, body = await self.call('GET', '/files/download/report.pdf', cookie=cookie,
                                                headers=[('Sec-Fetch-Site', 'same-origin')])
        self.assertEqual((status, body), (200, b'%PDF-'))
        self.assertEqual(headers['content-type'], ['application/octet-stream'])
        self.assertTrue(headers['content-disposition'][0].startswith('attachment; filename="report.pdf"'))
        self.assertIn('sandbox', headers['content-security-policy'][0])
        status, headers, body = await self.call('GET', '/files/download/report.pdf', cookie=cookie,
                                                headers=[('Range', 'bytes=1-2')])
        self.assertEqual((status, body, headers['content-range']), (206, b'PD', ['bytes 1-2/5']))
        self.assertEqual((await self.call('GET', '/files/download/report.pdf', cookie=cookie,
                                          headers=[('Range', 'bytes=9-')]))[0], 416)

    async def test_traversal_and_escapes_are_refused(self):
        cookie, _ = await self.session()
        for path in ('..%2Fsecret.txt', '%2E%2E', 'a%2Fb', '..%5Csecret.txt', '%00', '%FF'):
            with self.subTest(path=path):
                self.assertEqual((await self.call('GET', '/files/download/' + path, cookie=cookie))[0], 404)
        self.assertFalse([c for c in self.facade.calls if isinstance(c, tuple) and c[0] == 'download_path'])
        self.facade.download_override = str(self.tmp / 'secret.txt')
        self.assertEqual((await self.call('GET', '/files/download/secret.txt', cookie=cookie))[0], 404)
        (self.downloads / 'sub').mkdir()
        (self.downloads / 'sub' / 'report.pdf').write_bytes(b'nested')
        self.facade.download_override = str(self.downloads / 'sub' / 'report.pdf')
        self.assertEqual((await self.call('GET', '/files/download/report.pdf', cookie=cookie))[0], 404)
        (self.downloads / 'link.txt').symlink_to(self.tmp / 'secret.txt')
        self.facade.download_override = None
        self.assertEqual((await self.call('GET', '/files/download/link.txt', cookie=cookie))[0], 404)

    async def test_a_download_needs_a_same_origin_session(self):
        cookie, _ = await self.session()
        self.assertEqual((await self.call('GET', '/files/download/report.pdf'))[0], 403)
        self.assertEqual((await self.call('GET', '/files/download/report.pdf', cookie=cookie,
                                          headers=[('Sec-Fetch-Site', 'cross-site')]))[0], 403)


class EvidenceApiTests(Harness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        import om_evidence
        self.evidence = om_evidence
        self.ev_home = self.tmp / 'ev-home'
        self.ev_root = self.ev_home / 'evidence'
        self.ev_reports = self.ev_home / '.local/state/om/reports'
        self.ev_root.mkdir(parents=True)
        self.ev_reports.mkdir(parents=True)
        stub = patch.object(om_evidence, 'HOME', self.ev_home)
        stub.start()
        self.addCleanup(stub.stop)

    def write_ev(self, rel, content, mtime=1000):
        path = self.ev_home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding='utf-8')
        os.utime(path, ns=(mtime * 10**9, mtime * 10**9))
        return path

    async def test_evidence_bookmark_uses_the_page_and_listing_supplies_dates(self):
        self.write_ev('evidence/fixture-project/fixture-task/report.md', '# Report', mtime=5000)
        status, _, body = await self.call('GET', '/files/evidence/fixture-project/fixture-task/report.md')
        self.assertEqual(status, 200)
        self.assertIn(b'data-om-mount="files"', body)
        cookie, csrf = await self.session()
        status, _, raw = await self.call('GET', '/api/evidence', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        doc = json.loads(raw)
        [file] = doc['files']
        self.assertEqual(file['modified_ms'], 5000000)
        self.assertEqual(doc['folders'][file['folder_ids'][-1]]['modified_ms'], 5000000)
        self.assertEqual(doc['folders'][file['folder_ids'][1]]['folders'], 1)

    async def test_listing_orders_reports_then_newest_first_with_counts_redacted_labels_and_opaque_handles(self):
        token = 'ghp_' + 'b' * 36
        self.write_ev('.local/state/om/reports/older.md', 'old report', mtime=2000)
        self.write_ev('.local/state/om/reports/newer.md', 'new report', mtime=3000)
        self.write_ev('evidence/repo-a/task-1/older.md', 'older ev', mtime=4000)
        self.write_ev('evidence/repo-a/task-1/literal-<tag>&"quote".md', 'markup name', mtime=4500)
        self.write_ev('evidence/repo-a/task-1/newest.md', 'newest ev', mtime=5000)
        self.write_ev(f'evidence/repo-b/password=dir-secret-999/token={token}.txt', 'secret name', mtime=1500)
        outside = self.ev_home / 'private/secret.txt'
        outside.parent.mkdir()
        outside.write_text('outside-secret')
        (self.ev_root / 'link.txt').symlink_to(outside)
        (self.ev_root / 'link-dir').symlink_to(outside.parent, target_is_directory=True)

        cookie, csrf = await self.session()
        status, headers, raw = await self.call('GET', '/api/evidence', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(headers['cache-control'], ['no-store'])
        body_text = raw.decode('utf-8')
        for forbidden in (str(self.ev_home), '/home/', 'dir-secret-999', token, 'outside-secret', 'link.txt', 'link-dir'):
            self.assertNotIn(forbidden, body_text)
        doc = json.loads(body_text)
        self.assertTrue(doc['ok'])
        self.assertEqual((doc['total'], doc['shown'], doc['truncated'], doc['unreadable']), (6, 6, False, 0))
        self.assertEqual([g['name'] for g in doc['groups']], ['reports', 'evidence/repo-a', 'evidence/repo-b'])
        self.assertEqual([g['total'] for g in doc['groups']], [2, 3, 1])
        self.assertEqual([f['name'] for f in doc['files'][:5]], [
            'newer.md', 'older.md', 'newest.md', 'literal-<tag>&"quote".md', 'older.md',
        ])
        self.assertIn('[REDACTED', doc['files'][5]['label'])
        self.assertIn('[REDACTED', doc['files'][5]['name'])
        for item in doc['files']:
            self.assertRegex(item['id'], r'^[0-9a-f]{32}$')
            self.assertIsInstance(item['recency'], int)
            self.assertEqual(len(item['folder_ids']), len(item['parts']) - 1)
            for fid in item['folder_ids']:
                self.assertRegex(fid, r'^[0-9a-f]{32}$')
                self.assertIn(fid, doc['folders'])
        for group in doc['groups']:
            self.assertRegex(group['id'], r'^[0-9a-f]{32}$')

        status, _, limited = await self.api('GET', '/api/evidence?limit=2', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual((limited['total'], limited['shown'], limited['truncated']), (6, 2, True))
        for bad in ('/api/evidence?limit=0', '/api/evidence?limit=-1', '/api/evidence?limit=2001',
                    '/api/evidence?limit=abc', '/api/evidence?limit=', '/api/evidence?limit=1&limit=2',
                    '/api/evidence?limit=%C2%B2', '/api/evidence?limit=%D9%A2',
                    '/api/evidence?limit=' + '9' * 5000, '/api/evidence?extra=1'):
            with self.subTest(bad=bad[:48]):
                self.assertEqual((await self.call('GET', bad, cookie=cookie, csrf=csrf))[0], 400)

    async def test_redaction_collisions_and_partial_nested_folder_totals_stay_distinct(self):
        self.write_ev('.local/state/om/reports/r1.md', 'rep', mtime=1000)
        self.write_ev('evidence/repo-a/task-1/t1.md', 't1', mtime=5000)
        self.write_ev('evidence/repo-a/task-1/t2.md', 't2', mtime=4800)
        self.write_ev('evidence/repo-a/task-1/t3.md', 't3', mtime=4200)
        self.write_ev('evidence/repo-a/direct-mid.md', 'mid', mtime=4700)
        self.write_ev('evidence/repo-a/password=secret-one/a.md', 'a', mtime=4600)
        self.write_ev('evidence/repo-a/password=secret-two/b1.md', 'b1', mtime=4500)
        self.write_ev('evidence/repo-a/password=secret-two/b2.md', 'b2', mtime=4400)
        self.write_ev('evidence/repo-a/password=secret-two/b3.md', 'b3', mtime=4300)
        self.write_ev('evidence/password=proj-one/p1.md', 'p1', mtime=3000)
        self.write_ev('evidence/password=proj-two/p2.md', 'p2', mtime=2000)

        cookie, csrf = await self.session()
        status, _, raw = await self.call('GET', '/api/evidence', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        text = raw.decode('utf-8')
        for secret in ('secret-one', 'secret-two', 'proj-one', 'proj-two'):
            self.assertNotIn(secret, text)
        doc = json.loads(text)
        by_name = {f['name']: f for f in doc['files']}
        # Colliding nested folders retain identical redacted labels but separate opaque IDs and totals.
        self.assertEqual(by_name['a.md']['parts'][2], 'password= [REDACTED ASSIGNMENT]')
        self.assertEqual(by_name['b1.md']['parts'][2], 'password= [REDACTED ASSIGNMENT]')
        fid_one = by_name['a.md']['folder_ids'][2]
        fid_two = by_name['b1.md']['folder_ids'][2]
        self.assertNotEqual(fid_one, fid_two)
        self.assertEqual(doc['folders'][fid_one]['total'], 1)
        self.assertEqual(doc['folders'][fid_two]['total'], 3)
        # Colliding top-level project folders also retain separate opaque IDs.
        self.assertNotEqual(by_name['p1.md']['folder_ids'][1], by_name['p2.md']['folder_ids'][1])
        # Recency ranks interleave direct-mid.md between task-1 and password=secret-one.
        self.assertLess(by_name['t1.md']['recency'], by_name['direct-mid.md']['recency'])
        self.assertLess(by_name['direct-mid.md']['recency'], by_name['a.md']['recency'])

        # Under a partial listing, nested folders still report their full total alongside visible count.
        status, _, partial = await self.api('GET', '/api/evidence?limit=6', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertTrue(partial['truncated'])
        p_by_name = {f['name']: f for f in partial['files']}
        t1_fid = p_by_name['t1.md']['folder_ids'][2]
        self.assertEqual(partial['folders'][t1_fid]['total'], 3)
        repo_a_fid = p_by_name['t1.md']['folder_ids'][1]
        self.assertEqual(partial['folders'][repo_a_fid]['total'], 8)

    async def test_planted_secret_is_redacted_and_literal_markup_chars_stay_text(self):
        token = 'ghp_' + 'a' * 36
        self.write_ev(
            'evidence/repo-a/task-1/notes.md',
            f'password=planted-secret-value-787\n{token}\n<script>alert(1)</script> & "quoted"\n',
            mtime=3000,
        )
        self.write_ev(
            'evidence/repo-a/task-1/long.md',
            'x' * (self.evidence.MAX_DISPLAY - 10) + '\npassword=past-cutoff-secret-999\n',
            mtime=2000,
        )
        cookie, csrf = await self.session()
        _, _, listed = await self.api('GET', '/api/evidence', cookie=cookie, csrf=csrf)
        by_name = {f['name']: f['id'] for f in listed['files']}

        status, headers, raw = await self.call('GET', '/api/evidence/file?id=' + by_name['notes.md'],
                                               cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(headers['cache-control'], ['no-store'])
        text_raw = raw.decode('utf-8')
        for secret in ('planted-secret-value-787', token, str(self.ev_home)):
            self.assertNotIn(secret, text_raw)
        doc = json.loads(text_raw)
        self.assertIn('[REDACTED ASSIGNMENT]', doc['text'])
        self.assertIn('[REDACTED TOKEN]', doc['text'])
        self.assertIn('<script>alert(1)</script> & "quoted"', doc['text'])
        self.assertFalse(doc['truncated'])

        status, _, long_raw = await self.call('GET', '/api/evidence/file?id=' + by_name['long.md'],
                                              cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertNotIn(b'past-cutoff-secret-999', long_raw)
        long_doc = json.loads(long_raw)
        self.assertTrue(long_doc['truncated'])
        self.assertIn('[Display truncated]', long_doc['text'])
        logs = '\n'.join(self.log.lines)
        for hidden in ('planted-secret-value-787', token, str(self.ev_home), by_name['notes.md']):
            self.assertNotIn(hidden, logs)

    async def test_outside_root_traversal_and_symlink_swap_are_refused(self):
        outside = self.ev_home / 'private/outside.txt'
        outside.parent.mkdir()
        outside.write_text('do-not-leak-outside')
        target = self.write_ev('evidence/repo-a/task-1/swap.md', 'safe-initial', mtime=2000)

        cookie, csrf = await self.session()
        _, _, listed = await self.api('GET', '/api/evidence', cookie=cookie, csrf=csrf)
        handle = listed['files'][0]['id']

        for bad in ('/api/evidence/file', '/api/evidence/file?path=/etc/passwd',
                    '/api/evidence/file?id=../../etc/passwd', '/api/evidence/file?id=/etc/passwd',
                    '/api/evidence/file?id=not-hex', '/api/evidence/file?id=' + handle + '&extra=1'):
            with self.subTest(bad=bad):
                self.assertEqual((await self.call('GET', bad, cookie=cookie, csrf=csrf))[0], 400)

        status, _, unknown = await self.api('GET', '/api/evidence/file?id=' + '0' * 32, cookie=cookie, csrf=csrf)
        self.assertEqual((status, unknown), (404, {'ok': False, 'code': 'not_found'}))

        # TOCTOU swap: listed regular file is replaced with a symlink to an outside secret before read.
        target.unlink()
        target.symlink_to(outside)
        status, _, raw = await self.call('GET', '/api/evidence/file?id=' + handle, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(raw), {'ok': False, 'code': 'not_allowed'})
        self.assertNotIn(b'do-not-leak-outside', raw)
        self.assertNotIn(str(self.ev_home).encode(), raw)

        # Even if an outside path somehow existed in the handle map, om_evidence.read_file refuses it.
        direct_app = server.App(self.facade, self.settings, downloads=self.downloads,
                                local_addresses=lambda: [], whois=lambda client: self.fake_whois(client))
        injected = 'f' * 32
        direct_app._evidence_handles[injected] = str(outside)
        sent = bytearray()
        writer = SimpleNamespace(write=sent.extend, drain=AsyncMock())
        req = web.Request('GET', '/api/evidence/file?id=' + injected, {}, b'')
        status = await direct_app.api_evidence_file(req, writer, self.settings)
        raw = bytes(sent).split(b'\r\n\r\n', 1)[1]
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(raw), {'ok': False, 'code': 'not_allowed'})
        self.assertNotIn(b'do-not-leak-outside', raw)
        self.assertNotIn(str(self.ev_home).encode(), raw)
        self.assertNotIn(str(self.ev_home), '\n'.join(self.log.lines))

    async def test_oversize_binary_and_non_regular_files_are_refused(self):
        self.write_ev('evidence/repo-a/task-1/big.txt', b'a' * (self.evidence.MAX_FILE + 1), mtime=3000)
        self.write_ev('evidence/repo-a/task-1/bin.dat', b'abc\x00def', mtime=2000)
        self.write_ev('evidence/repo-a/task-1/nonutf8.dat', b'\xff\xfe\x80\x81\x90', mtime=1800)
        self.write_ev('evidence/repo-a/task-1/utf8.txt', 'valid UTF-8 中文\n'.encode('utf-8'), mtime=1500)
        swapped = self.write_ev('evidence/repo-a/task-1/fifo.txt', 'ok', mtime=1000)

        cookie, csrf = await self.session()
        _, _, listed = await self.api('GET', '/api/evidence', cookie=cookie, csrf=csrf)
        by_name = {f['name']: f['id'] for f in listed['files']}

        status, _, raw = await self.call('GET', '/api/evidence/file?id=' + by_name['big.txt'], cookie=cookie, csrf=csrf)
        self.assertEqual((status, json.loads(raw)), (413, {'ok': False, 'code': 'too_large'}))
        self.assertNotIn(str(self.ev_home).encode(), raw)

        status, _, raw = await self.call('GET', '/api/evidence/file?id=' + by_name['bin.dat'], cookie=cookie, csrf=csrf)
        self.assertEqual((status, json.loads(raw)), (409, {'ok': False, 'code': 'binary'}))
        self.assertNotIn(str(self.ev_home).encode(), raw)

        status, _, raw = await self.call('GET', '/api/evidence/file?id=' + by_name['nonutf8.dat'], cookie=cookie, csrf=csrf)
        self.assertEqual((status, json.loads(raw)), (409, {'ok': False, 'code': 'binary'}))
        self.assertNotIn(str(self.ev_home).encode(), raw)

        status, _, utf8_doc = await self.api('GET', '/api/evidence/file?id=' + by_name['utf8.txt'], cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(utf8_doc['text'], 'valid UTF-8 中文\n')

        swapped.unlink()
        os.mkfifo(swapped)
        status, _, raw = await self.call('GET', '/api/evidence/file?id=' + by_name['fifo.txt'], cookie=cookie, csrf=csrf)
        self.assertEqual((status, json.loads(raw)), (409, {'ok': False, 'code': 'not_regular'}))
        self.assertNotIn(str(self.ev_home).encode(), raw)

    async def test_owner_auth_dev_403_and_read_only_methods_are_enforced_before_reading(self):
        self.write_ev('evidence/repo-a/task-1/ok.md', 'hello', mtime=2000)
        cookie, csrf = await self.session()
        _, _, listed = await self.api('GET', '/api/evidence', cookie=cookie, csrf=csrf)
        handle = listed['files'][0]['id']
        paths = ('/api/evidence', '/api/evidence/file?id=' + handle)

        with patch.object(self.evidence, 'list_files', wraps=self.evidence.list_files) as spy_list, \
                patch.object(self.evidence, 'read_file', wraps=self.evidence.read_file) as spy_read:
            for path in paths:
                for label, kw in (
                    ('dev-tailnet', {'forwarded_for': '100.64.0.10', 'cookie': cookie, 'csrf': csrf}),
                    ('dev-loopback', {'forwarded_for': '127.0.0.1', 'cookie': cookie, 'csrf': csrf}),
                    ('edge', {'forwarded_for': '100.64.0.16', 'cookie': cookie, 'csrf': csrf}),
                    ('wrong-login', {'login': 'other@example.com', 'cookie': cookie, 'csrf': csrf}),
                    ('no-login', {'login': None, 'cookie': cookie, 'csrf': csrf}),
                    ('no-session', {'csrf': csrf}),
                    ('no-csrf', {'cookie': cookie}),
                    ('wrong-host', {'host': 'evil.example.com', 'cookie': cookie, 'csrf': csrf}),
                    ('cross-site', {'cookie': cookie, 'csrf': csrf, 'headers': [('Sec-Fetch-Site', 'cross-site')]}),
                ):
                    with self.subTest(path=path, case=label):
                        status, _, body = await self.call('GET', path, **kw)
                        self.assertEqual((status, body), (403, b'Forbidden\n'))
            spy_list.assert_not_called()
            spy_read.assert_not_called()

        self.assertIn('ui: GET /api/evidence 403 client=dev reason=identity', self.log.lines)
        self.assertIn('ui: GET /api/evidence/file 403 client=dev reason=identity', self.log.lines)

        for path in paths:
            for method in ('POST', 'PUT', 'DELETE'):
                with self.subTest(method=method, path=path):
                    status, _, _ = await self.call(method, path, cookie=cookie, csrf=csrf, origin=ORIGIN)
                    self.assertEqual(status, 405)

    @unittest.skipIf(os.geteuid() == 0, 'root reads every folder')
    async def test_unreadable_secret_folder_does_not_leak_path_or_secret(self):
        locked = self.ev_root / 'password=locked-secret-888'
        locked.mkdir()
        (locked / 'x.md').write_text('x')
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        cookie, csrf = await self.session()
        status, _, raw = await self.call('GET', '/api/evidence', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        text = raw.decode('utf-8')
        self.assertNotIn('locked-secret-888', text)
        self.assertNotIn(str(self.ev_home), text)
        doc = json.loads(text)
        self.assertEqual(doc['unreadable'], 1)
        self.assertIn('1 folder(s) not readable', doc['summary'])


# ---------- Password Manager ----------

class PasswordTests(Harness):
    def test_password_page_keeps_the_restore_warning_with_the_count(self):
        warning = 'Changes counted from restore. No verified backup at this destination.'
        tree = server.pm_tree_view({'backup': {'backed_up_generation': None, 'pending_changes': 2,
                                               'backup_warning': warning}})
        self.assertEqual(tree['backup'], {'pending_changes': 2, 'backup_warning': warning})

    async def test_the_tree_is_metadata_only(self):
        cookie, csrf = await self.session()
        status, headers, raw = await self.call('GET', '/api/pm/tree', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertNotIn(SENTINEL, shown(raw))
        tree = json.loads(raw)['tree']
        self.assertEqual(tree['accounts'][0]['label'], 'Demo')
        self.assertEqual(tree['accounts'][0]['versions'], {'TOTP_SEED': 2})
        self.assertEqual(tree['unresolved_writes'][0]['status'], 'unknown')
        self.assertEqual(headers['cache-control'], ['no-store'])

    async def test_tree_keeps_exactly_the_fields_the_passwords_page_uses(self):
        cookie, csrf = await self.session()
        status, _, doc = await self.api('GET', '/api/pm/tree', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(doc, {'ok': True, 'tree': {
            'source': {'generation': 9}, 'fetched_at': '2026-10-14T10:00:00Z', 'backup': {'pending_changes': 2},
            'partial_reasons': [{'reason': 'adoption_partial'}],
            'proposals': [{'id': 'p000000000000000a', 'state': 'pending', 'account': {'label': 'Demo'}}],
            'unresolved_writes': [{'status': 'unknown', 'action': 'set', 'field': 'PASSWORD', 'accounts': [ACCOUNT],
                                   'step': 'set', 'time': '2026-10-14T09:00:00Z'}],
            'accounts': [{'id': '6c1e1c1e-0000-4000-8000-000000000001', 'path': ACCOUNT, 'label': 'Demo',
                          'service': 'Example', 'username': 'demo', 'site': 'example.com',
                          'origins': ['https://example.com'], 'login_url': None, 'auth': 'password',
                          'idp_account': None, 'has_note': True, 'default': 'e000000000000000a',
                          'default_confirmed': True, 'revision': 3, 'versions': {'TOTP_SEED': 2},
                          'totp': {'has_seed': True, 'auto': False},
                          'sync': {'marked': True, 'state': 'synced', 'last': {'outcome': 'updated', 'at': None,
                                                                           'pending': False}},
                          'last_use': {'at': '2026-10-14T09:00:00Z', 'principal': 'owner_ui'},
                          'history': [{'id': 'e000000000000000a', 'source': 'import', 'added_at': '2026-10-14T08:00:00Z',
                                       'last_login': {'at': '2026-10-14T09:00:00Z', 'outcome': 'success'}}],
                          'cert_exceptions': [{'host': 'nas.lan', 'sha256': 'a' * 64, 'error': None, 'accepted_at': None,
                                               'accepted_by': {'principal': 'controller', 'on_behalf': 'owner_ui',
                                                               'label': 'LAN'}}]}]}})

    async def test_only_the_projected_tree_can_be_gzipped(self):
        cookie, csrf = await self.session()
        path = '/api/pm/tree'
        _, _, plain = await self.call('GET', path, cookie=cookie, csrf=csrf)
        accept = [('Accept-Encoding', 'br, GZIP; q=0.5')]
        status, headers, zipped = await self.call('GET', path, cookie=cookie, csrf=csrf,
                                                 headers=[*accept, ('X-Test-Input', 'REFLECT-ME')])
        self.assertEqual(status, 200)
        self.assertEqual(headers['content-encoding'], ['gzip'])
        self.assertEqual(headers['vary'], ['Accept-Encoding'])
        self.assertEqual(headers['cache-control'], ['no-store'])
        self.assertLess(len(zipped), len(plain))
        self.assertEqual(gzip.decompress(zipped), plain)
        self.assertNotIn(SENTINEL, shown(plain))
        self.assertNotIn(b'REFLECT-ME', plain)

        for target, body, enc in ((path, b'', 'br'), (path, b'', 'gzip;q=0'),
                                  (path, b'', 'gzip;q=0, gzip'), (path, b'', 'gzip;q=oops'),
                                  (path + '?', b'', 'gzip'), (path + '?q=REFLECT-ME', b'', 'gzip'),
                                  (path, b'REFLECT-ME', 'gzip')):
            with self.subTest(target=target, body=body, enc=enc):
                status, headers, raw = await self.call('GET', target, cookie=cookie, csrf=csrf, body=body,
                                                       headers=[('Accept-Encoding', enc)])
                self.assertEqual((status, raw), (200, plain))
                self.assertEqual(headers['vary'], ['Accept-Encoding'])
                self.assertNotIn('content-encoding', headers)

        status, headers, raw = await self.call('GET', path, cookie=cookie, csrf=csrf, body=b'0\r\n\r\n',
                                               length=False, headers=[*accept, ('Transfer-Encoding', 'chunked')])
        self.assertEqual((status, raw), (200, plain))
        self.assertNotIn('content-encoding', headers)

        status, headers, _ = await self.call('GET', path, cookie=cookie, headers=accept)
        self.assertEqual(status, 403)
        self.assertNotIn('content-encoding', headers)
        with patch.object(self.facade, 'pm_tree', side_effect=Coded('unavailable')):
            status, headers, _ = await self.call('GET', path, cookie=cookie, csrf=csrf, headers=accept)
        self.assertEqual(status, 502)
        self.assertNotIn('content-encoding', headers)
        for endpoint, args in (('value', {'account': ACCOUNT, 'field': 'PASSWORD'}),
                               ('proposal', {'proposal': PROPOSAL_ID})):
            status, headers, doc = await self.api('POST', '/api/pm/' + endpoint, args, cookie=cookie, csrf=csrf,
                                                  headers=accept)
            self.assertEqual(status, 200)
            self.assertIn(SENTINEL, json.dumps(doc, ensure_ascii=False))
            self.assertNotIn('content-encoding', headers)

    async def test_same_session_can_read_the_tree_again_after_163_seconds(self):
        clock = SimpleNamespace(time=lambda: 0)
        with patch.object(web, 'time', clock):
            cookie, csrf = await self.session()
            status, _, _ = await self.call('GET', '/api/pm/tree', cookie=cookie, csrf=csrf)
            self.assertEqual(status, 200)
            clock.time = lambda: 163
            status, _, _ = await self.call('GET', '/api/pm/tree', cookie=cookie, csrf=csrf)
            self.assertEqual(status, 200)

    async def test_search_and_tree_return_the_same_account_snapshot(self):
        cookie, csrf = await self.session()
        source = await self.facade.pm_tree()
        account = source['accounts'][0]
        matched = {account['id']: ['note']}
        found = {'accounts': [account], 'matched': matched, 'notes': {account['id']: SENTINEL}}
        _, _, listing = await self.api('GET', '/api/pm/tree', cookie=cookie, csrf=csrf)
        with patch.object(self.facade, 'pm_search', return_value=found) as search:
            status, headers, result = await self.api('POST', '/api/pm/search', {'query': 'note text'},
                                                     cookie=cookie, csrf=csrf, headers=[('Accept-Encoding', 'gzip')])
        search.assert_awaited_once_with('note text')
        self.assertEqual(status, 200)
        self.assertNotIn('content-encoding', headers)
        self.assertEqual(result, {'ok': True, 'accounts': listing['tree']['accounts'], 'matched': matched})

    async def test_a_value_is_revealed_only_by_an_explicit_post(self):
        cookie, csrf = await self.session()
        status, _, _ = await self.call('GET', '/api/pm/reveal', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 405)
        self.assertFalse([c for c in self.facade.calls if isinstance(c, tuple) and c[0] == 'pm_get'])
        status, _, _ = await self.api('POST', '/api/pm/reveal', {'account': ACCOUNT, 'field': 'PASSWORD'},
                                      cookie=cookie, csrf=None)
        self.assertEqual(status, 403)
        status, headers, doc = await self.api('POST', '/api/pm/reveal', {'account': ACCOUNT, 'field': 'PASSWORD'},
                                              cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc['value']), (200, SENTINEL))
        self.assertEqual(headers['cache-control'], ['no-store'])
        for field in ('USERNAME', 'ACCOUNT', 'password'):
            with self.subTest(field=field):
                self.assertEqual((await self.api('POST', '/api/pm/reveal', {'account': ACCOUNT, 'field': field},
                                                 cookie=cookie, csrf=csrf))[0], 400)

    async def test_an_error_answer_never_carries_the_error_text(self):
        cookie, csrf = await self.session()
        status, _, raw = await self.call('POST', '/api/pm/reveal', cookie=cookie, csrf=csrf, origin=ORIGIN,
                                         content_type='application/json',
                                         body=json.dumps({'account': '/no/such/one/', 'field': 'PASSWORD'}).encode())
        self.assertEqual(status, 409)
        self.assertNotIn(SENTINEL, shown(raw))
        self.assertEqual(json.loads(raw), {'ok': False, 'code': 'absent'})

    async def test_writes_pass_the_exact_request_and_answer_without_values(self):
        cookie, csrf = await self.session()
        value_b64 = base64.b64encode(SENTINEL.encode()).decode()
        request = {'action': 'set', 'account': ACCOUNT, 'field': 'PASSWORD', 'value_b64': value_b64,
                   'expected_version': 3}
        status, _, raw = await self.call('POST', '/api/pm/write', cookie=cookie, csrf=csrf, origin=ORIGIN,
                                         content_type='application/json', body=json.dumps(request).encode())
        self.assertEqual(status, 200)
        self.assertEqual(self.facade.writes, [request])
        self.assertNotIn(value_b64.encode(), raw)
        self.assertEqual(json.loads(raw)['result']['version'], 4)
        status, _, raw = await self.call('POST', '/api/pm/write', cookie=cookie, csrf=csrf, origin=ORIGIN,
                                         content_type='application/json',
                                         body=json.dumps(dict(request, expected_version=99)).encode())
        self.assertEqual((status, json.loads(raw)['code']), (409, 'conflict'))
        self.assertNotIn(value_b64.encode(), raw)
        self.assertFalse([line for line in self.log.lines if value_b64 in line])

    async def test_removals_need_the_typed_confirmation(self):
        cookie, csrf = await self.session()
        cases = [({'action': 'remove_account', 'account': ACCOUNT}, 400),
                 ({'action': 'remove_account', 'account': ACCOUNT, 'confirm': 'demo'}, 400),
                 ({'action': 'remove_field', 'account': ACCOUNT, 'field': 'PASSWORD', 'confirm': 'TOTP_SEED'}, 400),
                 ({'action': 'remove_account', 'account': ACCOUNT, 'confirm': ACCOUNT}, 400),
                 ({'action': 'remove_account', 'account': ACCOUNT_ID, 'displayed_path': ACCOUNT, 'confirm': 'demo'}, 400),
                 ({'action': 'remove_account', 'account': ACCOUNT_ID, 'displayed_path': ACCOUNT, 'confirm': ACCOUNT}, 200),
                 ({'action': 'remove_field', 'account': ACCOUNT, 'field': 'PASSWORD', 'confirm': 'PASSWORD'}, 200)]
        for doc, expected in cases:
            with self.subTest(doc=doc):
                self.assertEqual((await self.api('POST', '/api/pm/write', doc, cookie=cookie, csrf=csrf))[0], expected)
        self.assertEqual(self.facade.writes, [{'action': 'remove_account', 'account': ACCOUNT_ID},
                                              {'action': 'remove_field', 'account': ACCOUNT, 'field': 'PASSWORD'}])

    async def test_malformed_writes_never_reach_the_facade(self):
        cookie, csrf = await self.session()
        for doc in ({'action': 'drop_everything', 'account': ACCOUNT},
                    {'action': 'set', 'account': ACCOUNT, 'field': 'PASSWORD'},
                    {'action': 'set', 'account': ACCOUNT, 'field': 'PASSWORD', 'value_b64': 'eA==', 'alias': 'x'},
                    {'action': 'meta', 'account': ACCOUNT, 'changes': {}, 'confirm': ACCOUNT},
                    {'action': 'add_account', 'account': 5, 'record': {}}):
            with self.subTest(doc=doc):
                self.assertEqual((await self.api('POST', '/api/pm/write', doc, cookie=cookie, csrf=csrf))[0], 400)
        self.assertEqual(self.facade.writes, [])
        status, _, _ = await self.call('POST', '/api/pm/write', cookie=cookie, csrf=csrf, origin=ORIGIN,
                                       content_type='text/plain', body=b'{}')
        self.assertEqual(status, 400)

    async def test_the_page_holds_no_value(self):
        status, _, body = await self.call('GET', '/passwords?account=6c1e1c1e-0000-4000-8000-000000000001')
        self.assertEqual(status, 200)
        self.assertNotIn(SENTINEL.encode(), body)


# ---------- the Passwords page's endpoints (PES #149 R18, R19) ----------

CONFIRM = {'proposal': PROPOSAL_ID, 'decision': 'confirm', 'account': ACCOUNT_ID, 'old_entry': ENTRY_OLD,
           'new_entry': ENTRY_NEW}
#: Every endpoint the Passwords page added, with a valid request; the import is a streamed body (ImportTests).
NEW_ENDPOINTS = (
    ('POST', '/api/pm/search', {'query': 'qu3ry-t3xt'}),
    ('POST', '/api/pm/value', {'account': ACCOUNT_ID, 'field': 'PASSWORD'}),
    ('GET', '/api/pm/pending', None),
    ('POST', '/api/pm/audit', {'account': ACCOUNT_ID, 'limit': 20}),
    ('GET', '/api/pm/removed', None),
    ('POST', '/api/pm/sync', {'account': ACCOUNT_ID, 'action': 'on'}),
    ('POST', '/api/pm/sync/bulk', {'accounts': [ACCOUNT_ID], 'action': 'now'}),
    ('POST', '/api/pm/proposal', {'proposal': PROPOSAL_ID}),
    ('POST', '/api/pm/confirm', CONFIRM),
    ('POST', '/api/pm/import', None),
    # PES #149 R12 c: the certificate warnings, Accept this certificate and Revoke.
    ('GET', '/api/pm/cert/list', None),
    ('GET', '/api/pm/cert/tabs', None),
    ('POST', '/api/pm/cert/accept', {'tab': 'TAB1', 'account': ACCOUNT_ID}),
    ('POST', '/api/pm/cert/revoke', {'account': ACCOUNT_ID, 'host': '192.168.99.20'}),
)
#: The answers that carry a value (R19: copy, reveal and proposal answers); every other one is scrubbed.
VALUE_ANSWERS = ('/api/pm/value', '/api/pm/proposal')


class PasswordsPageMatrixTests(Harness):
    """Every endpoint the Passwords page added passes the same checks the existing ones do: the session, X-OM-CSRF,
    the exact Origin for a POST, Sec-Fetch-Site, and the identity checks that refuse Orca and Hermes on dev (this
    machine's addresses) and the gateway; a refused request never reaches the facade."""

    async def send(self, method, path, doc, **kw):
        if path == '/api/pm/import':
            kw.setdefault('headers', [])
            kw['headers'] = list(kw['headers']) + [('X-OM-Import', 'preview')]
            return await self.call(method, path, body=b'name,url,username,password\n', content_type='text/csv', **kw)
        body = json.dumps(doc).encode() if doc is not None else b''
        return await self.call(method, path, body=body, content_type='application/json' if doc is not None else None,
                               **kw)

    async def test_a_refused_request_never_reaches_the_facade(self):
        cookie, csrf = await self.session()
        refusals = {
            'no cookie': {'csrf': csrf, 'origin': ORIGIN},
            'no csrf': {'cookie': cookie, 'origin': ORIGIN},
            'another csrf': {'cookie': cookie, 'csrf': csrf[:-2] + 'xx', 'origin': ORIGIN},
            'cross-site': {'cookie': cookie, 'csrf': csrf, 'origin': ORIGIN, 'headers': [('Sec-Fetch-Site', 'cross-site')]},
            'same-site': {'cookie': cookie, 'csrf': csrf, 'origin': ORIGIN, 'headers': [('Sec-Fetch-Site', 'same-site')]},
            'another login': {'cookie': cookie, 'csrf': csrf, 'origin': ORIGIN, 'login': 'intruder@example.com'},
            'Orca or Hermes on dev': {'cookie': cookie, 'csrf': csrf, 'origin': ORIGIN, 'forwarded_for': '100.64.0.10'},
            'loopback on dev': {'cookie': cookie, 'csrf': csrf, 'origin': ORIGIN, 'forwarded_for': '127.0.0.1'},
            GATEWAY: {'cookie': cookie, 'csrf': csrf, 'origin': ORIGIN, 'forwarded_for': '100.64.0.16'},
        }
        post_only = {
            'no origin': {'cookie': cookie, 'csrf': csrf},
            'another origin': {'cookie': cookie, 'csrf': csrf, 'origin': 'https://evil.example'},
            'plain http origin': {'cookie': cookie, 'csrf': csrf, 'origin': 'http://' + HOST},
            'null origin': {'cookie': cookie, 'csrf': csrf, 'origin': 'null'},
        }
        for method, path, doc in NEW_ENDPOINTS:
            cases = dict(refusals, **(post_only if method == 'POST' else {}))
            for name, kw in cases.items():
                with self.subTest(path=path, case=name):
                    status, headers, body = await self.send(method, path, doc, **kw)
                    self.assertEqual(status, 403, name)
                    self.assertEqual(body, b'Forbidden\n')
                    self.assertEqual(headers['cache-control'], ['no-store'])
        self.assertEqual(self.facade.pm_calls, [], 'nothing refused reached the facade')

    async def test_a_node_whois_names_as_a_kit_machine_is_refused(self):
        cookie, csrf = await self.session()
        self.fake_whois = lambda client: dict(OWNER_NODE, name=f'{om_core.DEV_HOST}.tail0000.ts.net.', hostname=om_core.DEV_HOST)
        statuses = []
        for method, path, doc in NEW_ENDPOINTS:
            with self.subTest(path=path):
                # A fresh address: whois answers are kept per address for WHOIS_SECONDS.
                status, _, _ = await self.send(method, path, doc, cookie=cookie, csrf=csrf, origin=ORIGIN,
                                               forwarded_for='100.101.102.' + str(110 + len(statuses)))
                statuses.append(status)
        self.assertEqual(set(statuses), {403})
        self.assertEqual(self.facade.pm_calls, [])

    async def test_the_valid_request_is_served_no_store_with_the_security_headers(self):
        cookie, csrf = await self.session()
        for method, path, doc in NEW_ENDPOINTS:
            with self.subTest(path=path):
                status, headers, raw = await self.send(method, path, doc, cookie=cookie, csrf=csrf,
                                                       origin=ORIGIN if method == 'POST' else None)
                self.assertEqual(status, 200, raw)
                self.assertEqual(headers['cache-control'], ['no-store'])
                self.assertEqual(headers['pragma'], ['no-cache'])
                self.assertIn("default-src 'self'", headers['content-security-policy'][0])
                self.assertIn("frame-ancestors 'none'", headers['content-security-policy'][0])
                self.assertEqual(headers['x-content-type-options'], ['nosniff'])
                self.assertEqual(headers['x-frame-options'], ['DENY'])
                self.assertEqual(headers['content-type'], ['application/json'])
                text = shown(raw)
                self.assertNotIn(NONCE, text, 'a binding\'s nonce never reaches a page')
                if path not in VALUE_ANSWERS:
                    self.assertNotIn(SENTINEL, text, path + ' is scrubbed')
                    self.assertNotIn(SENTINEL_OLD, text)
                other = 'GET' if method == 'POST' else 'POST'
                self.assertEqual((await self.call(other, path, cookie=cookie, csrf=csrf, origin=ORIGIN))[0], 405)
        for line in self.log.lines:
            self.assertNotIn('qu3ry-t3xt', line, 'a search query is never logged')

    async def test_the_scrubbed_answers_keep_their_metadata(self):
        cookie, csrf = await self.session()
        _, _, doc = await self.api('POST', '/api/pm/search', {'query': 'note text'}, cookie=cookie, csrf=csrf)
        self.assertEqual(doc, {'ok': True, 'accounts': [{'id': ACCOUNT_ID, 'path': ACCOUNT, 'label': 'Demo',
                                                         'has_note': True}],
                               'matched': {ACCOUNT_ID: ['note']}}, 'a note is never in a search answer')
        _, _, doc = await self.api('GET', '/api/pm/pending', cookie=cookie, csrf=csrf)
        self.assertEqual(doc, {'ok': True, 'proposals': 2})
        _, _, doc = await self.api('POST', '/api/pm/audit', {}, cookie=cookie, csrf=csrf)
        self.assertEqual(doc['entries'][0]['channel'], 'telegram')
        self.assertNotIn('value', doc['entries'][0])
        _, _, doc = await self.api('GET', '/api/pm/removed', cookie=cookie, csrf=csrf)
        self.assertEqual((doc['items'][0]['item'], doc['items'][0]['entry']), (ITEM_ID, {'id': ENTRY_OLD, 'source': 'import'}))
        _, _, doc = await self.api('POST', '/api/pm/sync/bulk', {'accounts': [ACCOUNT_ID, ACCOUNT_ID[:-1] + '2'],
                                                                 'action': 'on'}, cookie=cookie, csrf=csrf)
        self.assertEqual(doc['results'], [{'account': ACCOUNT_ID, 'ok': True, 'result': {'outcome': 'unchanged'}},
                                          {'account': ACCOUNT_ID[:-1] + '2', 'ok': False, 'code': 'rate_limited'}])
        _, _, doc = await self.api('POST', '/api/pm/confirm', dict(CONFIRM, decision='decline'), cookie=cookie, csrf=csrf)
        self.assertEqual(doc, {'ok': True, 'result': {'state': 'declined', 'account': ACCOUNT_ID, 'revision': 5,
                                                      'sync': None}})
        self.assertEqual(('pm_audit', None, None), self.facade.pm_calls[2])

    async def test_certificate_management_lists_dev_partition_metadata_without_values(self):
        cookie, csrf = await self.session()
        status, _, doc = await self.api('GET', '/api/pm/cert/list', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        [account] = doc['accounts']
        self.assertEqual((account['id'], account['partition'], account['alias']),
                         (ACCOUNT_ID, 'dev', 'password-manager-dev'))
        self.assertNotIn('password', account)
        self.assertNotIn('note', account)

    async def test_malformed_requests_are_refused_before_the_facade(self):
        cookie, csrf = await self.session()
        bad = {
            '/api/pm/search': [{}, {'query': ''}, {'query': 'x' * 201}, {'query': 'a\x00b'}, {'query': 5},
                               {'query': 'a', 'alias': 'password-manager-dev'}],
            '/api/pm/value': [{'account': ACCOUNT_ID}, {'account': ACCOUNT_ID, 'field': 'USERNAME'},
                              {'account': ACCOUNT_ID, 'field': 'ACCOUNT'}, {'account': ACCOUNT_ID, 'field': 'password'},
                              {'account': ACCOUNT_ID, 'field': 'NOTE', 'entry': ENTRY_OLD},
                              {'account': ACCOUNT_ID, 'field': 'PASSWORD', 'entry': 'e1'},
                              {'account': 'EXAMPLE_DEMO', 'field': 'PASSWORD'}, {'account': '/../x/y/', 'field': 'PASSWORD'},
                              {'account': ACCOUNT_ID, 'field': 'PASSWORD', 'on_behalf': 'owner_ui'}],
            '/api/pm/audit': [{'limit': 0}, {'limit': 1001}, {'limit': '5'}, {'account': 'x'}, {'x': 1}],
            '/api/pm/sync': [{'account': ACCOUNT_ID}, {'account': ACCOUNT_ID, 'action': 'push'},
                             {'account': 'demo', 'action': 'on'}],
            '/api/pm/sync/bulk': [{'accounts': [], 'action': 'on'}, {'accounts': [ACCOUNT_ID] * 2, 'action': 'on'},
                                  {'accounts': [ACCOUNT], 'action': 'on'}, {'accounts': ACCOUNT_ID, 'action': 'on'},
                                  {'accounts': [ACCOUNT_ID[:-3] + format(i, '03x') for i in range(101)], 'action': 'on'},
                                  {'accounts': [ACCOUNT_ID], 'action': 'off', 'all': True},
                                  {'accounts': [ACCOUNT_ID], 'action': 'seed-on'}],
            '/api/pm/proposal': [{}, {'proposal': 'p1'}, {'proposal': PROPOSAL_ID, 'nonce': NONCE}],
            '/api/pm/confirm': [{k: v for k, v in CONFIRM.items() if k != 'new_entry'}, dict(CONFIRM, decision='yes'),
                                dict(CONFIRM, nonce=NONCE), dict(CONFIRM, channel='telegram'), dict(CONFIRM, account=ACCOUNT),
                                dict(CONFIRM, old_entry=None), dict(CONFIRM, new_entry='x'),
                                dict(CONFIRM, binding={'nonce': NONCE})],
        }
        for path, docs in bad.items():
            for doc in docs:
                with self.subTest(path=path, doc=doc):
                    self.assertEqual((await self.api('POST', path, doc, cookie=cookie, csrf=csrf))[0], 400)
        self.assertEqual(self.facade.pm_calls, [], 'nothing malformed reached the facade')
        # A removal of the Default to no password at all is a valid decision (no new entry).
        status, _, _ = await self.api('POST', '/api/pm/confirm', dict(CONFIRM, new_entry=None), cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)

    async def test_copy_and_reveal_answer_one_value_no_store_and_never_log_it(self):
        cookie, csrf = await self.session()
        for doc in ({'account': ACCOUNT_ID, 'field': 'PASSWORD'}, {'account': ACCOUNT, 'field': 'PASSWORD',
                                                                 'entry': ENTRY_NEW},
                    {'account': ACCOUNT_ID, 'field': 'NOTE'}, {'account': ACCOUNT_ID, 'field': 'TOTP_SEED'}):
            with self.subTest(doc=doc):
                status, headers, answer = await self.api('POST', '/api/pm/value', doc, cookie=cookie, csrf=csrf)
                self.assertEqual((status, headers['cache-control']), (200, ['no-store']))
                self.assertEqual(answer, {'ok': True, 'field': doc['field'], 'value': SENTINEL,
                                          'entry': doc.get('entry', ENTRY_OLD), 'default': 'entry' not in doc})
        self.assertEqual(self.facade.pm_calls[1], ('pm_value', ACCOUNT, 'PASSWORD', ENTRY_NEW))
        status, _, answer = await self.api('POST', '/api/pm/value', {'account': '/no/such/one/', 'field': 'PASSWORD'},
                                           cookie=cookie, csrf=csrf)
        self.assertEqual((status, answer), (409, {'ok': False, 'code': 'absent'}))
        self.assertIn('ui: pm value PASSWORD of an entry', self.log.lines)

    async def test_a_proposal_card_carries_its_two_values_and_never_its_binding(self):
        cookie, csrf = await self.session()
        status, headers, raw = await self.call('POST', '/api/pm/proposal', cookie=cookie, csrf=csrf, origin=ORIGIN,
                                               content_type='application/json',
                                               body=json.dumps({'proposal': PROPOSAL_ID}).encode())
        self.assertEqual((status, headers['cache-control']), (200, ['no-store']))
        doc = json.loads(raw)
        self.assertEqual((doc['old'], doc['new']), ({'entry': ENTRY_OLD, 'value': SENTINEL_OLD},
                                                     {'entry': ENTRY_NEW, 'value': SENTINEL}))
        self.assertNotIn('binding', doc['proposal'])
        self.assertNotIn(NONCE, raw.decode())
        self.assertEqual(doc['proposal']['proposer'], {'principal': 'hermes'})
        status, _, doc = await self.api('POST', '/api/pm/proposal', {'proposal': 'p' + 'f' * 16}, cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc), (409, {'ok': False, 'code': 'absent'}))

    async def test_a_confirmation_passes_exactly_what_the_card_showed(self):
        cookie, csrf = await self.session()
        status, _, doc = await self.api('POST', '/api/pm/confirm', CONFIRM, cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc['result']['state']), (200, 'applied'))
        status, _, doc = await self.api('POST', '/api/pm/confirm', dict(CONFIRM, old_entry=ENTRY_NEW), cookie=cookie,
                                        csrf=csrf)
        self.assertEqual((status, doc), (409, {'ok': False, 'code': 'binding_mismatch'}))
        self.assertEqual(self.facade.pm_calls, [
            ('pm_confirm', PROPOSAL_ID, 'confirm', {'account': ACCOUNT_ID, 'old_entry': ENTRY_OLD, 'new_entry': ENTRY_NEW}),
            ('pm_confirm', PROPOSAL_ID, 'confirm', {'account': ACCOUNT_ID, 'old_entry': ENTRY_NEW, 'new_entry': ENTRY_NEW})])
        self.assertIn('ui: pm proposal confirmed', self.log.lines)

    async def test_the_new_write_actions_pass_exactly_and_a_page_never_labels_its_writes(self):
        cookie, csrf = await self.session()
        writes = [{'action': 'add_entry', 'account': ACCOUNT_ID, 'value_b64': 'UEBzcy0x', 'as_default': True},
                  {'action': 'set_default', 'account': ACCOUNT_ID, 'entry': ENTRY_NEW, 'expected_version': 4},
                  {'action': 'allow_retry', 'account': ACCOUNT_ID, 'entry': ENTRY_OLD,
                   'failed_at': '2026-10-16T05:00:00Z', 'failure_id': 'f000000000000001a'},
                  {'action': 'allow_retry', 'account': ACCOUNT_ID, 'entry': ENTRY_OLD,
                   'failed_at': '2026-10-16T05:00:00Z'},
                  {'action': 'remove_entry', 'account': ACCOUNT_ID, 'entry': ENTRY_OLD},
                  {'action': 'note', 'account': ACCOUNT_ID, 'note_b64': None, 'expected_version': 4},
                  {'action': 'restore', 'account': ACCOUNT_ID, 'item': ITEM_ID},
                  {'action': 'add_account', 'account': '/web/example-test/user1/', 'record': {'label': 'Example'},
                   'value_b64': 'UEBzcy0x'}]
        for doc in writes:
            with self.subTest(action=doc['action']):
                status, _, raw = await self.call('POST', '/api/pm/write', cookie=cookie, csrf=csrf, origin=ORIGIN,
                                                 content_type='application/json', body=json.dumps(doc).encode())
                self.assertEqual(status, 200)
                self.assertNotIn(b'UEBzcy0x', raw)
        self.assertEqual(self.facade.writes, writes)
        for doc in (dict(writes[0], label='browser_save'), dict(writes[1], on_behalf='owner_ui'),
                    dict(writes[2], confirm=ACCOUNT_ID), {'action': 'allow_retry', 'account': ACCOUNT_ID,
                                                          'entry': ENTRY_OLD},
                    {'action': 'allow_retry', 'account': ACCOUNT_ID, 'failed_at': '2026-10-16T05:00:00Z'},
                    dict(writes[4], confirm=ACCOUNT_ID), {'action': 'add_account', 'account': '/a/b/c/', 'record': {},
                                                          'acknowledge_unknown': True}):
            with self.subTest(doc=doc):
                self.assertEqual((await self.api('POST', '/api/pm/write', doc, cookie=cookie, csrf=csrf))[0], 400)
        self.assertEqual(len(self.facade.writes), len(writes))

    async def test_tree_projects_login_retry_without_secrets(self):
        entry = {'id': ENTRY_OLD, 'source': 'import', 'added_at': '2026-10-14T08:00:00Z',
                 'last_login': {'at': '2026-10-14T09:00:00Z', 'outcome': 'failure', 'principal': 'orca_agent'},
                 'login_retry': {'failed_at': '2026-10-14T09:00:00Z', 'id': 'f000000000000001a',
                                 'state': 'none', 'secret': SENTINEL}}
        projected = server.pm_tree_view({'accounts': [{'id': ACCOUNT_ID, 'path': ACCOUNT, 'history': [entry]}]})
        self.assertEqual(projected['accounts'][0]['history'], [{
            'id': ENTRY_OLD, 'source': 'import', 'added_at': '2026-10-14T08:00:00Z',
            'last_login': {'at': '2026-10-14T09:00:00Z', 'outcome': 'failure'},
            'login_retry': {'failed_at': '2026-10-14T09:00:00Z', 'id': 'f000000000000001a', 'state': 'none'},
        }])
        self.assertNotIn(SENTINEL, json.dumps(projected))

    async def test_tree_keeps_only_dev_retry_metadata_on_the_authenticated_route(self):
        stamp = '2026-10-14T09:00:00Z'
        login = {'at': stamp, 'outcome': 'failure'}
        retry = {'failed_at': stamp, 'id': 'f000000000000001a', 'state': 'none'}
        entry = {'id': ENTRY_OLD, 'last_login': dict(login, secret=SENTINEL),
                 'login_retry': dict(retry, value=SENTINEL), 'password': SENTINEL, 'other': 'omit'}
        dev = {'id': ACCOUNT_ID, 'label': 'Development account', 'history': [entry],
               'note': SENTINEL, 'username': 'omit'}
        cookie, csrf = await self.session()
        with patch.object(self.facade, 'pm_tree',
                          return_value={'dev_login_failures': [dev], 'dev_retry_unavailable': True}):
            status, _, raw = await self.call('GET', '/api/pm/tree', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertFalse(SENTINEL in shown(raw), 'The tree contains a protected field.')
        tree = json.loads(raw)['tree']
        self.assertIs(tree['dev_retry_unavailable'], True)
        self.assertEqual(tree['dev_login_failures'], [
            {'id': ACCOUNT_ID, 'label': 'Development account',
             'history': [{'id': ENTRY_OLD, 'last_login': login, 'login_retry': retry}]}])

    async def test_dev_retry_http_acknowledgement_has_no_folder_or_revision(self):
        from om_browser_ctl import facade

        ui = object.__new__(facade.UiFacade)
        dev_id = '6c1e1c1e-0000-4000-8000-000000000002'
        targets = {facade.ALIAS: (ACCOUNT_ID, ENTRY_OLD), facade.DEV_ALIAS: (dev_id, ENTRY_NEW)}
        acknowledgement = {'action': 'allow_retry', 'changed': True, 'verified': True, 'retry_state': 'allowed'}
        folder = '/web/fixture/test-account/'

        async def pm(operation, fields, **_):
            account, entry = targets[fields['alias']]
            if operation == 'pm.tree':
                return {'accounts': [{'id': account, 'history': [{'id': entry}]}]}
            return dict(acknowledgement, account=folder, account_id=account, entry=entry, revision=7)

        ui._pm = pm
        cookie, csrf = await self.session()
        with patch.object(self.facade, 'pm_write', side_effect=ui.pm_write):
            for alias, (account, entry) in targets.items():
                with self.subTest(alias=alias):
                    status, _, reply = await self.api('POST', '/api/pm/write',
                        {'action': 'allow_retry', 'account': account, 'entry': entry,
                         'failed_at': '2026-10-14T09:00:00Z'}, cookie=cookie, csrf=csrf)
                    self.assertEqual(status, 200)
                    expected = (acknowledgement if alias == facade.DEV_ALIAS else
                                dict(acknowledgement, account=folder, account_id=account, entry=entry, revision=7))
                    self.assertEqual(reply['result'], expected)

    async def test_save_as_default_is_an_explicit_choice_on_update_only(self):
        cookie, csrf = await self.session()
        update = {'offer_id': 'O1', 'account': 'A1', 'expected_version': 3}
        self.assertEqual((await self.api('POST', '/api/pm/offers/save', dict(update, default=True), cookie=cookie,
                                         csrf=csrf))[0], 200)
        self.assertEqual(self.facade.saves, [dict(update, default=True)])
        for doc in (dict(update, default=False), dict(update, default='true'),
                    {'offer_id': 'O1', 'new': {'path': '/web/example-test/user1/', 'label': 'Example'}, 'default': True}):
            with self.subTest(doc=doc):
                self.assertEqual((await self.api('POST', '/api/pm/offers/save', doc, cookie=cookie, csrf=csrf))[0], 400)
        self.assertEqual(len(self.facade.saves), 1)
        self.assertIn('ui: pm offer saved (update as default)', self.log.lines)


class ImportTests(Harness):
    """CSV import from the Passwords page (R3): the file is the request body, streamed to the controller and never
    written to a file by the server; bounded by om_pm_api.MAX_CSV; preview, then apply of exactly that file."""

    persist_sessions = True

    async def send(self, cookie, csrf, body, *, mode='preview', digest=None, chunked=False, length=None,
                   content_type='text/csv'):
        headers = [('X-OM-Import', mode)] if mode is not None else []
        if digest is not None:
            headers.append(('X-OM-Preview-SHA256', digest))
        if chunked:
            headers.append(('Transfer-Encoding', 'chunked'))
            framed = b''.join(b'%x\r\n' % len(body[i:i + 65536]) + body[i:i + 65536] + b'\r\n'
                              for i in range(0, len(body), 65536)) + b'0\r\n\r\n'
        else:
            headers.append(('Content-Length', str(len(body) if length is None else length)))
            framed = body
        return await self.raw(request_bytes('POST', '/api/pm/import', cookie=cookie, csrf=csrf, origin=ORIGIN,
                                            content_type=content_type, length=False, headers=headers) + framed)

    def csv(self, rows):
        return ('name,url,username,password,note\r\n' + ''.join(
            'Example ' + str(i) + ',https://example.test/' + str(i) + ',user1,P@ss-' + str(i) + ' ' + SENTINEL + ',\r\n'
            for i in range(rows))).encode('utf-8')

    async def test_a_preview_streams_the_file_to_the_controller_and_writes_nothing(self):
        global WRITES
        cookie, csrf = await self.session()
        body = self.csv(9000)
        self.assertGreater(len(body), 2 * web.CHUNK)
        WRITES = []
        try:
            status, headers, raw = await self.send(cookie, csrf, body)
            seen, WRITES = WRITES, None
        finally:
            WRITES = None
        self.assertEqual((status, headers['cache-control']), (200, ['no-store']), raw)
        self.assertEqual(seen, [], 'the import was written to a file')
        [(name, mode, data, chunks, digest, kind)] = self.facade.pm_calls
        self.assertEqual((name, mode, data, digest, kind), ('pm_import', 'preview', body, None, 'async_generator'))
        self.assertGreaterEqual(chunks, 2, 'the body reached the controller as it arrived, not as one piece')
        doc = json.loads(raw)
        self.assertEqual(doc['result']['csv_sha256'], hashlib.sha256(body).hexdigest())
        self.assertEqual(doc['result']['refused'], [{'row': 3, 'reason': 'bad_quoting'}])
        self.assertNotIn('csv_b64', doc['result'])
        self.assertNotIn(SENTINEL, shown(raw))
        self.assertEqual(os.listdir(self.downloads), [], 'nothing in the downloads folder')
        self.assertIn('ui: pm import preview (' + str(len(body)) + ' bytes)', self.log.lines)
        for line in self.log.lines:
            self.assertNotIn('P@ss-', line)

    async def test_apply_names_the_previewed_file_and_chunked_bodies_stream_too(self):
        cookie, csrf = await self.session()
        body = self.csv(3)
        digest = hashlib.sha256(body).hexdigest()
        status, _, raw = await self.send(cookie, csrf, body, mode='apply', digest=digest, chunked=True)
        self.assertEqual(status, 200, raw)
        self.assertEqual(self.facade.pm_calls[0][:3] + self.facade.pm_calls[0][4:5], ('pm_import', 'apply', body, digest))

    async def test_a_file_over_the_limit_is_refused_and_the_rest_never_read(self):
        import om_pm_api
        cookie, csrf = await self.session()
        status, _, raw = await self.send(cookie, csrf, b'x' * 16, length=om_pm_api.MAX_CSV + 1)
        self.assertEqual((status, json.loads(raw)), (413, {'ok': False, 'code': 'too_large'}))
        self.assertEqual(self.facade.pm_calls, [], 'refused by its announced length, before the controller')
        status, _, raw = await self.send(cookie, csrf, b'y' * (om_pm_api.MAX_CSV + 70000), chunked=True)
        self.assertEqual((status, json.loads(raw)), (413, {'ok': False, 'code': 'too_large'}))
        self.assertEqual(self.facade.pm_calls, [], 'the controller stopped reading at the limit')

    async def test_the_mode_and_the_digest_are_checked(self):
        cookie, csrf = await self.session()
        body = self.csv(1)
        digest = hashlib.sha256(body).hexdigest()
        for kw in ({'mode': None}, {'mode': 'merge'}, {'mode': 'apply'}, {'mode': 'preview', 'digest': digest},
                   {'mode': 'apply', 'digest': digest.upper()}, {'mode': 'apply', 'digest': digest[:-1]},
                   {'content_type': 'application/json'}, {'content_type': 'multipart/form-data; boundary=x'}):
            with self.subTest(kw=kw):
                self.assertEqual((await self.send(cookie, csrf, body, **kw))[0], 400)
        self.assertEqual(self.facade.pm_calls, [])


class AuthWaitTests(Harness):
    async def test_waits_are_listed_without_values(self):
        cookie, csrf = await self.session()
        status, _, raw = await self.call('GET', '/api/auth/waits', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertNotIn(SENTINEL_CODE.encode(), raw)
        self.assertEqual(json.loads(raw)['waits'][0]['request_id'], 'r1')

    async def test_a_code_is_delivered_once_and_never_echoed_or_logged(self):
        cookie, csrf = await self.session()
        status, _, raw = await self.call('POST', '/api/auth/submit', cookie=cookie, csrf=csrf, origin=ORIGIN,
                                         content_type='application/json',
                                         body=json.dumps({'request_id': 'r1', 'value': SENTINEL_CODE}).encode())
        self.assertEqual(status, 200)
        self.assertEqual(self.facade.submitted, [('r1', SENTINEL_CODE)])
        self.assertNotIn(SENTINEL_CODE.encode(), raw)
        self.assertEqual(json.loads(raw)['result'], {'state': 'delivered'})
        status, _, raw = await self.api('POST', '/api/auth/submit', {'request_id': 'gone', 'value': SENTINEL_CODE},
                                        cookie=cookie, csrf=csrf)
        self.assertEqual((status, raw), (409, {'ok': False, 'code': 'expired'}))

    async def test_malformed_submissions_are_refused(self):
        cookie, csrf = await self.session()
        for doc in ({'request_id': 'r1'}, {'request_id': '../x', 'value': '1'}, {'request_id': 'r1', 'value': ''},
                    {'request_id': 'r1', 'value': 'x' * 257}, {'request_id': 'r1', 'value': '1', 'extra': 1}):
            with self.subTest(doc=doc):
                self.assertEqual((await self.api('POST', '/api/auth/submit', doc, cookie=cookie, csrf=csrf))[0], 400)
        self.assertEqual(self.facade.submitted, [])
        status, _, _ = await self.api('POST', '/api/auth/submit', {'request_id': 'r1', 'value': '1'},
                                      cookie=cookie, csrf=csrf, origin='https://evil.example')
        self.assertEqual(status, 403)


# ---------- the vendored client ----------

class VendorTests(unittest.TestCase):
    NOVNC = UI / 'vendor' / 'novnc'

    def test_the_vendored_files_match_their_provenance(self):
        doc = json.loads((self.NOVNC / 'PROVENANCE.json').read_text())
        self.assertEqual((doc['version'], doc['tag']), ('1.7.0', 'v1.7.0'))
        self.assertEqual(doc['source_url'], 'https://github.com/novnc/noVNC/archive/refs/tags/v1.7.0.tar.gz')
        self.assertRegex(doc['tarball_sha256'], r'\A[0-9a-f]{64}\Z')
        present = {p.relative_to(self.NOVNC).as_posix() for p in self.NOVNC.rglob('*') if p.is_file()} - {'PROVENANCE.json'}
        self.assertEqual(present, set(doc['files']))
        for rel, digest in doc['files'].items():
            with self.subTest(rel):
                self.assertEqual(hashlib.sha256((self.NOVNC / rel).read_bytes()).hexdigest(), digest)
        for licence in ('LICENSE.txt', 'docs/LICENSE.MPL-2.0', 'vendor/pako/LICENSE'):
            self.assertIn(licence, doc['files'])

    def test_the_patched_files_name_their_upstream_commits(self):
        """Every upstream or CE patch names its files, and each keeps its unchanged release digest."""
        doc = json.loads((self.NOVNC / 'PROVENANCE.json').read_text())
        patched = {rel for patch in doc['patches'] + doc['local_patches'] for rel in patch['files']}
        self.assertEqual(set(doc['patched_from']), patched)
        for patch in doc['patches']:
            with self.subTest(patch['commit']):
                self.assertRegex(patch['commit'], r'\A[0-9a-f]{40}\Z')
                self.assertEqual(patch['url'], 'https://github.com/novnc/noVNC/commit/' + patch['commit'])
        self.assertEqual(len(doc['local_patches']), 1)
        local = doc['local_patches'][0]
        self.assertEqual(local['id'], 'CE-C3-touch-cancel')
        self.assertEqual(set(local['files']), {'core/rfb.js', 'core/input/gesturehandler.js'})
        self.assertEqual(local['regression'], 'tests/test_browser_presence_corrections.py:TouchCorrections')
        self.assertTrue(local['summary'])
        for rel, release_digest in doc['patched_from'].items():
            self.assertRegex(release_digest, r'\A[0-9a-f]{64}\Z')
            self.assertNotEqual(doc['files'][rel], release_digest, rel + ' is listed as patched but is the release file')

    def test_no_vendored_module_awaits_at_top_level(self):
        """A top-level await holds the whole module graph: noVNC 1.7.0 awaited a WebCodecs check whose flush() never
        resolves on some Android Chromium browsers, so the viewer never connected (the owner's phone)."""
        files = sorted(str(p) for p in self.NOVNC.rglob('*.js'))
        script = ("import vm from 'node:vm'; import fs from 'node:fs';\n"
                  "const out = [];\n"
                  "for (const f of JSON.parse(process.argv[2])) {\n"
                  "  if (new vm.SourceTextModule(fs.readFileSync(f, 'utf8'), { identifier: f }).hasTopLevelAwait()) out.push(f);\n"
                  "}\n"
                  "console.log(JSON.stringify(out));\n")
        p = subprocess.run(['node', '--experimental-vm-modules', '--no-warnings', '--input-type=module', '-',
                            json.dumps(files)], input=script, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        self.assertGreater(len(files), 40)
        self.assertEqual(json.loads(p.stdout.strip().splitlines()[-1]), [])

    def test_the_browser_module_loads_whatever_webcodecs_does(self):
        """novnc/noVNC 7834e6673 and 9b06d725d: the module finishes loading when VideoDecoder's flush() never ends,
        and when VideoDecoder has no isConfigSupported; the H.264 check then only ends false or never."""
        url = (self.NOVNC / 'core' / 'util' / 'browser.js').as_uri()
        script = ("const [url, mode] = process.argv.slice(2);\n"
                  "globalThis.window = globalThis;\n"
                  "globalThis.addEventListener = () => {}; globalThis.removeEventListener = () => {};\n"
                  "globalThis.document = { documentElement: {}, body: { appendChild() {} }, createElement: () => ({ style: {}, appendChild() {} }) };\n"
                  "Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { maxTouchPoints: 5, platform: 'Linux armv8l' } });\n"
                  "globalThis.EncodedVideoChunk = class { constructor(o) { Object.assign(this, o); } };\n"
                  "globalThis.VideoDecoder = mode === 'flush-hangs'\n"
                  "  ? class { static async isConfigSupported() { return { supported: true }; } configure() {} decode() {} flush() { return new Promise(() => {}); } }\n"
                  "  : class { };\n"
                  "const result = await Promise.race([\n"
                  "  import(url).then((m) => 'loaded ' + m.supportsWebCodecsH264Decode, (e) => 'failed ' + e),\n"
                  "  new Promise((r) => setTimeout(() => r('still loading'), 3000))]);\n"
                  "await new Promise((r) => setTimeout(r, 50));\n"
                  "const m = result.startsWith('loaded') ? await import(url) : null;\n"
                  "console.log(JSON.stringify({ result, after: m && m.supportsWebCodecsH264Decode }));\n"
                  "process.exit(0);\n")
        for mode in ('flush-hangs', 'no-isConfigSupported'):
            with self.subTest(mode):
                p = subprocess.run(['node', '--input-type=module', '-', url, mode], input=script, capture_output=True, text=True, timeout=60)
                self.assertEqual(p.returncode, 0, p.stderr[-2000:])
                out = json.loads(p.stdout.strip().splitlines()[-1])
                self.assertEqual(out['result'], 'loaded false', out)       # H.264 stays off; the other encodings are used
                self.assertFalse(out['after'], out)

    def test_every_module_import_resolves_to_a_vendored_file(self):
        pattern = re.compile(r'''(?:^|\n)\s*(?:import|export)\s[^;]*?from\s+['"]([^'"]+)['"]|(?:^|\n)\s*import\s+['"]([^'"]+)['"]''')
        roots = [UI / 'static' / name for name in ('viewer.js', 'om-files.js', 'om-passwords.js')]
        seen, todo = set(), list(roots)
        mapping = {UI / 'novnc': self.NOVNC}
        while todo:
            path = todo.pop()
            if path in seen:
                continue
            seen.add(path)
            self.assertTrue(path.is_file(), str(path))
            for m in pattern.finditer(path.read_text()):
                spec = m.group(1) or m.group(2)
                self.assertTrue(spec.startswith('.'), spec)
                target = pathlib.Path(os.path.normpath(path.parent / spec))
                for virtual, real in mapping.items():
                    if virtual in target.parents:
                        target = real / target.relative_to(virtual)
                todo.append(target)
        self.assertIn(self.NOVNC / 'core' / 'rfb.js', seen)
        served = set(server.Assets().files)
        for path in seen:
            rel = ('app/' + path.name) if path.parent == UI / 'static' else 'novnc/' + path.relative_to(self.NOVNC).as_posix()
            self.assertIn(rel, served)


class ScrubTests(unittest.TestCase):
    def test_value_shaped_keys_are_dropped_at_any_depth(self):
        doc = {'a': [{'value': 1, 'b': {'password': 2, 'token': 3, 'value_b64': 4, 'has_password': True}}],
               'code': '123456', 'ok': {'code': 'expired'}}
        self.assertEqual(server.scrub(doc), {'a': [{'b': {'has_password': True}}], 'ok': {'code': 'expired'}})

    def test_field_names_as_keys_of_version_maps_are_kept(self):
        versions = {'versions': {'ACCOUNT': 2, 'PASSWORD': 1, 'TOTP_SEED': 1}}
        self.assertEqual(server.scrub(versions), versions)

    def test_error_codes_are_words_only(self):
        self.assertEqual(server.error_code(Coded('unknown_outcome')), 'unknown_outcome')
        self.assertEqual(server.error_code(Coded('Has Spaces')), 'failed')
        self.assertEqual(server.error_code(ValueError(SENTINEL)), 'failed')



# ---------- the viewer page's keys across a change of control (node, no browser) ----------

VIEWER_STUBS = {
    # noVNC as far as the page uses it, and as 1.7.0 behaves: a view-only RFB sends no key, and setting viewOnly
    # releases (into nothing) the keys its keyboard holds down.
    'novnc/core/rfb.js': """
export default class RFB {
  constructor(screen) { this._viewOnly = false; this._keyboard = new Keyboard(this); globalThis.__rfb = this;
    this._canvas = globalThis.__element('canvas'); this._canvas.parentNode = screen; }
  focus() { this._canvas.focus(); }
  addEventListener(type, fn) { (this._listeners = this._listeners || {})[type] = fn; }
  get viewOnly() { return this._viewOnly; }
  set viewOnly(v) { this._viewOnly = v; if (v) this._keyboard.ungrab(); }
  sendKey(keysym, code, down) {
    globalThis.__note([this._viewOnly ? 'dropped' : 'key', keysym, down]);
    if (!this._viewOnly) (globalThis.__sent = globalThis.__sent || []).push([keysym, code, down]);   // with the scancode
  }
  _sendMouse(x, y, mask) { if (!this._viewOnly) globalThis.__note(['pointer', x, y, mask]); }
  disconnect() {}
  clipboardPasteFrom(text) { globalThis.__note(['paste-from', text]); }
}
class Keyboard {
  constructor(rfb) { this.rfb = rfb; this._keyDownList = {}; }
  press(code, keysym) { this._keyDownList[code] = keysym; this.rfb.sendKey(keysym, code, true); }
  _allKeysUp() { for (const code in this._keyDownList) { const k = this._keyDownList[code]; delete this._keyDownList[code]; this.rfb.sendKey(k, code, false); } }
  ungrab() { this._allKeysUp(); }
  grab() {}
}
""",
    'novnc/core/input/keysym.js': "export default new Proxy({}, { get: (_, name) => ({ XK_Control_L: 65507, XK_Control_R: 65508, XK_Alt_L: 65513, XK_Alt_R: 65514, XK_Meta_L: 65511, XK_Meta_R: 65512, XK_Super_L: 65515, XK_Super_R: 65516, XK_ISO_Level3_Shift: 65027, XK_Shift_L: 65505, XK_Return: 65293, XK_BackSpace: 65288, XK_v: 118 })[name] || 1 });\n",
    'novnc/core/input/keysymdef.js': "export default { lookup: (cp) => cp };\n",
    'static/common.js': """
export const banner = () => {};
export const clear = (node) => node;
export const el = () => globalThis.__element();
export const copyCode = el;
export const copyStatusIn = () => {};
export const pick = (obj, ...paths) => { for (const p of paths) { const v = p.split('.').reduce((o, k) => (o == null ? o : o[k]), obj); if (v !== undefined && v !== null) return v; } return undefined; };
export const show = (v) => String(v);
export const tipAddsInfo = (node, tip) => Boolean(tip);
export const when = (v) => String(v);
export const chinaClock = () => "16:18";
export function events(cb) { globalThis.__events = doc => { globalThis.__status = doc; cb(doc); }; }
export async function api(method, path) {
  globalThis.__note(['api', method, path]);
  if (globalThis.__api) return globalThis.__api(method, path);
  if (path === '/api/control/resume') {
    globalThis.__note(['server-control', false]);   // the server ends control
    globalThis.__status = { owner_has_control: false, status: { control: { mode: 'agents' } } };
  }
  return globalThis.__status || { owner_has_control: false, status: { control: { mode: 'agents' } } };
}
""",
    'novnc/core/util/events.js': "export function releaseCapture() { document.captureElement = null; }\n",
    # The Password Manager panel (panel.js) has its own tests (PanelTests); the page only tells it control and events.
    'static/panel.js': "export function startPanel() { return { control() {}, event() {} }; }\n",
    # The app shell (shell.js) has its own tests (test_browser_ui_layout); the page passes it its status messages.
    'static/shell.js': "export function startShell() { return { update() {}, connection() {} }; }\n",
    'static/routes.js': (UI / 'static/routes.js').read_text(),
    'static/presence-real.js': (UI / 'static/presence.js').read_text(),
    'static/presence.js': """
export { AGENTS_CONTROL, FirstInput, controlCountdown } from './presence-real.js';
export function startPresence(connected) { connected(true); return { report() {}, input: async () => ({ owner_has_control: true, epoch: 2 }),
  focused: () => document.visibilityState === 'visible' && document.hasFocus() &&
    (document.getElementById('screen').contains(document.activeElement) || document.activeElement === document.getElementById('kbd-input')),
  screenInput() {},
  cancelIdle: async () => ({}), pause() { connected(false); }, resume() { connected(true); } }; }
""",
    'run.mjs': """
globalThis.setInterval = () => 1;  // the local countdown is driven explicitly by its own fixtures
globalThis.__log = [];
globalThis.__times = [];
globalThis.__note = (entry) => { globalThis.__log.push(entry); globalThis.__times.push(performance.now()); };
const listeners = new Map();
globalThis.__element = (name) => {
  const node = { hidden: false, disabled: false, textContent: '', value: '', className: '', dataset: {}, name,
    setAttribute() {}, append() {}, focus() { globalThis.__focus(this); },
    blur() { if (document.activeElement === this) globalThis.__focus(document.body); }, setSelectionRange() {},
    contains(n) { for (; n; n = n.parentNode) if (n === this) return true; return false; },
    addEventListener(type, fn) { const key = name + ':' + type, before = listeners.get(key);
      listeners.set(key, before ? (e) => { before(e); if (!e.stopped) fn(e); } : fn); } };
  return node;
};
const elements = new Map();
const byId = (id) => { if (!elements.has(id)) elements.set(id, globalThis.__element(id)); return elements.get(id); };
const mod = Object.assign(globalThis.__element('mod:Control_L'), { dataset: { mod: 'Control_L' } });
globalThis.document = { title: '', fullscreenElement: null, visibilityState: 'visible', hasFocus: () => true,
  getElementById: byId, addEventListener(type, fn) { const key = 'document:' + type, before = listeners.get(key);
    listeners.set(key, before ? e => { before(e); if (!e?.stopped) fn(e); } : fn); },
  querySelector: (q) => (q.includes('data-mod') ? mod : null),
  querySelectorAll: (q) => (q.includes('[data-mod]') ? [mod] : []) };
globalThis.window = { addEventListener(type, fn) { const key = 'window:' + type, before = listeners.get(key);
  listeners.set(key, before ? e => { before(e); if (!e?.stopped) fn(e); } : fn); }, confirm: () => true };
document.body = byId('BODY'); document.activeElement = document.body;
globalThis.__focus = node => {
  const old = document.activeElement;
  if (old === node) return;
  const event = (target, relatedTarget) => ({ target, relatedTarget, isTrusted: true });
  document.activeElement = document.body;
  listeners.get(old.name + ':blur')?.(event(old, node));
  listeners.get('document:focusout')?.(event(old, node));
  document.activeElement = node;
  listeners.get(node.name + ':focus')?.(event(node, old));
  listeners.get('document:focusin')?.(event(node, old));
};
globalThis.location = { protocol: 'https:', host: 'dev.example.ts.net' };
await import('./static/viewer.js');
const settle = () => new Promise((r) => setTimeout(r, 400));
const scenario = process.argv[2];
globalThis.__events({ owner_has_control: true, status: { control: { mode: 'owner' } } });
listeners.get('mod:Control_L:click')();              // Ctrl latched on the touch keyboard bar
globalThis.__rfb._keyboard.press('KeyA', 97);        // and a key still down on a hardware keyboard
if (scenario === 'resume') {
  await listeners.get('resume:click')();
} else {                                             // control ended elsewhere (another device resumed)
  globalThis.__note(['server-control', false]);      // the server first, the page learns it from the next event
  globalThis.__events({ owner_has_control: false, status: { control: { mode: 'agents' } } });
}
await settle();
console.log(JSON.stringify({ log: globalThis.__log, times: globalThis.__times }));
""",
}


CLIPBOARD_RUN = """
globalThis.setInterval = () => 1;  // no wall-clock countdown loop in clipboard fixtures
globalThis.__log = [];
globalThis.__note = (entry) => { globalThis.__log.push(entry); };
const listeners = new Map();
const canvas = { name: 'canvas' };
globalThis.__element = (name) => {
  const node = { hidden: false, disabled: false, textContent: '', value: '', className: '', dataset: {}, name,
    setAttribute() {}, append() {}, focus() {}, blur() {}, setSelectionRange() {},
    contains(n) { return n === this || (name === 'screen' && n === canvas); },
    addEventListener(type, fn) { const key = name + ':' + type, before = listeners.get(key);
      listeners.set(key, before ? (e) => { before(e); if (!e.stopped) fn(e); } : fn); } };
  return node;
};
const elements = new Map();
const byId = (id) => { if (!elements.has(id)) elements.set(id, globalThis.__element(id)); return elements.get(id); };
const scenario = process.argv[2];
let focused = !scenario.includes('unfocused');
const mod = Object.assign(globalThis.__element('mod:Control_L'), { dataset: { mod: 'Control_L' } });
globalThis.document = { title: '', fullscreenElement: null, getElementById: byId, hasFocus: () => focused,
  querySelector: (q) => (q.includes('data-mod') ? mod : null), querySelectorAll: (q) => (q.includes('[data-mod]') ? [mod] : []),
  addEventListener(type, fn) { listeners.set('document:' + type, fn); } };
globalThis.window = { addEventListener(type, fn) { const key = 'window:' + type, before = listeners.get(key);
  listeners.set(key, before ? (e) => { before(e); fn(e); } : fn); }, confirm: () => true };
globalThis.location = { protocol: 'https:', host: 'dev.example.ts.net' };
Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { clipboard: {   // node has a read-only one
  writeText: async (t) => { globalThis.__note(['device-write', t]); if (scenario.includes('refused')) throw new Error('NotAllowedError'); } } } });
await import('./static/viewer.js');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const owner = !scenario.includes('no-control');
globalThis.__events({ owner_has_control: owner, status: { control: { mode: owner ? 'owner' : 'agents' } } });
const rfb = globalThis.__rfb;
const ev = (fields) => Object.assign({ stopped: false, prevented: false,
  stopImmediatePropagation() { this.stopped = true; globalThis.__note(['stopped', this.type]); },
  preventDefault() { this.prevented = true; globalThis.__note(['prevented', this.type]); } }, fields);
const paste = (target, text) => listeners.get('document:paste')(ev({ type: 'paste', target,
  clipboardData: { getData: (kind) => (kind === 'text/plain' ? text : '') } }));
if (scenario.startsWith('copy')) {
  rfb._listeners.clipboard({ detail: { text: 'from the desktop' } });
  globalThis.__note(['panel', byId('clip-text').value]);
} else if (scenario.startsWith('paste-ctrl')) {
  rfb._keyboard.press('ControlLeft', 65507);          // noVNC has sent the Ctrl the owner holds
  listeners.get('screen:keydown')(ev({ type: 'keydown', key: 'v', code: 'KeyV', ctrlKey: true }));
  if (!scenario.includes('no-event')) paste(canvas, 'from the device');
  await sleep(400);
  listeners.get('screen:keyup')(ev({ type: 'keyup', key: 'v', code: 'KeyV', ctrlKey: true }));
} else if (scenario === 'paste-shift-insert') {
  rfb._keyboard.press('ShiftLeft', 65505);
  listeners.get('screen:keydown')(ev({ type: 'keydown', key: 'Insert', code: 'Insert', shiftKey: true }));
  paste(canvas, 'from the device');
} else if (scenario === 'paste-touch') {
  paste(byId('kbd-input'), 'from the device');
} else if (scenario === 'paste-drawer') {
  paste(byId('q'), 'into a drawer field');         // the Passwords drawer's search field
} else if (scenario === 'paste-altgr') {
  rfb._keyboard.press('AltRight', 65027);            // AltGr+V types a character; it is not a paste
  listeners.get('screen:keydown')(ev({ type: 'keydown', key: 'v', code: 'KeyV', ctrlKey: true, altKey: true }));
} else if (scenario === 'paste-mac') {
  rfb._keyboard.press('MetaLeft', 65513);            // noVNC sends a Mac's left Cmd as Alt_L
  listeners.get('screen:keydown')(ev({ type: 'keydown', key: 'v', code: 'KeyV', metaKey: true }));
  paste(canvas, 'from the device');
} else if (scenario === 'paste-touch-latched') {
  listeners.get('mod:Control_L:click')();             // the keyboard bar's Ctrl, latched
  paste(byId('kbd-input'), 'from the device');
} else if (scenario === 'paste-control-cycle') {
  rfb._keyboard.press('ControlLeft', 65507);
  listeners.get('screen:keydown')(ev({ type: 'keydown', key: 'v', code: 'KeyV', ctrlKey: true }));
  globalThis.__note(['control-ended']);
  globalThis.__events({ owner_has_control: false, status: { control: { mode: 'agents' } } });
  globalThis.__events({ owner_has_control: true, status: { control: { mode: 'owner' } } });
  globalThis.__note(['control-again']);
} else if (scenario === 'paste-late') {
  rfb._keyboard.press('ControlLeft', 65507);
  listeners.get('screen:keydown')(ev({ type: 'keydown', key: 'v', code: 'KeyV', ctrlKey: true }));
  await sleep(350);                                  // past the wait: the desktop pasted its own
  paste(canvas, 'from the device');
} else if (scenario.startsWith('gesture-')) {           // what a paste event answers, after the key paste
  const keyPaste = () => {
    rfb._keyboard.press('ControlLeft', 65507);
    listeners.get('screen:keydown')(ev({ type: 'keydown', key: 'v', code: 'KeyV', ctrlKey: true }));
  };
  if (scenario === 'gesture-very-late') {           // V still held, its event long after the desktop pasted
    keyPaste(); await sleep(2400);
  } else if (scenario === 'gesture-released') {     // V went up, the desktop pasted, then a menu paste
    keyPaste(); listeners.get('screen:keyup')(ev({ type: 'keyup', key: 'v', code: 'KeyV', ctrlKey: true }));
    await sleep(350);
  } else if (scenario === 'gesture-pointer') {      // V still held, the desktop pasted, then a pointer
    keyPaste(); await sleep(350); listeners.get('document:pointerdown')(ev({ type: 'pointerdown' }));
  } else if (scenario === 'gesture-cmd-released') { // a Mac sends no release for V, only for Cmd
    rfb._keyboard.press('MetaLeft', 65513);
    listeners.get('screen:keydown')(ev({ type: 'keydown', key: 'v', code: 'KeyV', metaKey: true }));
    paste(canvas, 'from the device');
    listeners.get('screen:keyup')(ev({ type: 'keyup', key: 'Meta', code: 'MetaLeft' }));
  } else if (scenario === 'gesture-control-cycle') {
    keyPaste();
    globalThis.__events({ owner_has_control: false, status: { control: { mode: 'agents' } } });
    globalThis.__events({ owner_has_control: true, status: { control: { mode: 'owner' } } });
  } else if (scenario === 'gesture-reconnect') {
    keyPaste(); listeners.get('reconnect:click')();
  } else if (scenario === 'gesture-blur') {
    keyPaste(); listeners.get('window:blur')();
  } else if (scenario === 'gesture-blur-focus') {
    keyPaste(); listeners.get('window:blur')(); listeners.get('window:focus')();
  }
  globalThis.__note(['then']);
  paste(canvas, 'later text');
  await sleep(350);
} else if (scenario === 'paste-stale-latch') {
  listeners.get('screen:keydown')(ev({ type: 'keydown', key: 'v', code: 'KeyV', metaKey: true }));
  paste(canvas, 'from the device');                  // and V's release never comes
  listeners.get('screen:keydown')(ev({ type: 'keydown', key: 'v', code: 'KeyV' }));     // a plain V later
  listeners.get('screen:keyup')(ev({ type: 'keyup', key: 'v', code: 'KeyV' }));
}
await sleep(400);
console.log(JSON.stringify({ log: globalThis.__log, sent: globalThis.__sent || [] }));
"""


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class ViewerClipboardTests(unittest.TestCase):
    """The device's clipboard and the desktop's follow each other while the owner holds control: a copy on the desktop
    is written to the device, and a paste on the viewer gives the desktop the device's text before it presses Ctrl+V
    there (the owner, 2026-10-15: "i cant copy paste text from the browser to my laptop-1 computer")."""

    def run_page(self, scenario):
        return [tuple(e) for e in self.run_full(scenario)['log']]

    def run_full(self, scenario):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            stubs = dict(VIEWER_STUBS, **{'run.mjs': CLIPBOARD_RUN})
            for rel, text in stubs.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(text)
            (root / 'static/viewer.js').write_text((UI / 'static' / 'viewer.js').read_text())
            p = subprocess.run(['node', str(root / 'run.mjs'), scenario], capture_output=True, text=True, timeout=60,
                               cwd=d, env={'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d})
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        return json.loads(p.stdout.strip().splitlines()[-1])

    def test_a_copy_on_the_desktop_reaches_the_device_and_nothing_keeps_it(self):
        # PES 192 R4: the Clipboard panel is gone; the device's clipboard is the only place a copy goes.
        log = self.run_page('copy')
        self.assertIn(('device-write', 'from the desktop'), log)
        self.assertIn(('panel', ''), log)                     # no element of the page holds the copied text
        for rel in ('static/om-browser.js', 'pages/renovation/browser.html'):
            page = (UI / rel).read_text()
            for gone in ('clip-text', 'clip-toggle', 'clip-panel', 'clip-send'):
                self.assertNotIn(gone, page, rel)

    def test_a_copy_is_not_written_without_control_or_focus_and_a_refusal_is_quiet(self):
        for scenario in ('copy-no-control', 'copy-unfocused'):
            with self.subTest(scenario):
                self.assertNotIn('device-write', [e[0] for e in self.run_page(scenario)])
        log = self.run_page('copy-refused')                   # run_full asserts the page threw nothing
        self.assertIn(('device-write', 'from the desktop'), log)
        self.assertIn(('panel', ''), log)                     # nothing keeps it after the refusal either
        self.assertEqual([e for e in log if e[0] in ('key', 'paste-from')], [])   # and nothing reaches the desktop

    def test_ctrl_v_gives_the_desktop_the_device_text_then_presses_v(self):
        log = self.run_page('paste-ctrl')
        self.assertIn(('stopped', 'keydown'), log)               # noVNC never sends this V
        self.assertNotIn(('prevented', 'keydown'), log)          # the browser goes on to its paste event
        self.assertIn(('prevented', 'paste'), log)
        sent = log.index(('paste-from', 'from the device'))
        self.assertEqual(log[sent + 1:sent + 3], [('key', 118, True), ('key', 118, False)], log)
        self.assertEqual([e for e in log if e[0] == 'key' and e[1] == 65507], [('key', 65507, True)],
                         'the Ctrl noVNC holds stays as it is')
        self.assertIn(('stopped', 'keyup'), log)                 # nor its release
        self.assertEqual(log.count(('key', 118, True)), 1, 'one paste, not a second one after the wait')

    def test_without_a_paste_event_the_desktop_pastes_its_own_clipboard(self):
        log = self.run_page('paste-ctrl-no-event')
        self.assertNotIn('paste-from', [e[0] for e in log])
        self.assertEqual([e for e in log if e[0] == 'key' and e[1] == 118], [('key', 118, True), ('key', 118, False)])

    def test_shift_insert_and_the_touch_keyboard_paste_with_ctrl_v(self):
        for scenario in ('paste-shift-insert', 'paste-touch'):
            with self.subTest(scenario):
                log = self.run_page(scenario)
                if scenario == 'paste-shift-insert':        # taken from noVNC, so the browser's paste comes
                    self.assertIn(('stopped', 'keydown'), log)
                sent = log.index(('paste-from', 'from the device'))
                self.assertEqual(log[sent + 1:sent + 5], [('key', 65507, True), ('key', 118, True), ('key', 118, False),
                                                          ('key', 65507, False)], log)

    def test_a_macs_cmd_v_releases_alt_around_ctrl_v_and_presses_it_again(self):
        """noVNC sends a Mac's Cmd as Alt_L; Ctrl+Alt+V pastes nothing in Chromium (DELTA11A-2, VIEWER11)."""
        out = self.run_full('paste-mac')
        log = [tuple(e) for e in out['log']]
        self.assertIn(('stopped', 'keydown'), log)             # Cmd+V is taken from noVNC too
        # Released and pressed again by the scancode noVNC sent, not the keysym alone: Xvnc applies a Mac's Cmd by
        # its scancode, as Super, and Ctrl+V with Super down pastes nothing (DELTA12B-2).
        chord = [tuple(k) for k in out['sent']][1:]
        self.assertEqual(chord[0], (65513, 'MetaLeft', False), chord)
        self.assertEqual(chord[-1], (65513, 'MetaLeft', True), chord)
        sent = log.index(('paste-from', 'from the device'))
        self.assertEqual(log[sent + 1:sent + 7], [('key', 65513, False), ('key', 65507, True), ('key', 118, True),
                                                  ('key', 118, False), ('key', 65507, False), ('key', 65513, True)], log)

    def test_a_latched_toolbar_ctrl_is_neither_pressed_again_nor_released(self):
        log = self.run_page('paste-touch-latched')
        sent = log.index(('paste-from', 'from the device'))
        self.assertEqual(log[sent + 1:], [('key', 118, True), ('key', 118, False)], log)
        self.assertEqual(log.count(('key', 65507, True)), 1, 'the latch, once')
        self.assertNotIn(('key', 65507, False), log)

    def test_a_paste_ends_with_its_control_period(self):
        """DELTA11A-3: control ended and came back within the wait; the old paste must not run in the new period."""
        log = self.run_page('paste-control-cycle')
        self.assertNotIn(('key', 118, True), log)

    def test_a_paste_event_after_the_fallback_does_not_paste_twice(self):
        log = self.run_page('paste-late')
        self.assertEqual(log.count(('key', 118, True)), 1, log)
        self.assertIn(('paste-from', 'from the device'), log)       # the desktop's clipboard still gets the text
        self.assertGreater(log.index(('paste-from', 'from the device')), log.index(('key', 118, False)))

    def test_altgr_v_is_typed_not_taken_as_a_paste(self):
        """DELTA11B-4: Ctrl+Alt (AltGr) with V types a character; the page must leave it to noVNC."""
        log = self.run_page('paste-altgr')
        self.assertNotIn(('stopped', 'keydown'), log)
        self.assertNotIn('paste-from', [e[0] for e in log])
        self.assertNotIn(('key', 118, True), log)

    def gesture(self, scenario):
        """The log after the paste event that follows the key paste, and the V presses in all of it."""
        log = self.run_page(scenario)
        after = log[log.index(('then',)) + 1:]
        return after, [e for e in log if e == ('key', 118, True)]

    def test_a_late_event_for_a_key_still_held_never_pastes_twice(self):
        """DELTA12A-1, VIEWER12-1: however late, while V is held its event only gives the desktop the text."""
        after, presses = self.gesture('gesture-very-late')
        self.assertEqual(len(presses), 1, after)
        self.assertIn(('paste-from', 'later text'), after)

    def test_once_the_key_is_up_a_paste_event_is_a_paste_of_its_own(self):
        """DELTA12A-1, VIEWER12-1: a menu paste after the key paste is not taken for the key's late answer."""
        for scenario in ('gesture-released', 'gesture-pointer', 'gesture-cmd-released', 'gesture-blur-focus'):
            with self.subTest(scenario):
                after, _ = self.gesture(scenario)
                sent = after.index(('paste-from', 'later text'))
                self.assertIn(('key', 118, True), after[sent + 1:], after)     # Ctrl+V, around what is held

    def test_an_event_for_a_paste_that_ended_with_its_period_connection_or_focus_is_dropped(self):
        """DELTA12A-1, VIEWER12-1: the old event must not paste on a new connection or in a new control period."""
        for scenario in ('gesture-control-cycle', 'gesture-reconnect', 'gesture-blur'):
            with self.subTest(scenario):
                after, presses = self.gesture(scenario)
                self.assertEqual(presses, [], after)
                self.assertNotIn('paste-from', [e[0] for e in after])
                self.assertIn(('prevented', 'paste'), after)        # nor does the browser paste it anywhere

    def test_a_lost_release_does_not_swallow_a_later_keys_release(self):
        """DELTA11A-1: a Mac may drop V's release while Cmd is held; the next V's release must reach noVNC."""
        log = self.run_page('paste-stale-latch')
        self.assertNotIn(('stopped', 'keyup'), log)

    def test_a_paste_into_a_drawer_field_stays_there_and_nothing_crosses_without_control(self):
        log = self.run_page('paste-drawer')
        self.assertNotIn(('prevented', 'paste'), log)
        self.assertNotIn('paste-from', [e[0] for e in log])
        log = self.run_page('paste-ctrl-no-control')
        self.assertNotIn(('stopped', 'keydown'), log)
        self.assertNotIn('paste-from', [e[0] for e in log])
        self.assertNotIn(('key', 118, True), log)


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class ViewerKeyTests(unittest.TestCase):
    """The viewer releases what it holds down on the desktop when it gives up control (CTL-7), and the page's keys go
    through the proxy's own rule (rfb.HeldKeys, DELTAB-7): once control ends the server forwards only the releases of
    keys this viewer pressed under control, so a latched Ctrl must not stay down for the agents."""

    def run_page(self, scenario):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            for rel, text in VIEWER_STUBS.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(text)
            (root / 'static/viewer.js').write_text((UI / 'static' / 'viewer.js').read_text())
            p = subprocess.run(['node', str(root / 'run.mjs'), scenario], capture_output=True, text=True, timeout=60,
                               cwd=d, env={'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d})
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        out = json.loads(p.stdout.strip().splitlines()[-1])
        # Return/reconnect now reads status. Keep the key/release/POST trace and its exact
        # timestamps paired; the safety assertions below still require every release before Resume.
        trace = []
        for entry, at in zip(out['log'], out['times']):
            if entry[:2] == ['api', 'GET']:
                self.assertIn(entry[2], ('/api/status', '/api/auth/waits'))
            else:
                trace.append((tuple(entry), at))
        return [e for e, _ in trace], [at for _, at in trace]

    @staticmethod
    def desktop(log):
        """The keys still down on the desktop after the page's keys went through the proxy: control is the owner's
        until the server ends it, which the page learns only afterwards (or causes, with Resume)."""
        held, allowed, down = rfb.HeldKeys(), True, set()
        for entry in log:
            if entry[0] == 'server-control':
                allowed = entry[1]
            elif entry[0] == 'key' and held.admit(key_event(1 if entry[2] else 0, entry[1]), allowed):
                (down.add if entry[2] else down.discard)(entry[1])
        return down

    def test_held_keys_go_up_before_the_page_resumes_agents(self):
        log, times = self.run_page('resume')
        self.assertEqual(log[:2], [('key', 65507, True), ('key', 97, True)])
        resume = log.index(('api', 'POST', '/api/control/resume'))
        self.assertEqual(sorted(log[2:resume]), [('key', 97, False), ('key', 65507, False)], log)
        self.assertNotIn('dropped', [e[0] for e in log], log)
        self.assertEqual(self.desktop(log), set(), log)

    def test_the_page_waits_for_the_releases_before_it_asks_to_resume(self):
        """DELTAB-15: the releases travel on the desktop's WebSocket and the resume on its own request, so the page
        waits RELEASE_SETTLE_MS between them."""
        settle = int(re.search(r'const RELEASE_SETTLE_MS = (\d+);', (UI / 'static/viewer.js').read_text()).group(1))
        self.assertGreaterEqual(settle, 100)
        log, times = self.run_page('resume')
        resume = log.index(('api', 'POST', '/api/control/resume'))
        last_release = max(i for i, e in enumerate(log[:resume]) if e[0] == 'key' and e[2] is False)
        self.assertGreaterEqual(times[resume] - times[last_release], settle - 5, log)

    def test_held_keys_go_up_when_control_ends_elsewhere_before_the_page_turns_view_only(self):
        log, times = self.run_page('ended')
        ended = log.index(('server-control', False))
        self.assertEqual(sorted(log[ended + 1:]), [('key', 97, False), ('key', 65507, False)], log)
        self.assertEqual(self.desktop(log), set(), 'the proxy dropped a release: a key stays down for the agents')



PANEL_SCENARIOS = {
    'quick-fill': """
import { $, calls, click, done, find, sleep, text } from './dom.mjs';
const demo = { ...TREE.accounts[0], label: 'Demo', origins: ['https://example.test'] };
let refusal = 'agent_in_control';
globalThis.__answer = async call => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: { ...TREE, accounts: [demo] } };
  if (call.path === '/api/fill/tabs') return { ok: true, tabs: [{ tab: 'T1', origin: 'https://example.test', active: true }] };
  if (call.path === '/api/fill/accounts') return { ok: true, tab: 'T1', epoch: 7, document: 'L1',
    accounts: [{ account_id: demo.id }], login_origins: ['https://example.test'] };
  if (call.path === '/api/fill') return refusal ? { ok: false, code: refusal }
    : { ok: true, result: { filled: ['username', 'password'] } };
  return { ok: true };
};
const { startPasswords } = await import('./static/om-passwords.js');
const drawer = await startPasswords($('passwords-drawer'), { embedded: true });
await drawer.resume(); await sleep(20);
const fill = () => click(find('Fill Demo into the tab', $('pw-quick')));
await fill(); const refused = text($('pw-status'));
refusal = ''; await fill(); const filled = text($('pw-status'));
refusal = 'control_changed'; await fill(); const changed = text($('pw-status'));
refusal = ''; await fill();
done({ refused, filled, changed, id: demo.id });
""",
    'offer-actions': """
import { $, click, done, find, sleep } from './dom.mjs';
const demo = TREE.accounts[0];
globalThis.__answer = async call => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: TREE };
  if (call.path === '/api/pm/offers') return { ok: true, offers: [{
    offer_id: 'O1', frame_origin: 'https://example.test', username: 'demo', state: 'open',
    update: [{ account_id: demo.id, label: 'Demo', password_version: 3 }],
    create: { path: '/web/example-test/demo/', label: 'example.test (demo)' },
  }] };
  return { ok: true, result: { outcome: 'updated' } };
};
await import('./static/om-passwords.js'); await sleep(30);
await click(find('Update Demo', $('offers-list')));
await click(find('Save as new account', $('offers-list')));
await click(find('Dismiss', $('offers-list')));
done({ id: demo.id });
""",
    'certificate-warnings': """
import { $, click, done, find, sleep, text } from './dom.mjs';
const [one, two] = TREE.accounts;
let stage = 'accepted';
globalThis.__answer = async call => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: TREE };
  if (call.path === '/api/pm/cert/tabs') return { ok: true, tabs: [
    { tab: 'TAB1', host: '192.168.99.20', private: true, sha256: 'a'.repeat(64),
      accounts: [{ ...one, label: 'NAS' }, { ...two, label: 'NAS backup' }] },
    { tab: 'TAB2', host: 'public.example', private: false, sha256: 'b'.repeat(64), accounts: [one] },
  ] };
  if (call.path === '/api/pm/cert/accept') return stage === 'refused' ? { ok: false, code: 'public_host' }
    : { ok: true, result: { host: '192.168.99.20', proceeded: stage === 'accepted',
        why: 'window_timeout', account: { label: 'NAS backup' } } };
  return { ok: true };
};
await import('./static/om-passwords.js'); await sleep(30);
const box = $('cert-tabs');
const shown = text(box);
const acceptNames = box.querySelectorAll('button').filter(button => text(button) === 'Accept this certificate');
const apply = () => click(find('Accept this certificate of 192.168.99.20', box));
const chooseBackup = async () => {
  await click(find('Account', box));
  await click(find('NAS backup — ' + two.username + ' (' + two.path + ')', box));
};
await chooseBackup();
await apply(); const outcome = text($('cert-outcome'));
stage = 'timeout';
await chooseBackup();
await apply(); const second = text($('cert-outcome'));
stage = 'refused';
await apply(); const refused = text($('cert-outcome'));
done({ shown, acceptsOffered: acceptNames.length, outcome, second, refused, one: one.id, two: two.id });
""",
    'certificate-revoke': """
import { $, calls, click, done, find, sleep, text } from './dom.mjs';
const account = TREE.accounts[0];
let revoked = false, empty = false;
const records = [
  { host: '192.168.99.20', sha256: 'a'.repeat(64), error: 'net::ERR_CERT_AUTHORITY_INVALID',
    accepted_at: '2026-10-16T05:00:00Z', accepted_by: { principal: 'owner_ui' } },
  { host: '192.168.99.20', sha256: 'b'.repeat(64), accepted_at: '2026-10-16T06:00:00Z',
    accepted_by: { principal: 'controller', on_behalf: 'orca_agent', label: 'nas task' } },
  { host: 'nas.lan', sha256: 'c'.repeat(64), accepted_at: '2026-10-16T07:00:00Z',
    accepted_by: { principal: 'hermes' } },
];
globalThis.__answer = async call => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: TREE };
  if (call.path === '/api/pm/cert/list') return { ok: true, accounts: empty ? [] : [{
    ...account, cert_exceptions: revoked ? records.slice(2) : records,
  }] };
  if (call.path === '/api/pm/cert/revoke') {
    revoked = true;
    return { ok: true, result: { removed: 2 } };
  }
  return { ok: true };
};
await import('./static/om-passwords.js'); await sleep(30);
const box = $('certificates-list');
await click(document.querySelector('[data-pw-tab="certs"]'));
const shown = text(box);
const names = box.querySelectorAll('[aria-label]').map(node => node.getAttribute('aria-label'));
await click(find('Revoke the certificate exceptions for 192.168.99.20', box));
const after = text($('cert-outcome'));
const rereads = calls.filter(call => call.path === '/api/pm/cert/list').length;
empty = true;
await click($('certificates-open'));
done({ shown, names, after, rereads, empty: text(box), id: account.id });
""",
    'offer-feedback': """
import { $, click, done, find, sleep, text } from './dom.mjs';
let version = 3, listed = true;
globalThis.__answer = async call => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: TREE };
  if (call.path === '/api/pm/offers') return { ok: true, offers: listed ? [{
    offer_id: 'O1', frame_origin: 'https://example.test', username: 'demo', state: 'open',
    update: [{ account_id: TREE.accounts[0].id, label: 'Demo', password_version: version }],
    create: { path: '/web/example-test/demo/', label: 'example.test (demo)' },
  }] : [] };
  if (call.path === '/api/pm/offers/save') {
    if (version === 3) { version = 4; return { ok: false, code: 'conflict' }; }
    listed = false;
    return { ok: true, result: { outcome: 'updated' } };
  }
  return { ok: true };
};
await import('./static/om-passwords.js'); await sleep(30);
const box = $('offers-list');
const update = () => click(find('Update Demo', box));
await update();
const conflict = text(box);
globalThis.__socket.push({ type: 'offer' }); await sleep(20);
const redrawn = text(box);
await update();
const saved = text(box);
const now = Date.now;
Date.now = () => now() + 61000;
globalThis.__socket.push({ type: 'offer' }); await sleep(20);
done({ conflict, redrawn, saved, later: text(box) });
""",
}


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class PanelTests(unittest.TestCase):
    """Run the current Browser drawer and Passwords actions with the established page DOM fixture."""

    def run_panel(self, script, page='renovation/passwords.html'):
        from test_browser_ui_layout import PageScriptTests, SCENARIOS

        with patch.dict(SCENARIOS, PANEL_SCENARIOS):
            return PageScriptTests.run_page(self, script, page)

    def test_the_panel_sends_ids_epochs_documents_and_versions_never_a_value(self):
        quick = self.run_panel('quick-fill', 'browser-drawer')
        offers = self.run_panel('offer-actions')
        self.assertIn('Take control', quick['refused'])
        self.assertIn('Filled the username and password of Demo', quick['filled'])
        self.assertIn('Control changed', quick['changed'])
        calls = quick['calls'] + offers['calls']
        fills = [call['body'] for call in calls if call['path'] == '/api/fill']
        self.assertEqual(fills, [{'tab': 'T1', 'account_id': quick['id'], 'epoch': 7, 'document': 'L1'}] * 4)
        looks = [call['path'] for call in quick['calls'] if call['path'].startswith('/api/fill/') and not call['path'].endswith('tabs')]
        self.assertEqual(looks, ['/api/fill/accounts'] * 4, 'each attempt reads the current tab first')
        actions = [(call['path'], call['body']) for call in offers['calls'] if call['method'] == 'POST']
        self.assertEqual(actions, [
            ('/api/pm/offers/save', {'offer_id': 'O1', 'account': offers['id'], 'expected_version': 3}),
            ('/api/pm/offers/save', {'offer_id': 'O1', 'new': {'path': '/web/example-test/demo/',
                                                           'label': 'example.test (demo)'}}),
            ('/api/pm/offers/dismiss', {'offer_id': 'O1'}),
        ])
        for call in calls:
            body = call['body'] or {}
            self.assertFalse({'value', 'password', 'value_b64'} & set(body), call['path'])

    def test_a_certificate_warning_on_a_private_host_offers_accept_for_one_account_and_a_public_one_nothing(self):
        out = self.run_panel('certificate-warnings')
        calls = [call['body'] for call in out['calls'] if call['path'] == '/api/pm/cert/accept']
        self.assertEqual(calls[:2], [{'tab': 'TAB1', 'account': out['two']}] * 2)
        self.assertEqual(calls[2], {'tab': 'TAB1', 'account': out['one']}, 'redraw selects the first eligible account')
        self.assertEqual(out['acceptsOffered'], 1)
        for phrase in ('192.168.99.20', 'Public host', 'never accepts an exception', 'aaaaaaaa…aaaaaaaa'):
            self.assertIn(phrase, out['shown'])
        self.assertIn('the page is open', out['outcome'])
        self.assertIn('Accepted for NAS backup, but the page did not open (window_timeout)', out['second'])
        self.assertIn('never accepts a certificate exception for a public host', out['refused'])

    def test_an_accounts_exceptions_are_listed_by_host_with_revoke_and_no_value(self):
        out = self.run_panel('certificate-revoke')
        calls = [call['body'] for call in out['calls'] if call['path'] == '/api/pm/cert/revoke']
        self.assertEqual(calls, [{'account': out['id'], 'host': '192.168.99.20'}])
        self.assertEqual(out['rereads'], 2)
        for phrase in ('192.168.99.20', 'nas.lan', 'aaaaaaaa…aaaaaaaa', 'net::ERR_CERT_AUTHORITY_INVALID',
                       'OM Browser for an Orca agent (nas task)', 'accepted by Hermes', 'every port and scheme'):
            self.assertIn(phrase, out['shown'])
        self.assertIn('Revoke the certificate exceptions for nas.lan', out['names'])
        self.assertIn('Revoked 2 exceptions for 192.168.99.20', out['after'])
        self.assertIn('No certificate exceptions', out['empty'])

    def test_a_save_answer_stays_on_view_after_the_list_is_drawn_again(self):
        out = self.run_panel('offer-feedback')
        self.assertIn('password changed since this list was read', out['conflict'])
        self.assertIn('password changed since this list was read', out['redrawn'])
        versions = [call['body']['expected_version'] for call in out['calls'] if call['path'] == '/api/pm/offers/save']
        self.assertEqual(versions, [3, 4])
        self.assertIn('Updated Demo.', out['saved'])
        self.assertNotIn('password changed since', out['saved'])
        self.assertNotIn('Updated Demo.', out['later'])


# ---------- #334: a visible startup failure, a stale session, the client-error report ----------

class ClientErrorTests(Harness):
    """POST /api/client-error: the page's one bounded report of a startup error, behind the existing session, CSRF,
    Origin and Sec-Fetch-Site checks; a fixed schema; logged as `ui: client error ...`; rate-limited per session and
    globally."""

    GOOD = {'message': 'TypeError: x is not a function', 'file': '/static/0123abcd/app/viewer.js', 'line': 12,
            'column': 3}

    def lines(self):
        return [line for line in self.log.lines if line.startswith('ui: client error ')]

    async def test_a_valid_report_is_logged_once_and_answered(self):
        cookie, csrf = await self.session()
        status, _, doc = await self.api('POST', '/api/client-error', self.GOOD, cookie=cookie, csrf=csrf)
        self.assertEqual((status, doc), (200, {'ok': True}))
        self.assertEqual(self.lines(), ['ui: client error /static/0123abcd/app/viewer.js:12:3 TypeError: x is not a '
                                        'function'])

    async def test_anything_outside_the_fixed_schema_is_refused_and_not_logged(self):
        cookie, csrf = await self.session()
        bad = [dict(self.GOOD, extra=1), {k: v for k, v in self.GOOD.items() if k != 'line'}, dict(self.GOOD, message=5),
               dict(self.GOOD, message='x' * 301), dict(self.GOOD, file='/static/a.js?token=1'),
               dict(self.GOOD, file='/static/a.js#frag'), dict(self.GOOD, file='https://evil.example/a.js'),
               dict(self.GOOD, file='static/a.js'), dict(self.GOOD, file='/' + 'a' * 300), dict(self.GOOD, line=-1),
               dict(self.GOOD, line=10 ** 8), dict(self.GOOD, column=True), dict(self.GOOD, line='12'), [self.GOOD], 'x']
        for doc in bad:
            with self.subTest(doc=str(doc)[:60]):
                self.assertEqual((await self.api('POST', '/api/client-error', doc, cookie=cookie, csrf=csrf))[0], 400)
        status, _, _ = await self.call('POST', '/api/client-error', cookie=cookie, csrf=csrf, origin=ORIGIN,
                                       body=b'{"message": "' + b'x' * 2000 + b'"}', content_type='application/json')
        self.assertIn(status, (400, 413), 'a body over the limit')
        self.assertEqual(self.lines(), [])

    async def test_it_needs_the_session_the_csrf_token_and_the_origin(self):
        cookie, csrf = await self.session()
        body = json.dumps(self.GOOD).encode()
        for kw in ({'csrf': csrf, 'origin': ORIGIN}, {'cookie': cookie, 'origin': ORIGIN},
                   {'cookie': cookie, 'csrf': csrf, 'origin': 'https://evil.example'}, {'cookie': cookie, 'csrf': csrf},
                   {'cookie': cookie, 'csrf': csrf, 'origin': ORIGIN, 'headers': [('Sec-Fetch-Site', 'cross-site')]}):
            with self.subTest(kw=sorted(kw)):
                status, _, _ = await self.call('POST', '/api/client-error', body=body, content_type='application/json',
                                               **kw)
                self.assertEqual(status, 403)
        self.assertEqual((await self.call('GET', '/api/client-error', cookie=cookie, csrf=csrf))[0], 405)
        self.assertEqual(self.lines(), [])

    async def test_the_message_is_cleaned_and_never_carries_a_query_or_control_characters(self):
        cookie, csrf = await self.session()
        doc = dict(self.GOOD, message='failed https://a.example/p/q?token=' + SENTINEL + '#x\nnext\x1b[31m line')
        self.assertEqual((await self.api('POST', '/api/client-error', doc, cookie=cookie, csrf=csrf))[0], 200)
        [line] = self.lines()
        self.assertNotIn('token=', line)
        self.assertNotIn(SENTINEL, line)
        self.assertNotIn('\n', line)
        self.assertNotIn('\x1b', line)
        self.assertIn('https://a.example/p/q', line)

    async def test_a_relative_url_in_the_message_loses_its_query_and_fragment_too(self):
        # Review finding (review-sec-1 completion 2, R3): only scheme:// URLs were cleaned.
        cookie, csrf = await self.session()
        doc = dict(self.GOOD, message='failed /api/status?token=' + SENTINEL + '#frag and ./x.js?v=2 and ?a=b, what?')
        self.assertEqual((await self.api('POST', '/api/client-error', doc, cookie=cookie, csrf=csrf))[0], 200)
        [line] = self.lines()
        for gone in ('token=', SENTINEL, '#frag', 'v=2', 'a=b'):
            self.assertNotIn(gone, line)
        self.assertIn('failed /api/status and ./x.js and', line)
        self.assertTrue(line.endswith('what?'), 'a question mark that ends a word stays')

    async def test_five_a_minute_per_session_then_429_with_one_dropped_line(self):
        clock = [1000.0]
        with patch.object(server, 'CLOCK', lambda: clock[0]):
            cookie, csrf = await self.session()
            got = [(await self.api('POST', '/api/client-error', self.GOOD, cookie=cookie, csrf=csrf))[0] for _ in range(7)]
            self.assertEqual(got, [200] * 5 + [429, 429])
            self.assertEqual(len(self.lines()), 5)
            self.assertEqual(len([line for line in self.log.lines if line.startswith('ui: client errors dropped')]), 1)
            clock[0] += 61
            self.assertEqual((await self.api('POST', '/api/client-error', self.GOOD, cookie=cookie, csrf=csrf))[0], 200)

    async def test_thirty_a_minute_in_all(self):
        clock = [1000.0]
        with patch.object(server, 'CLOCK', lambda: clock[0]):
            got = []
            for _ in range(7):
                cookie, csrf = await self.session()
                got += [(await self.api('POST', '/api/client-error', self.GOOD, cookie=cookie, csrf=csrf))[0]
                        for _ in range(5)]
            self.assertEqual(got.count(200), 30)
            self.assertEqual(got[30:], [429] * 5)


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class BootScriptTests(unittest.TestCase):
    """Legacy boot.js and index.html are retired. Templates keep their script policy."""

    def test_legacy_boot_js_and_index_html_are_retired_and_templates_stay_csp_clean(self):
        self.assertFalse((UI / 'pages' / 'index.html').exists())
        self.assertFalse((UI / 'static' / 'boot.js').exists())
        for path in (UI / 'pages' / 'renovation').glob('*.html'):
            text = path.read_text()
            self.assertNotIn('app/boot.js', text, path.name)
            self.assertNotRegex(text, r'<script(?![^>]*\bsrc=)[^>]*>',
                                f'{path.name}: no inline script: the CSP stays script-src self')

    def test_unified_pages_load_their_own_adapters(self):
        main_cfg = dict(SETTINGS, names=[instances.UNIFIED_VIEWER_NAME])

        async def render(instance, cfg, origin, path, name):
            facade = FakeFacade(pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())))
            facade.om_first = AsyncMock(side_effect=AssertionError('a document requested the retired Home observation'))
            app = server.App(facade, cfg, instance=instance)
            writer = SimpleNamespace(write=Mock(), drain=AsyncMock())
            request = web.Request('GET', path, {}, b'')
            request.origin = origin
            await app.page(request, writer, dict(cfg, origin=origin), LOGIN, name)
            return writer.write.call_args.args[0].decode('utf-8')

        async def check():
            phone_html = await render(instances.MAIN, main_cfg, ui_settings.UNIFIED_MAIN_ORIGIN,
                                      '/phone/dev-phone', server.PHONE_PAGE)
            self.assertIn('app/om-phone.js"></script>', phone_html)
            self.assertIn('app/om-site.js"></script>', phone_html)
            browser_html = await render(instances.MAIN, main_cfg, ui_settings.UNIFIED_MAIN_ORIGIN, '/browser', server.BROWSER_PAGE)
            self.assertIn('app/om-browser.js"></script>', browser_html)
            dashboard = await render(instances.MAIN, main_cfg, ui_settings.UNIFIED_MAIN_ORIGIN, '/', server.DASHBOARD_PAGE)
            self.assertIn('app/om-site.js', dashboard)
            self.assertIn('app/om-dashboard.js', dashboard)
            self.assertNotIn('app/site-navigation.js', dashboard)
            agents = await render(instances.MAIN, main_cfg, ui_settings.UNIFIED_MAIN_ORIGIN, '/agents', server.AGENTS_PAGE)
            self.assertIn('app/om-site.js', agents)
            self.assertIn('app/om-page-agents.js', agents)
        asyncio.run(check())


#: viewer.js at startup with the existing stubs, a common.js stub that also records events()' state callback, banners and
#: api bodies, and a location and history that note replace and replaceState.
STARTUP_COMMON = VIEWER_STUBS['static/common.js'].replace(
    "export const banner = () => {};", "export const banner = (text) => globalThis.__note(['banner', text]);").replace(
    "export function events(cb) { globalThis.__events = doc => { globalThis.__status = doc; cb(doc); }; }",
    "export function events(cb, onState) { globalThis.__eventsState = onState; "
    "globalThis.__events = doc => { globalThis.__status = doc; cb(doc); }; }").replace(
    "export async function api(method, path) {\n  globalThis.__note(['api', method, path]);",
    "export async function api(method, path, body) {\n  globalThis.__note(['api', method, path, body === undefined ? null : body]);")
STARTUP_RUN = VIEWER_STUBS['run.mjs'].split("await import('./static/viewer.js');")[0].replace(
    "globalThis.location = { protocol: 'https:', host: 'dev.example.ts.net' };",
    "globalThis.location = { protocol: 'https:', host: 'dev.example.ts.net', origin: 'https://dev.example.ts.net', "
    "pathname: '/', search: '', hash: process.argv[3] || '', replace(u) { globalThis.__note(['replace', u]); }, "
    "reload() { globalThis.__note(['reload']); } };\n"
    "globalThis.history = { replaceState(s, t, u) { globalThis.__note(['replaceState', u]); } };\n"
    "globalThis.setInterval = () => 1;") + r"""
const scenario = process.argv[2];
globalThis.__api = async (method, path) => {
  if (method === 'GET' && path === '/api/status' && scenario.startsWith('stale')) {
    const e = new Error('forbidden'); e.code = 'forbidden'; e.status = 403; throw e;
  }
  return { owner_has_control: false, status: { control: { mode: 'agents' } } };
};
let failed = null;
try { await import('./static/viewer.js'); } catch (e) { failed = String(e && e.message); }
const settle = () => new Promise((r) => setTimeout(r, 300));
await settle();
if (scenario === 'stale-vnc' || scenario === 'stale-vnc-twice') {
  globalThis.__note(['mark']);
  globalThis.__rfb._listeners.disconnect({ detail: { clean: false } });   // closed without ever opening
  await settle();
  if (scenario === 'stale-vnc-twice') { globalThis.__rfb?._listeners?.disconnect?.({ detail: { clean: false } }); await settle(); }
} else if (scenario === 'stale-events') {
  globalThis.__note(['mark']);
  globalThis.__eventsState(false, false);                                  // /ws/events closed without ever opening
  await settle();
} else if (scenario === 'open-then-fail') {
  globalThis.__rfb._listeners.connect();
  await settle();
  globalThis.__note(['mark']);
  globalThis.__rfb._listeners.disconnect({ detail: { clean: false } });   // it had opened: today's backoff only
  await settle();
}
const msg = document.getElementById('screen-msg');
console.log(JSON.stringify({ failed, log: globalThis.__log, rfb: !!globalThis.__rfb, events: typeof globalThis.__events,
  screen: msg.textContent, screenHidden: msg.hidden, drawer: document.getElementById('drawer-layer').hidden }));
"""


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class ViewerStartupTests(unittest.TestCase):
    """viewer.js starts the desktop and the status stream first; a failing optional setup is reported and shown but
    stops nothing; a /ws socket that never opened probes the session once, and a 403 there reloads once with the exact
    #om-reauth marker, or (on a marked page) shows 'Session expired - Reload' without reloading again."""

    def run_viewer(self, scenario, hash_='', stubs=None):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            files = dict(VIEWER_STUBS)
            files.update({'static/common.js': STARTUP_COMMON, 'run.mjs': STARTUP_RUN})
            files.update(stubs or {})
            for rel, text in files.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(text)
            (root / 'static/viewer.js').write_text((UI / 'static' / 'viewer.js').read_text())
            p = subprocess.run(['node', str(root / 'run.mjs'), scenario, hash_], capture_output=True, text=True,
                               timeout=60, cwd=d, env={'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d})
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        out = json.loads(p.stdout.strip().splitlines()[-1])
        out['log'] = [tuple(e) if not isinstance(e[-1], dict) else tuple(e[:-1]) + (json.dumps(e[-1], sort_keys=True),)
                      for e in out['log']]
        return out

    def test_standalone_phone_button_uses_document_navigation_for_every_source(self):
        fixture = STARTUP_RUN.replace(
            "const scenario = process.argv[2];",
            """const scenario = process.argv[2];
location.pathname = '/browser';
location.assign = path => globalThis.__note(['document', path]);
history.pushState = (_, __, path) => globalThis.__note(['history', path]);
window.location = location;
window.history = history;
const querySelector = document.querySelector;
document.querySelector = selector => selector === 'meta[name="om-self-viewer"]' && scenario === 'fold'
    ? { content: '/phone /phone/device' } : querySelector(selector);
""", 1).replace(
            "const settle = ", "listeners.get('phone-open:click')();\nconst settle = ", 1)
        for source, expected in (('fold', ('document', '/phone')), ('computer', ('document', '/phone'))):
            with self.subTest(source=source):
                out = self.run_viewer(source, stubs={'run.mjs': fixture})
                self.assertIsNone(out['failed'])
                self.assertEqual([entry for entry in out['log'] if entry[0] in ('document', 'history')], [expected])

    def test_an_optional_module_that_throws_does_not_stop_the_desktop_or_the_events(self):
        for module, stub in (('panel', "export function startPanel() { throw new Error('panel broke'); }\n"),
                             ('shell', "export function startShell() { throw new Error('shell broke'); }\n"),
                             ('panel', "export function startPanel() { throw Object.create(null); }\n")):
            with self.subTest(module=module):
                out = self.run_viewer('throw', stubs={'static/' + module + '.js': stub})
                self.assertIsNone(out['failed'])
                self.assertTrue(out['rfb'], 'connect() ran')
                self.assertEqual(out['events'], 'function', 'events() ran')
                banners = [e[1] for e in out['log'] if e[0] == 'banner' and e[1]]
                word = 'an unknown error' if 'create(null)' in stub else module + ' broke'
                self.assertTrue(any(word in b and 'failed to start' in b for b in banners), banners)
                reports = [e for e in out['log'] if e[:3] == ('api', 'POST', '/api/client-error')]
                self.assertEqual(len(reports), 1)
                self.assertEqual(sorted(json.loads(reports[0][3])), ['column', 'file', 'line', 'message'])

    def test_both_connections_start_before_any_optional_part(self):
        """Review finding (review-sec-1 completion R2): the desktop (RFB) and events() start before the panel, the
        shell and presence are even started, not merely with those guarded."""
        rfb = VIEWER_STUBS['novnc/core/rfb.js'].replace(
            'constructor(screen) {', "constructor(screen) { globalThis.__note(['start', 'desktop']);", 1)
        common = STARTUP_COMMON.replace('export function events(cb, onState) {',
                                        "export function events(cb, onState) { globalThis.__note(['start', 'events']);", 1)
        presence = VIEWER_STUBS['static/presence.js'].replace(
            'export function startPresence(connected) {',
            "export function startPresence(connected) { globalThis.__note(['start', 'presence']);", 1)
        out = self.run_viewer('plain', stubs={
            'novnc/core/rfb.js': rfb, 'static/common.js': common, 'static/presence.js': presence,
            'static/panel.js': "export function startPanel() { globalThis.__note(['start', 'panel']); "
                               "return { control() {}, event() {} }; }\n",
            'static/shell.js': "export function startShell() { globalThis.__note(['start', 'shell']); "
                               "return { update() {}, connection() {} }; }\n"})
        starts = [e[1] for e in out['log'] if e[0] == 'start']
        self.assertEqual(sorted(starts), ['desktop', 'events', 'panel', 'presence', 'shell'], starts)
        self.assertEqual(set(starts[:2]), {'desktop', 'events'}, 'both connections first: ' + str(starts))

    def test_an_unmarked_page_reloads_once_with_the_marker_on_a_403(self):
        for scenario in ('stale-vnc', 'stale-events', 'stale-vnc-twice'):
            with self.subTest(scenario=scenario):
                out = self.run_viewer(scenario)
                after = out['log'][out['log'].index(('mark',)):]
                self.assertEqual(after.count(('api', 'GET', '/api/status', None)), 1, 'one probe for the failed attempt')
                self.assertEqual([e for e in out['log'] if e[0] in ('replace', 'reload')], [('replace', '/#om-reauth')])

    def test_a_marked_page_on_a_403_shows_session_expired_and_never_reloads(self):
        out = self.run_viewer('stale-vnc', '#om-reauth')
        self.assertIn(('replaceState', '/'), out['log'], 'the marker is removed at once')
        self.assertEqual([e for e in out['log'] if e[0] in ('replace', 'reload')], [])
        self.assertEqual((out['screen'], out['screenHidden']), ('Session expired - Reload', False))

    def test_a_socket_that_had_opened_keeps_todays_backoff_and_probes_nothing(self):
        out = self.run_viewer('open-then-fail')
        self.assertNotIn(('api', 'GET', '/api/status', None), out['log'][out['log'].index(('mark',)):], 'no probe')
        self.assertEqual([e for e in out['log'] if e[0] in ('replace', 'reload')], [])
        self.assertEqual(out['screen'], 'The desktop is not reachable. Retrying…')

    def test_only_the_exact_marker_is_special(self):
        for other in ('#om-reauth-x', '#om-reauth#waits', '#OM-REAUTH', '#waits'):
            with self.subTest(fragment=other):
                self.assertEqual([e for e in self.run_viewer('plain', other)['log']
                                  if e[0] in ('replace', 'replaceState')], [])


VIEW_MODE_RUN = STARTUP_RUN.split('const settle = ')[0].replace(
    "let failed = null;",
    "document.getElementById('scale-label').textContent = process.argv[4] || '';\nlet failed = null;", 1) + r"""
const settle = () => new Promise((r) => setTimeout(r, 300));
await settle();
const states = [];
const record = (step) => states.push({ step, scale: globalThis.__rfb.scaleViewport, clip: globalThis.__rfb.clipViewport,
  drag: globalThis.__rfb.dragViewport, viewOnly: globalThis.__rfb.viewOnly,
  label: document.getElementById('scale-label').textContent });
const owner = (has) => globalThis.__events({ owner_has_control: has, status: { control: { mode: has ? 'owner' : 'agents' } } });
record('start');
for (const step of process.argv[2].split(',')) {
  if (step === 'take') owner(true);
  else if (step === 'release') owner(false);
  else if (step === 'toggle') listeners.get('scale-toggle:click')();
  await settle();
  record(step);
}
console.log(JSON.stringify({ failed, states }));
"""


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class ViewerViewModeTests(unittest.TestCase):
    """#526 (reversing #305): both viewers open fitted, never larger than actual; the toggle offers 'Actual size' and flips
    both the mode and its label.
    One rule applies the view at connect, on the toggle and on every control change, and noVNC's dragViewport stays
    off in both modes: watching, a drag-held press would break the first-gesture replay, and with control input must
    reach the desktop. Panning a clipped desktop is not available yet (#344)."""

    def label(self):
        script = (UI / 'static' / 'om-browser.js').read_text()
        found = re.search(r"menuItem\('scale-toggle', 'zoom', '([^']+)', '', 'scale-label'\)", script)
        self.assertIsNotNone(found, 'om-browser.js has the scale toggle')
        return found.group(1)

    def run_steps(self, steps):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            files = dict(VIEWER_STUBS)
            files.update({'static/common.js': STARTUP_COMMON, 'run.mjs': VIEW_MODE_RUN})
            for rel, text in files.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(text)
            (root / 'static/viewer.js').write_text((UI / 'static' / 'viewer.js').read_text())
            p = subprocess.run(['node', str(root / 'run.mjs'), steps, '', self.label()], capture_output=True, text=True,
                               timeout=60, cwd=d, env={'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d})
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        out = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertIsNone(out['failed'])
        return {s['step'] + str(i): s for i, s in enumerate(out['states'])}, out['states']

    def test_the_viewer_starts_fitted_and_the_button_offers_actual_size(self):
        self.assertEqual(self.label(), 'Actual size')
        _, states = self.run_steps('noop')
        start = states[0]
        self.assertEqual((start['scale'], start['clip']), (True, False), 'fitted: scaled, not clipped')
        self.assertEqual(start['label'], 'Actual size')

    def test_one_toggle_flips_the_mode_and_the_label_and_a_second_flips_them_back(self):
        _, states = self.run_steps('toggle,toggle')
        self.assertEqual([(s['scale'], s['clip'], s['label']) for s in states],
                         [(True, False, 'Actual size'), (False, True, 'Fit to screen'), (True, False, 'Actual size')])

    def test_drag_is_never_on_at_connect_or_on_control_changes_in_the_fitted_start(self):
        _, states = self.run_steps('take,release,take,release')
        self.assertEqual([(s['step'], s['scale'], s['viewOnly'], s['drag']) for s in states],
                         [('start', True, True, False), ('take', True, False, False), ('release', True, True, False),
                          ('take', True, False, False), ('release', True, True, False)])

    def test_drag_is_never_on_in_either_mode_across_toggles_and_control_changes(self):
        _, states = self.run_steps('toggle,take,release,toggle,take,toggle,release,toggle')
        self.assertEqual([(s['step'], s['scale'], s['clip'], s['drag']) for s in states],
                         [('start', True, False, False), ('toggle', False, True, False), ('take', False, True, False),
                          ('release', False, True, False), ('toggle', True, False, False), ('take', True, False, False),
                          ('toggle', False, True, False), ('release', False, True, False),
                          ('toggle', True, False, False)])

    def test_both_instances_serve_the_same_viewer_and_the_same_starting_label(self):
        assets = server.Assets()
        for inst, page_name, adapter in (
                (instances.MAIN, server.BROWSER_PAGE, 'om-browser.js'),):
            with self.subTest(instance=inst.name):
                text = assets.page(page_name, 'csrf', 'login', instance=inst).decode()
                self.assertIn(f'<script type="module" src="{assets.prefix}app/{adapter}"></script>', text)
                adapter_src = (UI / 'static' / adapter).read_text()
                self.assertIn("import('./viewer.js')", adapter_src)
                self.assertIn('Actual size', adapter_src)
        self.assertEqual(assets.static(assets.prefix + 'app/viewer.js')[0], (UI / 'static' / 'viewer.js').read_bytes())


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class AllowRetryUiTests(unittest.TestCase):
    """#590 R7.4: the owner's Passwords history row offers one Allow one retry action via /api/pm/write."""

    def test_failed_history_row_offers_allow_one_retry_and_updates_state(self):
        from test_browser_ui_layout import ADAPTER_SCRIPTS, DOM, SCRIPTS, account as layout_account, tree_of

        failed_at = '2026-10-16T05:00:00Z'
        failure_id = 'f000000000000001a'
        acct = layout_account(1)
        acct['history'] = [
            {'id': ENTRY_OLD, 'source': 'import', 'added_at': '2026-10-15T05:00:00Z',
             'last_login': {'at': failed_at, 'outcome': 'failure'},
             'login_retry': {'failed_at': failed_at, 'id': failure_id, 'state': 'none'}},
            {'id': ENTRY_NEW, 'source': 'import', 'added_at': '2026-10-15T06:00:00Z',
             'last_login': {'at': failed_at, 'outcome': 'success'}},
            {'id': 'e000000000000003c', 'source': 'import', 'added_at': '2026-10-15T07:00:00Z',
             'last_login': {'at': failed_at, 'outcome': 'failure'}},
        ]
        acct['default'] = ENTRY_OLD
        dev = layout_account(2)
        dev['history'] = [{'id': 'e000000000000004d', 'last_login': {'at': failed_at, 'outcome': 'failure'}}]
        script = r"""import { $, click, done, find, sleep } from './dom.mjs';
const base = JSON.parse(process.argv[2]);
const dev = JSON.parse(process.argv[3]);
let stage = 0;
let devAllowed = false;
const writes = [];
const snap = () => {
  const copy = structuredClone(base);
  const devCopy = structuredClone(dev);
  if (stage === 1) copy.history[0].login_retry.state = 'allowed';
  if (stage === 2) copy.history[0].login_retry.state = 'consumed';
  if (devAllowed) devCopy.history[0].login_retry = { failed_at: devCopy.history[0].last_login.at, state: 'allowed' };
  return { source: { generation: 10 + stage }, fetched_at: '2026-10-16T06:00:00Z', partial_reasons: [],
           unresolved_writes: [], accounts: [copy], dev_login_failures: [devCopy],
           proposals: [], backup: { pending_changes: 0 } };
};
globalThis.__answer = (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: snap() };
  if (call.path === '/api/pm/write') { writes.push(call.body); if (call.body.entry === base.history[0].id) stage = 1;
    if (call.body.account === dev.id) devAllowed = true;
    return { ok: true, result: { action: 'allow_retry', verified: true, changed: true, retry_state: 'allowed' } }; }
  if (call.path === '/api/pm/audit') return { ok: true, entries: [] };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 0 };
  if (call.path === '/api/auth/waits') return { ok: true, waits: [] };
  if (call.path === '/api/pm/cert/list') return { ok: true, accounts: [] };
  if (call.path === '/api/pm/offers') return { ok: true, offers: [] };
  if (call.path === '/api/pm/cert/tabs') return { ok: true, tabs: [] };
  return { ok: true };
};
await import('./static/om-passwords.js'); await sleep(30);
await click(find(base.label)); await sleep(20);
const retryButtons = (slot) => $(slot).querySelectorAll('button').filter((b) => b.textContent === 'Allow one retry');
const badges = (slot, text) => $(slot).querySelectorAll('.badge').map((n) => n.textContent).filter((t) => t === text);
const beforeCount = retryButtons('detail').length;
await click(retryButtons('detail')[1]); await sleep(20);
await click(retryButtons('detail')[0]); await sleep(30);
const afterAllowCount = retryButtons('detail').length;
const afterAllowBadges = badges('detail', 'One retry allowed');
stage = 2;
await click($('refresh')); await sleep(30);
const afterConsumedBadges = badges('detail', 'Retry used');
await click(retryButtons('notices')[0]); await sleep(30);
const devBadges = badges('notices', 'One retry allowed');
done({ beforeCount, afterAllowCount, afterAllowBadges, afterConsumedBadges, devBadges, writes });
"""
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            (root / 'static').mkdir()
            for name in (*SCRIPTS, *ADAPTER_SCRIPTS):
                (root / 'static' / name).write_text((UI / 'static' / name).read_text())
            (root / 'dom.mjs').write_text(DOM)
            (root / 'run.mjs').write_text(script)
            p = subprocess.run(['node', str(root / 'run.mjs'), json.dumps(acct), json.dumps(dev)],
                               capture_output=True, text=True,
                               timeout=60, cwd=d, env={'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d,
                                                       'OM_PAGE': json.dumps(tree_of('renovation/passwords.html'))})
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        out = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertEqual(out['beforeCount'], 2, 'only the two failed entries offer Allow one retry')
        self.assertEqual(out['afterAllowCount'], 1, 'allowed entry drops its Allow one retry button')
        self.assertEqual(out['afterAllowBadges'], ['One retry allowed'])
        self.assertEqual(out['afterConsumedBadges'], ['Retry used'])
        self.assertEqual(out['devBadges'], ['One retry allowed'])
        self.assertEqual(out['writes'], [
            {'action': 'allow_retry', 'account': acct['id'], 'entry': 'e000000000000003c', 'failed_at': failed_at},
            {'action': 'allow_retry', 'account': acct['id'], 'entry': ENTRY_OLD, 'failed_at': failed_at,
             'failure_id': failure_id},
            {'action': 'allow_retry', 'account': dev['id'], 'entry': dev['history'][0]['id'], 'failed_at': failed_at},
        ])


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class MainBrowserUnchangedTests(unittest.TestCase):
    def test_main_browser_page_is_unchanged_for_vnc_presence_zoom_and_takeover(self):
        """Pin /browser on main: template assets plus VNC connect, presence, zoom, and take-over in viewer.js."""
        assets = server.Assets()
        browser_html = assets.page(server.BROWSER_PAGE, 'csrf-token', LOGIN, instance=instances.MAIN).decode()
        self.assertIn('data-om-mount="browser"', browser_html)
        self.assertIn(f'<link rel="stylesheet" href="{assets.prefix}app/om-ui.css">', browser_html)
        self.assertIn(f'<script type="module" src="{assets.prefix}app/om-browser.js"></script>', browser_html)

        run_script = r"""
globalThis.setInterval = () => 1;
globalThis.requestAnimationFrame = (fn) => fn();
globalThis.__log = [];
globalThis.__note = (entry) => globalThis.__log.push(entry);
const listeners = new Map();
const makeClassList = () => {
  const s = new Set();
  return {
    add: (...a) => a.forEach((x) => s.add(x)),
    remove: (...a) => a.forEach((x) => s.delete(x)),
    toggle: (x, f) => { const on = f === undefined ? !s.has(x) : Boolean(f); if (on) s.add(x); else s.delete(x); return on; },
    contains: (x) => s.has(x),
  };
};
globalThis.__element = (name) => {
  const attrs = new Map();
  const node = {
    hidden: false, disabled: false, checked: false, textContent: '', value: '', className: '',
    dataset: {}, name, style: { setProperty() {}, removeProperty() {} }, classList: makeClassList(),
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    removeAttribute(k) { attrs.delete(k); },
    hasAttribute(k) { return attrs.has(k); },
    append() {}, prepend() {}, remove() {}, replaceChildren() {},
    focus() { document.activeElement = this; }, blur() { if (document.activeElement === this) document.activeElement = document.body; }, setSelectionRange() {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 800, height: 500, right: 800, bottom: 500 }),
    contains(n) { for (; n; n = n.parentNode) if (n === this) return true; return false; },
    closest() { return null; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    addEventListener(type, fn) {
      const key = name + ':' + type;
      const prev = listeners.get(key);
      listeners.set(key, prev ? (e) => { prev(e); if (!e?.stopped) fn(e); } : fn);
    },
    removeEventListener() {},
  };
  return node;
};
const elements = new Map();
const byId = (id) => { if (!elements.has(id)) elements.set(id, globalThis.__element(id)); return elements.get(id); };
const browserRoot = globalThis.__element('browser-root');
browserRoot.querySelector = (q) => (q === '[data-om-mount="browser"]' ? browserRoot : null);
byId('viewer-bar').dataset.viewerKit = '';
byId('phone-view').hidden = true;
const topbarStatus = globalThis.__element('utb-status');
byId('browser-topbar').querySelector = (q) => (q === '.utb-status' ? topbarStatus : null);
const body = byId('BODY');
globalThis.document = {
  title: '', fullscreenElement: null, visibilityState: 'visible', hasFocus: () => true, body,
  activeElement: body,
  getElementById: byId,
  createElement: (tag) => globalThis.__element(tag),
  addEventListener(type, fn) {
    const key = 'document:' + type;
    const prev = listeners.get(key);
    listeners.set(key, prev ? (e) => { prev(e); if (!e?.stopped) fn(e); } : fn);
  },
  querySelector: (q) => (q === '[data-om-mount="browser"]' ? browserRoot : null),
  querySelectorAll: () => [],
};
globalThis.window = {
  innerWidth: 1280, innerHeight: 800,
  CESite: { setStatus() {}, setStopped() {} },
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  addEventListener(type, fn) {
    const key = 'window:' + type;
    const prev = listeners.get(key);
    listeners.set(key, prev ? (e) => { prev(e); if (!e?.stopped) fn(e); } : fn);
  },
  removeEventListener() {},
  confirm: () => true,
};
globalThis.location = { protocol: 'https:', host: process.argv[2], origin: 'https://' + process.argv[2], pathname: '/browser', search: '', hash: '' };
globalThis.history = { replaceState() {}, pushState() {} };
globalThis.matchMedia = window.matchMedia;
globalThis.ResizeObserver = class { observe() {} disconnect() {} };
globalThis.__api = async (method, path) => {
  if (path === '/api/control/takeover') {
    const s = { owner_has_control: true, status: { control: { mode: 'owner' } } };
    globalThis.__status = s;
    return s;
  }
  if (path === '/api/control/hold') {
    const s = { owner_has_control: true, status: { control: { mode: 'owner', held: true } } };
    globalThis.__status = s;
    return s;
  }
  if (path === '/api/control/resume') {
    const s = { owner_has_control: false, status: { control: { mode: 'agents' } } };
    globalThis.__status = s;
    return s;
  }
  if (path === '/api/control/stop') {
    const s = { owner_has_control: false, status: { control: { mode: 'agents', stopped: true } } };
    globalThis.__status = s;
    return s;
  }
  return { owner_has_control: false, status: { control: { mode: 'agents' } } };
};

let failed = null;
try { await import('./static/viewer.js'); } catch (e) { failed = String(e && e.stack || e); }
const settle = () => new Promise((r) => setTimeout(r, 120));
await settle();

// 1. VNC connect
globalThis.__rfb._screenSize = () => ({ w: 800, h: 500 });
globalThis.__rfb._setClippingViewport = () => {};
globalThis.__rfb._display = {
  width: 1600, height: 1000, scale: 0.5,
  _viewportLoc: { x: 0, y: 0, w: 800, h: 500 },
  absX(x) { return x / this.scale; }, absY(y) { return y / this.scale; },
  resize() {}, autoscale() {}, viewportChangeSize() {}, viewportChangePos() {},
};
globalThis.__rfb._listeners.connect();
await settle();
const vncState = {
  url: globalThis.__rfbUrl,
  scaleViewport: globalThis.__rfb.scaleViewport,
  clipViewport: globalThis.__rfb.clipViewport,
  viewOnly: globalThis.__rfb.viewOnly,
  dragViewport: globalThis.__rfb.dragViewport,
};

// 2. Presence (started + idle cancel)
await listeners.get('idle-cancel:click')?.();
await settle();

// 3. Zoom (2-finger pinch on canvas -> #zoom-chip visible -> click #zoom-chip resets to 100%)
const screenEl = byId('screen');
screenEl.scrollLeft = 0; screenEl.scrollTop = 0;
const c = globalThis.__rfb._canvas;
const mkTouch = (x, y) => ({ clientX: x, clientY: y, target: c });
const fireWin = (type, touches) => listeners.get('window:' + type)?.({
  type, isTrusted: true, touches, timeStamp: Date.now(), preventDefault() {}, stopPropagation() {},
});
fireWin('touchstart', [mkTouch(200, 250), mkTouch(400, 250)]);
fireWin('touchmove', [mkTouch(100, 250), mkTouch(500, 250)]);
fireWin('touchend', []);
await settle();
const zoomed = { hidden: byId('zoom-chip').hidden, text: byId('zoom-chip').textContent };
await listeners.get('zoom-chip:click')?.();
await settle();
const zoomReset = { hidden: byId('zoom-chip').hidden, text: byId('zoom-chip').textContent };

// 4. Take-over (agent working -> overlay opens -> confirm), hold, resume, stop
globalThis.__events({
  owner_has_control: false,
  status: { control: { mode: 'agents', activity: { agent: 'worker-1', detail: 'Working' } } },
});
await settle();
const clickEv = () => ({ detail: 1, pointerType: 'mouse', preventDefault() {}, stopPropagation() {} });
byId('takeover-overlay').hidden = true;
await listeners.get('takeover:click')?.(clickEv());
const overlayOpened = !byId('takeover-overlay').hidden;
await listeners.get('takeover-confirm:click')?.(clickEv());
await settle();
const afterTakeover = { viewOnly: globalThis.__rfb.viewOnly, resumeHidden: byId('resume').hidden };
await listeners.get('hold:click')?.(clickEv());
await settle();
await listeners.get('resume:click')?.(clickEv());
await settle();
const afterResume = { viewOnly: globalThis.__rfb.viewOnly };
await listeners.get('stop:click')?.(clickEv());
await settle();

console.log(JSON.stringify({
  failed, vncState, zoomed, zoomReset, overlayOpened, afterTakeover, afterResume,
  presenceStarted: globalThis.__presenceStarted,
  presenceCancelIdle: globalThis.__presenceCancelIdle,
  apiCalls: globalThis.__log.filter((e) => e[0] === 'api'),
}));
"""
        rfb_stub = VIEWER_STUBS['novnc/core/rfb.js'].replace(
            'constructor(screen) {',
            'constructor(screen, url) { globalThis.__rfbUrl = url;', 1)
        presence_stub = VIEWER_STUBS['static/presence.js'].replace(
            'export function startPresence(connected) {',
            'export function startPresence(connected) { globalThis.__presenceStarted = true;', 1).replace(
            'cancelIdle: async () => ({})',
            'cancelIdle: async () => { globalThis.__presenceCancelIdle = (globalThis.__presenceCancelIdle || 0) + 1; return {}; }', 1)
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            files = dict(VIEWER_STUBS)
            files.update({
                'novnc/core/rfb.js': rfb_stub,
                'static/presence.js': presence_stub,
                'static/common.js': STARTUP_COMMON,
                'run.mjs': run_script,
            })
            for rel, text in files.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(text)
            (root / 'static/viewer.js').write_text((UI / 'static' / 'viewer.js').read_text())
            p = subprocess.run(['node', str(root / 'run.mjs'), om_core.VIEWER_NAME], capture_output=True, text=True,
                               timeout=60, cwd=d, env={'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d})
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        out = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertIsNone(out['failed'])
        self.assertEqual(out['vncState'], {
            'url': f'wss://{om_core.VIEWER_NAME}/ws/vnc',
            'scaleViewport': True, 'clipViewport': False, 'viewOnly': True, 'dragViewport': False,
        })
        self.assertTrue(out['presenceStarted'])
        self.assertEqual(out['presenceCancelIdle'], 1)
        self.assertFalse(out['zoomed']['hidden'], 'pinch zoom shows #zoom-chip on /browser')
        self.assertRegex(out['zoomed']['text'], r'^(?!100%)\d+%$')
        self.assertEqual(out['zoomReset']['text'], '100%', 'clicking #zoom-chip resets zoom to 100%')
        self.assertTrue(out['overlayOpened'])
        self.assertEqual(out['afterTakeover'], {'viewOnly': False, 'resumeHidden': False})
        self.assertEqual(out['afterResume'], {'viewOnly': True})
        posted = [(m, path) for _, m, path, _ in out['apiCalls'] if m == 'POST']
        self.assertEqual(posted, [
            ('POST', '/api/control/takeover'),
            ('POST', '/api/control/hold'),
            ('POST', '/api/control/resume'),
            ('POST', '/api/control/stop'),
        ])


if __name__ == '__main__':
    unittest.main()
