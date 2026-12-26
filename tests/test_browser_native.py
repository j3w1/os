"""The Password Manager's native-messaging host (ce_browser_native) and its extension (#137, R9 and R13).

Mocked: Chrome's framing on the host's stdin and stdout, the op and field allowlist (four ops; the ones that
carried or granted a value are refused here and never reach the controller), the size limits, forwarding to a
fake controller on a temporary socket, replies that never carry a value, the fixed error mapping, and stderr
that never carries a value. The extension's own node tests run here in parallel file processes,
each exposed as a separate unittest when node is installed.

Live (CE_LIVE_TESTS=1): Xvfb on a free display, /usr/lib/chromium/chromium with the extension
(--load-extension) and a scratch profile whose NativeMessagingHosts names the real host (or, run under OM Browser's
own policy in a mount namespace, a system-level manifest that names it; the extension's pages are then refused), a fake
controller and fixture sites on 127.0.0.1 and localhost: a login field gets no chooser and no account, code
running as the extension gets no value through the real host, a failed typed login and a successful one with a
redirect (offered, reported, then a note to save it in the viewer: no save button), a username-first login and
a login in a cross-site frame. Nothing of the owner's real browser or profile is touched; CE_LIVE_SCRATCH
names a folder to keep its files in.
"""
import base64
import contextlib
import fcntl
import hashlib
import html
import io
import json
import os
import pathlib
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path)
import http.server  # noqa: E402
import urllib.parse  # noqa: E402
from support import ROOT, node_test_points
from celive import requires_live
import ce_browser_native as N
from test_browser_engine_suite import node_file_suite, node_file_test, registered_node_files

HOST = ROOT / 'kit/bin/ce-browser-native'
EXTENSION = ROOT / 'kit/browser/extension'
TEMPLATE = ROOT / 'kit/templates/chromium-native-messaging-host.json'
EXTENSION_TEST_FILES = ('background.test.js', 'common.test.js', 'content.test.js', 'fields.test.js',
                        'manifest.test.js', 'native.test.js', 'offers.test.js')


def frame(obj=None, raw=None) -> bytes:
    data = raw if raw is not None else json.dumps(obj).encode()
    return struct.pack('<I', len(data)) + data


def unframe(data: bytes) -> list:
    out = []
    while data:
        n = struct.unpack('<I', data[:4])[0]
        out.append(json.loads(data[4:4 + n]))
        data = data[4 + n:]
    return out


def refusal(code, message=''):
    return {'ok': False, 'code': code, 'message': message}


class FakeController:
    """The controller's side of kit/browser/extension/PROTOCOL.md, as a test double: owner control, offers in memory
    (the owner saves them in the viewer, which save() stands for), and the rule that only a login reported as a
    success can be saved. It records every request; its own log lines carry op names only."""

    def __init__(self, path, accounts=()):
        self.path = str(path)
        self.accounts = {a['id']: dict(a) for a in accounts}
        self.epoch = 0
        self.owner_has_control = True
        self.offers = {}
        self.requests = []
        self.lines = []
        self.timeline = []
        self.hook = None
        self.lock = threading.Lock()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        self.sock.listen(16)
        self.sock.settimeout(0.2)
        self.running = True
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    @property
    def owner_has_control(self):
        return self._owner

    @owner_has_control.setter
    def owner_has_control(self, value):
        # Control changing is an epoch change, as in the controller.
        if value != getattr(self, '_owner', None):
            self.epoch += 1
        self._owner = value

    def close(self):
        self.running = False
        # Wake accept immediately; joining first paid its 200 ms polling timeout in every test.
        with contextlib.suppress(OSError):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as wake:
                wake.settimeout(0.2)
                wake.connect(self.path)
        self.thread.join(5)
        self.sock.close()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)

    def ops(self, op=None):
        with self.lock:
            return [r for r in self.requests if op is None or r.get('op') == op]

    def wait(self, predicate, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = [r for r in self.ops() if predicate(r)]
            if found:
                return found
            time.sleep(0.05)
        return []

    def _serve(self):
        while self.running:
            try:
                conn, _ = self.sock.accept()
            except (socket.timeout, OSError):
                continue
            with conn:
                conn.settimeout(5)
                data = b''
                try:
                    while not data.endswith(b'\n'):
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        data += chunk
                    req = json.loads(data)
                except (OSError, ValueError):
                    continue
                with self.lock:
                    self.requests.append(req)
                    self.lines.append('request ' + str(req.get('op')))
                reply = self.hook(req) if self.hook else None
                if reply is None:
                    reply = self.answer(req)
                if reply is ...:
                    continue                      # say nothing, close
                if isinstance(reply, bytes):
                    payload = reply
                else:
                    payload = (json.dumps(reply) + '\n').encode()
                with self.lock:
                    self.timeline.append((time.monotonic(), req.get('op'), reply.get('ok') if isinstance(reply, dict) else None,
                                          req.get('outcome')))
                with contextlib.suppress(OSError):
                    conn.sendall(payload)

    def answer(self, req):
        op = req.get('op')
        if req.get('v') != 1:
            return refusal('refused')
        if op == 'native.hello':
            return {'ok': True, 'controller_version': 'fake-1', 'owner_has_control': self.owner_has_control,
                    'epoch': self.epoch}
        if op == 'native.save_offer':
            if not self.owner_has_control:
                return refusal('agent_in_control')
            oid = secrets.token_hex(16)
            with self.lock:
                self.offers[oid] = {'frame_origin': req['frame_origin'], 'username': req['username'],
                                    'password': req['password'], 'outcome': None}
            return {'ok': True, 'offer_id': oid, 'expires_in': 300}
        if op == 'native.login_result':
            o = self.offers.get(req['offer_id'])
            if o is None:
                return refusal('no_offer')
            if o['outcome'] is None:
                o['outcome'] = req['outcome']
                if req['outcome'] != 'success':
                    o['password'] = None
            return {'ok': True}
        if op == 'native.dismiss':
            return {'ok': True} if self.offers.pop(req['offer_id'], None) else refusal('no_offer')
        return refusal('refused')

    def save(self, offer_id, account):
        """The owner's Update in the viewer's panel (the real one is the controller's, native.owner_confirm)."""
        with self.lock:
            o = self.offers.get(offer_id)
            if o is None or o['outcome'] != 'success' or o['password'] is None:
                return False
            self.accounts[account]['password'] = o['password']
            del self.offers[offer_id]
            return True


ORIGIN = 'https://login.example.test'
ACCOUNTS = [{'id': 'acct-1', 'label': 'Example', 'username': 'demo@example.test', 'origins': [ORIGIN],
             'password': 'Synthetic-Pass-71!', 'auth': 'password'},
            {'id': 'acct-2', 'label': 'Elsewhere', 'username': 'other', 'origins': ['https://other.example'],
             'password': 'Other-Synthetic-9', 'auth': 'password'}]
VALUES = ('Synthetic-Pass-71!', 'Other-Synthetic-9', 'Typed-Synthetic-5', 'demo@example.test')


class HostCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='cebn')
        self.sock = os.path.join(self.tmp, 'c.sock')
        self.controller = FakeController(self.sock, ACCOUNTS)

    def tearDown(self):
        self.controller.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def serve(self, data: bytes):
        """Run the host in process on `data` as stdin: (exit code, replies, stderr)."""
        with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            stdin.write(data)
            stdin.seek(0)
            code = N.serve(stdin.fileno(), stdout.fileno(), self.sock)
            stdout.seek(0)
            out = stdout.read()
        return code, unframe(out), err.getvalue()

    def one(self, msg):
        code, replies, err = self.serve(frame(msg))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(replies), 1)
        return replies[0]


class FramingTests(HostCase):
    def test_messages_are_answered_in_order_and_a_clean_end_exits_0(self):
        code, replies, _ = self.serve(frame({'id': 1, 'op': 'native.hello', 'extension_version': '1.0.0'})
                                      + frame({'id': 2, 'op': 'native.dismiss', 'offer_id': 'nope'}))
        self.assertEqual(code, 0)
        self.assertEqual([r['id'] for r in replies], [1, 2])
        self.assertEqual(replies[0], {'ok': True, 'controller_version': 'fake-1', 'owner_has_control': True, 'epoch': 1,
                                      'id': 1})
        self.assertEqual(replies[1]['code'], 'no_offer')

    def test_an_empty_stdin_exits_0_without_a_reply(self):
        self.assertEqual(self.serve(b'')[:2], (0, []))

    def test_a_broken_header_or_body_ends_the_host_with_1(self):
        for data in (b'\x05\x00', frame(raw=b'{"id":1}')[:-3]):
            with self.subTest(data=data[:6]):
                code, replies, err = self.serve(data)
                self.assertEqual((code, replies), (1, []))
                self.assertIn('stdin closed inside', err)

    def test_a_length_over_1_mib_stops_before_reading_it(self):
        code, replies, err = self.serve(struct.pack('<I', N.MAX_IN + 1) + b'{')
        self.assertEqual((code, replies), (1, []))
        self.assertIn('over the 1 MiB limit', err)
        self.assertEqual(self.controller.ops(), [])

    def test_exactly_1_mib_is_read_and_answered(self):
        msg = {'id': 4, 'op': 'native.hello', 'extension_version': '1.0.0', 'pad': ''}
        msg['pad'] = 'x' * (N.MAX_IN - len(json.dumps(msg).encode()))
        data = json.dumps(msg).encode()
        self.assertEqual(len(data), N.MAX_IN)
        code, replies, _ = self.serve(frame(raw=data) + frame({'id': 5, 'op': 'native.hello', 'extension_version': '1'}))
        self.assertEqual(code, 0)
        self.assertEqual([(r['id'], r['ok']) for r in replies], [(4, False), (5, True)])
        self.assertEqual(replies[0]['code'], 'refused')

    def test_a_zero_length_or_non_json_message_is_refused_and_the_host_goes_on(self):
        code, replies, _ = self.serve(frame(raw=b'') + frame(raw=b'\xff\xfe') + frame(raw=b'[1,2]') + frame(raw=b'{"op":"x"')
                                      + frame({'id': 9, 'op': 'native.hello', 'extension_version': '2'}))
        self.assertEqual(code, 0)
        self.assertEqual([r['code'] for r in replies[:4]], ['refused'] * 4)
        self.assertEqual((replies[4]['id'], replies[4]['ok']), (9, True))

    def test_an_id_must_be_a_non_negative_integer(self):
        for ident in (None, '1', -1, 1.5, True, 2 ** 53):
            with self.subTest(ident=ident):
                msg = {'op': 'native.hello', 'extension_version': '1'}
                if ident is not None:
                    msg['id'] = ident
                reply = self.one(msg)
                self.assertEqual(reply['code'], 'refused')
        self.assertEqual(self.controller.ops(), [])

    def test_a_reply_over_chromes_limit_is_replaced_by_a_refusal(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            data = N.frame({'ok': True, 'value': 'v' * N.MAX_OUT, 'id': 3})
        self.assertIn('over Chrome\'s limit', err.getvalue())
        self.assertLessEqual(len(data) - 4, N.MAX_OUT)
        self.assertEqual(json.loads(data[4:]), {'ok': False, 'code': 'refused', 'message': 'the reply is too large.', 'id': 3})
        ok = N.frame({'ok': True, 'value': 'é' * 1000, 'id': 1})
        self.assertEqual(struct.unpack('<I', ok[:4])[0], len(ok) - 4)
        self.assertEqual(json.loads(ok[4:])['value'], 'é' * 1000)

    def test_chrome_closing_stdout_ends_the_host_quietly(self):
        r, w = os.pipe()
        os.close(r)
        with tempfile.TemporaryFile() as stdin, contextlib.redirect_stderr(io.StringIO()):
            stdin.write(frame({'id': 1, 'op': 'native.hello', 'extension_version': '1'}))
            stdin.seek(0)
            self.assertEqual(N.serve(stdin.fileno(), w, self.sock), 0)
        os.close(w)


class AllowlistTests(HostCase):
    VALID = {
        'native.hello': {'extension_version': '1.0.0'},
        'native.save_offer': {'frame_origin': ORIGIN, 'username': 'demo', 'password': 'Typed-Synthetic-5', 'form_signature': 'f1:0a1b2c3d'},
        'native.login_result': {'offer_id': 'abc', 'outcome': 'failure', 'signal': 'error_visible'},
        'native.dismiss': {'offer_id': 'abc'},
    }
    #: The ops the owner's redesign removed (the extension never receives a value), with fields they used to take.
    REMOVED = {
        'native.credential': {'account_id': 'acct-1', 'field': 'PASSWORD', 'frame_origin': ORIGIN},
        'native.accounts': {'origin': ORIGIN, 'frame_origin': ORIGIN},
        'native.save_confirm': {'offer_id': 'abc', 'account': 'acct-1'},
        'native.fill_open': {'epoch': 7},
        'native.fill_close': {'fill_id': 'F-1_a'},
    }

    def test_the_ops_are_exactly_the_protocols(self):
        self.assertEqual(set(N.OPS), set(self.VALID))
        self.assertEqual(set(N.REPLY), set(self.VALID))
        self.assertEqual(N.CODES, ('agent_in_control', 'no_offer', 'expired', 'unavailable', 'refused'))

    def test_each_op_forwards_exactly_its_fields_with_v_1(self):
        for i, (op, fields) in enumerate(self.VALID.items()):
            with self.subTest(op=op):
                self.one(dict(fields, id=i, op=op))
                self.assertEqual(self.controller.ops(op)[-1], dict(fields, v=1, op=op))

    def test_the_ops_that_carried_a_value_are_refused_here_and_never_forwarded(self):
        # The owner's redesign: no op gives the extension a password, an account or a fill grant. A controller that
        # would still answer them (a sentinel value) is never asked.
        sentinel = 'Removed-Op-S3ntinel-77'
        self.controller.hook = lambda req: {'ok': True, 'value': sentinel, 'accounts': [{'id': 'a', 'username': sentinel}],
                                            'fill_id': 'F1', 'epoch': 1, 'outcome': 'updated'}
        for i, (op, fields) in enumerate(self.REMOVED.items()):
            with self.subTest(op=op):
                code, replies, err = self.serve(frame(dict(fields, id=i, op=op)))
                self.assertEqual((code, replies), (0, [{'ok': False, 'code': 'refused',
                                                        'message': 'not an operation of this host', 'id': i}]))
                self.assertNotIn(sentinel, json.dumps(replies) + err)
        self.assertEqual(self.controller.ops(), [])

    def test_unknown_ops_and_extra_or_missing_fields_are_refused_and_never_forwarded(self):
        cases = [{'op': 'native.get'}, {'op': 'pm.fill', 'account_id': 'acct-1'}, {'op': 'native.hello'},
                 {'op': 'native.hello', 'extension_version': '1', 'v': 2},
                 {'op': 'native.hello', 'extension_version': '1', 'account_id': 'acct-1'},
                 {'op': 'native.dismiss', 'offer_id': 'abc', 'account': 'acct-1'},
                 dict(self.VALID['native.save_offer'], op='native.save_offer', epoch=1),
                 {'op': 'native.login_result', 'offer_id': 'abc', 'outcome': 'success'}]
        for i, msg in enumerate(cases):
            with self.subTest(msg=msg):
                reply = self.one(dict(msg, id=i))
                self.assertEqual((reply['ok'], reply['code'], reply['id']), (False, 'refused', i))
        self.assertEqual(self.controller.ops(), [])

    def test_field_values_are_checked(self):
        bad = {
            'frame_origin': ['https://Example.test', 'https://example.test/', 'file:///x', 'null', 'https://a.test:0', 'x' * 301,
                             'chrome-extension://abc', 1, 'http://example.test:80x', '', None],
            'extension_version': ['', 'v1', '1.0.0.0.0', '1.x'],
            'username': ['a\nb', 'x' * 1025, 'nul\0', 5, '\ud800'],
            'password': ['', 'p' * 4097, 'é' * 2049, 'nul\0', None, '\ud800'],
            'form_signature': ['', 'has space', 'x' * 65],
            'outcome': ['ok', 'SUCCESS', None],
            'signal': ['Navigated', 'x' * 33, ''],
            'offer_id': ['', '../x', 'a/b', 'x' * 65, 7],
        }
        ops = {'frame_origin': 'native.save_offer', 'extension_version': 'native.hello', 'username': 'native.save_offer',
               'password': 'native.save_offer', 'form_signature': 'native.save_offer', 'outcome': 'native.login_result',
               'signal': 'native.login_result', 'offer_id': 'native.dismiss'}
        for name, values in bad.items():
            for value in values:
                with self.subTest(field=name, value=repr(value)[:30]):
                    op = ops[name]
                    reply = self.one(dict(self.VALID[op], id=1, op=op, **{name: value}))
                    self.assertEqual(reply['code'], 'refused')
        self.assertEqual(self.controller.ops(), [])

    def test_the_largest_allowed_password_and_username_pass(self):
        reply = self.one(dict(self.VALID['native.save_offer'], id=1, op='native.save_offer', password='é' * 2048, username='u' * 1024))
        self.assertTrue(reply['ok'])
        self.assertEqual(self.controller.ops('native.save_offer')[-1]['password'], 'é' * 2048)

    def test_the_host_starts_only_for_the_ce_extension(self):
        self.assertEqual(N.CALLER, 'chrome-extension://' + N.EXTENSION_ID + '/')
        for argv in ([], ['chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/'], ['--parent-window=0']):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()) as err, \
                    patch.object(N, 'serve', side_effect=AssertionError('read stdin')):
                self.assertEqual(N.main(argv), 2)
                self.assertIn('serves only', err.getvalue())


class ForwardingTests(HostCase):
    def test_no_reply_carries_a_value_whatever_the_controller_adds(self):
        # The owner's redesign: every op's reply passes only its listed fields, so even a controller that put a value,
        # a username or an account into an answer could not hand one to the extension.
        sentinel = 'Reply-S3ntinel-Pass-58'
        extra = {'value': sentinel, 'password': sentinel, 'values': {'PASSWORD': sentinel}, 'username': sentinel,
                 'accounts': [{'id': 'a', 'username': sentinel}], 'fill_id': sentinel, 'debug': sentinel}
        for i, (op, fields) in enumerate(AllowlistTests.VALID.items()):
            with self.subTest(op=op):
                self.controller.hook = lambda req: dict({'ok': True, 'controller_version': 'fake-1', 'owner_has_control': True,
                                                         'epoch': 1, 'offer_id': 'O1', 'expires_in': 300}, **extra)
                reply = self.one(dict(fields, id=i, op=op))
                self.assertTrue(reply['ok'], reply)
                self.assertEqual(set(reply) - {'ok', 'id'}, set(N.REPLY[op]) & set(reply))
                self.assertNotIn(sentinel, json.dumps(reply))
        self.controller.hook = None
        hello = self.one({'id': 2, 'op': 'native.hello', 'extension_version': '1'})
        self.assertEqual(hello, {'ok': True, 'controller_version': 'fake-1', 'owner_has_control': True,
                                 'epoch': self.controller.epoch, 'id': 2})

    def test_an_offer_its_outcome_and_its_dismissal_pass(self):
        offer = self.one(dict(AllowlistTests.VALID['native.save_offer'], id=1, op='native.save_offer'))
        self.assertEqual(set(offer), {'ok', 'offer_id', 'expires_in', 'id'})
        self.assertEqual(self.one({'id': 3, 'op': 'native.login_result', 'offer_id': offer['offer_id'], 'outcome': 'success',
                                   'signal': 'navigated'}), {'ok': True, 'id': 3})
        self.assertEqual(self.one({'id': 4, 'op': 'native.dismiss', 'offer_id': offer['offer_id']}), {'ok': True, 'id': 4})
        self.assertEqual(self.one({'id': 5, 'op': 'native.dismiss', 'offer_id': offer['offer_id']})['code'], 'no_offer')

    def test_without_owner_control_nothing_is_offered(self):
        self.controller.owner_has_control = False
        reply = self.one(dict(AllowlistTests.VALID['native.save_offer'], id=1, op='native.save_offer'))
        self.assertEqual(reply['code'], 'agent_in_control')
        hello = self.one({'id': 1, 'op': 'native.hello', 'extension_version': '1'})
        self.assertIs(hello['owner_has_control'], False)


class ErrorMappingTests(HostCase):
    HELLO = {'id': 1, 'op': 'native.hello', 'extension_version': '1'}
    OFFER = dict(AllowlistTests.VALID['native.save_offer'], id=2, op='native.save_offer')

    def test_no_controller_is_unavailable(self):
        self.controller.close()
        reply = self.one(self.HELLO)
        self.assertEqual((reply['ok'], reply['code']), (False, 'unavailable'))
        self.assertEqual(self.one(self.OFFER)['code'], 'unavailable')

    def test_a_socket_served_by_another_account_gets_nothing(self):
        if os.getuid() == 0:
            self.skipTest('root serves the socket')
        with patch.object(N.os, 'getuid', return_value=os.getuid() + 4242):
            reply = self.one(dict(self.OFFER))
        self.assertEqual(reply['code'], 'unavailable')
        self.assertEqual(self.controller.ops(), [])

    def test_silence_garbage_and_shapes_without_ok_are_unavailable(self):
        for answer in (..., b'not json\n', b'[1]\n', b'{"ok":"yes"}\n', b'\xff\n'):
            with self.subTest(answer=answer):
                self.controller.hook = lambda req, a=answer: a
                self.assertEqual(self.one(self.HELLO)['code'], 'unavailable')
                self.assertEqual(self.one(self.OFFER)['code'], 'unavailable')

    def test_a_reply_over_the_limit_is_unavailable(self):
        self.controller.hook = lambda req: b'{"ok":true,"controller_version":"' + b'x' * N.MAX_REPLY + b'"}\n'
        self.assertEqual(self.one(self.HELLO)['code'], 'unavailable')

    def test_codes_outside_the_fixed_set_become_refused_and_messages_lose_control_characters(self):
        self.controller.hook = lambda req: {'ok': False, 'code': 'internal_error', 'message': 'a\nb\x1b[31m' + 'z' * 400}
        reply = self.one(self.HELLO)
        self.assertEqual(reply['code'], 'refused')
        self.assertNotIn('\n', reply['message'])
        self.assertLessEqual(len(reply['message']), 300)
        for code in N.CODES:
            self.controller.hook = lambda req, c=code: {'ok': False, 'code': c}
            self.assertEqual(self.one(self.HELLO)['code'], code)

    def test_a_slow_controller_times_out(self):
        release = threading.Event()
        self.controller.hook = lambda req: (release.wait(5), {'ok': True})[1]
        try:
            with patch.object(N, 'TIMEOUT', 0.02):
                self.assertEqual(self.one(self.HELLO)['code'], 'unavailable')
                self.assertEqual(self.one(self.OFFER)['code'], 'unavailable')
        finally:
            release.set()

    def test_a_request_too_large_for_the_controller_is_refused(self):
        self.assertEqual(N.forward({'op': 'native.hello', 'pad': 'x' * N.MAX_REQUEST}, self.sock)['code'], 'refused')
        self.assertEqual(self.controller.ops(), [])


class DiagnosticsTests(HostCase):
    def test_stderr_never_carries_a_value_a_username_or_an_origin(self):
        self.controller.hook = lambda req: ({'ok': False, 'code': 'refused', 'message': 'no'}
                                            if req['op'] == 'native.login_result' else None)
        messages = [
            {'op': 'native.credential', 'account_id': 'acct-1', 'field': 'PASSWORD', 'frame_origin': ORIGIN},
            {'op': 'native.credential', 'account_id': 'acct-1', 'field': 'USERNAME', 'frame_origin': ORIGIN},
            {'op': 'native.save_offer', 'frame_origin': ORIGIN, 'username': 'demo@example.test', 'password': 'Typed-Synthetic-5',
             'form_signature': 'f1:00000000'},
            {'op': 'native.save_offer', 'frame_origin': ORIGIN, 'username': 'demo@example.test', 'password': 'Typed-Synthetic-5',
             'form_signature': 'bad signature'},
            {'op': 'native.save_offer', 'frame_origin': ORIGIN, 'username': 'demo@example.test', 'password': 'Typed-Synthetic-5',
             'form_signature': 'f1:00000000', 'extra': 'Synthetic-Pass-71!'},
            {'op': 'native.login_result', 'offer_id': 'abc', 'outcome': 'failure', 'signal': 'error_visible'},
            {'op': 'native.nope', 'password': 'Synthetic-Pass-71!'},
        ]
        data = b''.join(frame(dict(m, id=i)) for i, m in enumerate(messages)) + frame(raw=b'{"password":"Typed-Synthetic-5"')
        code, replies, err = self.serve(data)
        self.assertEqual(code, 0)
        self.assertEqual([r['code'] for r in replies[:2]], ['refused', 'refused'], 'credentials are no op any more')
        self.assertTrue(err.strip(), 'refusals are diagnosed')
        for value in VALUES + (ORIGIN, 'login.example.test'):
            self.assertNotIn(value, err)
        self.controller.close()
        _, _, err = self.serve(data)
        self.assertIn('unreachable', err)
        for value in VALUES + (ORIGIN,):
            self.assertNotIn(value, err)
        self.assertNotIn('Synthetic', ''.join(self.controller.lines))

    def test_the_real_entry_point_runs_isolated_and_says_nothing_secret(self):
        self.assertEqual(HOST.read_text().splitlines()[0], '#!/usr/bin/python3 -I')
        self.assertTrue(HOST.stat().st_mode & 0o100, 'Chromium runs the host directly')
        data = frame({'id': 1, 'op': 'native.credential', 'account_id': 'acct-1', 'field': 'PASSWORD', 'frame_origin': ORIGIN}) \
            + frame({'id': 2, 'op': 'native.hello', 'extension_version': '1.0.0'})
        env = {'PATH': '/usr/bin:/bin', N.SOCKET_ENV: self.sock, 'PYTHONPATH': '/nonexistent'}
        # An explicit synthetic cgroup resolver, in the child only: the real host no longer trusts a socket env var.
        bootstrap = ('import runpy, sys, types; lib,sock,path=sys.argv[1:]; sys.path.insert(0,lib); '
                     'import ce_browser_native as n; '
                     'n.instance_from_self=lambda: n.instances.MAIN; serve=n.serve; '
                     'n.serve=lambda **kw: serve(path=sock); '
                     'sys.argv=[path,n.CALLER]; runpy.run_path(path,run_name="__main__")')
        p = subprocess.run([sys.executable, '-I', '-c', bootstrap, str(ROOT / 'kit/lib'), self.sock, str(HOST)],
                           input=data, capture_output=True, env=env, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr.decode()[-500:])
        self.assertEqual(unframe(p.stdout), [{'ok': False, 'code': 'refused', 'message': 'not an operation of this host', 'id': 1},
                                             {'ok': True, 'controller_version': 'fake-1', 'owner_has_control': True,
                                              'epoch': 1, 'id': 2}])
        self.assertEqual([r['op'] for r in self.controller.ops()], ['native.hello'])
        self.assertNotIn(b'Synthetic', p.stderr)
        p = subprocess.run([sys.executable, '-I', str(HOST), 'chrome-extension://other/'], input=data, capture_output=True,
                           env=env, timeout=30)
        self.assertEqual((p.returncode, p.stdout), (2, b''))


def extension_id(key_b64: str) -> str:
    digest = hashlib.sha256(base64.b64decode(key_b64)).hexdigest()[:32]
    return ''.join(chr(ord('a') + int(c, 16)) for c in digest)


class ExtensionTests(unittest.TestCase):
    def test_the_manifest_key_the_host_and_the_installed_manifest_name_one_extension(self):
        manifest = json.loads((EXTENSION / 'manifest.json').read_text())
        self.assertEqual(extension_id(manifest['key']), N.EXTENSION_ID)
        native = json.loads(TEMPLATE.read_text())
        self.assertEqual(native['allowed_origins'], [N.CALLER])
        self.assertEqual(native['name'], N.NAME)
        self.assertEqual(native['path'], '/usr/local/lib/ce-dev/bin/ce-browser-native')
        self.assertEqual(native['type'], 'stdio')
        self.assertIn(N.NAME, (EXTENSION / 'background.js').read_text())

    def test_the_repository_holds_only_the_public_key(self):
        for path in EXTENSION.rglob('*'):
            if path.is_file():
                self.assertNotIn('PRIVATE KEY', path.read_text(), path)
                self.assertNotIn(path.suffix, ('.pem', '.crx', '.key'))

    def test_the_protocol_document_lists_every_op_and_code(self):
        text = (EXTENSION / 'PROTOCOL.md').read_text()
        for name in list(N.OPS) + list(N.CODES):
            self.assertIn('`' + name + '`', text)

    def test_every_node_test_file_has_its_own_unittest(self):
        self.assertCountEqual(registered_node_files(ExtensionLogicTests),
                              [p.name for p in (EXTENSION / 'test').glob('*.test.js')])
        self.assertTrue(EXTENSION_TEST_FILES)

    def test_an_empty_or_failed_node_file_cannot_pass(self):
        case = ExtensionLogicTests('test_common')
        for code, out in ((0, '# fail 0\n# pass 0\n'), (1, '# fail 1\n# pass 1\n')):
            with self.subTest(code=code, out=out), self.assertRaises(AssertionError):
                case.check_node_result('common.test.js', subprocess.CompletedProcess([], code, out, ''))

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_a_real_empty_node_file_cannot_pass(self):
        """Review round 4, finding 1: Node reports an empty file as one passing test named by its path."""
        case = ExtensionLogicTests('test_common')
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / 'empty.test.js'
            path.write_text('')
            p = subprocess.run(['node', '--test', '--test-reporter=tap', str(path)], capture_output=True, text=True,
                               timeout=120, stdin=subprocess.DEVNULL)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            with self.assertRaisesRegex(AssertionError, 'no Node test ran'):
                case.check_node_result('empty.test.js', p)


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class ExtensionLogicTests(unittest.TestCase):
    def run_node_file(self, filename):
        return subprocess.run(['node', '--test', '--test-reporter=tap', str(EXTENSION / 'test' / filename)],
                              capture_output=True, text=True, timeout=120,
                              env={'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': tempfile.gettempdir()})

    def check_node_result(self, filename, p):
        self.assertEqual(p.returncode, 0, (p.stdout + p.stderr)[-3000:])
        self.assertIn('# fail 0', p.stdout.replace('ℹ', '#'))
        self.assertRegex(p.stdout, r'(?m)^# pass [1-9]\d*$')
        passed, failed = node_test_points(p.stdout, p.args[-1] if p.args else EXTENSION / 'test' / filename)
        self.assertEqual(failed, 0, p.stdout[-3000:])
        self.assertGreater(passed, 0, 'no Node test ran in ' + filename + ' (an empty file reports only itself):\n'
                           + p.stdout[-3000:])


for _filename in EXTENSION_TEST_FILES:
    _test = node_file_test(_filename)
    setattr(ExtensionLogicTests, _test.__name__, _test)


def load_tests(loader, tests, pattern):
    return node_file_suite(tests, ExtensionLogicTests)


# ---------------------------------------------------------------------------------------------------------------
# Live: Chromium with the extension, the real host, a fake controller and fixture sites.
# ---------------------------------------------------------------------------------------------------------------

CHROMIUM = pathlib.Path('/usr/lib/chromium/chromium')
PASSWORDS = {'simple': 'Synth-Simple-41!', 'stale': 'Synth-Stale-42!', 'first': 'Synth-First-43!', 'frame': 'Synth-Frame-44!',
             'wrong': 'Typed-Wrong-45!', 'new': 'Typed-New-46!'}
USERS = {'simple': 'demo@example.test', 'first': 'first.user@example.test', 'frame': 'framed@example.test'}

PAGE = '''<!doctype html><html><head><meta charset="utf-8"><title>{title}</title></head><body>
<h1>{title}</h1>{error}{body}
<script>
window.__events = {{}};
window.__at = {{}};
for (const el of document.querySelectorAll('input')) for (const t of ['input', 'change'])
  el.addEventListener(t, () => {{ const k = (el.id || el.name) + ':' + t; window.__events[k] = (window.__events[k] || 0) + 1;
                                  window.__at[k] = performance.timeOrigin + performance.now(); }});
</script></body></html>'''


def login_form(action, username=True, password=True, hidden_user=None, button='Sign in'):
    parts = ['<form method="post" action="' + action + '">']
    if hidden_user is not None:
        parts.append('<input type="text" name="username" autocomplete="username" style="display:none" value="'
                     + html.escape(hidden_user) + '">')
    if username:
        parts.append('<label>Email <input id="username" type="email" name="username" autocomplete="username"></label>')
    if password:
        parts.append('<label>Password <input id="password" type="password" name="password" autocomplete="current-password"></label>')
    parts.append('<button id="go" type="submit">' + button + '</button></form>')
    return ''.join(parts)


class Sites:
    """Three fixture origins: A (127.0.0.1) with the simple login and the page that frames B, B (localhost, a
    different site, so its frame is out of process) with a framed login, and C (127.0.0.1) with a
    username-first login. Nothing is logged."""

    def __init__(self):
        self.servers = {}
        for name in ('A', 'B', 'C'):
            srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), self.handler(name))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.servers[name] = srv
        port = {k: s.server_address[1] for k, s in self.servers.items()}
        self.origin = {'A': 'http://127.0.0.1:%d' % port['A'], 'B': 'http://localhost:%d' % port['B'],
                       'C': 'http://127.0.0.1:%d' % port['C']}

    def close(self):
        for srv in self.servers.values():
            srv.shutdown()
            srv.server_close()

    def handler(self, site):
        sites = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, body, status=200, location=None):
                data = body.encode()
                self.send_response(status)
                if location:
                    self.send_header('Location', location)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(data)

            def form(self):
                n = int(self.headers.get('Content-Length') or 0)
                return {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode()).items()}

            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                route = (site, url.path)
                if route == ('A', '/simple/login'):
                    self.send(PAGE.format(title='Simple login', error='', body=login_form('/simple/session')))
                elif route == ('A', '/workboard-redirect'):
                    self.send('', status=302, location='http://dev.example.com:'
                              + str(self.server.server_port) + '/browser')
                elif route == ('A', '/browser'):
                    self.send('<title>Local navigation fixture</title>')
                elif route == ('A', '/simple/home'):
                    self.send(PAGE.format(title='Welcome', error='', body='<p>You are signed in.</p>'))
                elif route == ('A', '/frame/outer'):
                    self.send(PAGE.format(title='Framed login', error='', body='<iframe id="login" src="' + sites.origin['B']
                                          + '/frame/login" width="520" height="420" style="border:1px solid #888"></iframe>'))
                elif route == ('B', '/frame/login'):
                    self.send(PAGE.format(title='Partner login', error='', body=login_form('/frame/session')))
                elif route == ('B', '/frame/done'):
                    self.send(PAGE.format(title='Partner done', error='', body='<p>Signed in.</p>'))
                elif route == ('C', '/first/login'):
                    self.send(PAGE.format(title='Step one', error='', body=login_form('/first/next', password=False, button='Next')))
                elif route == ('C', '/first/password'):
                    user = urllib.parse.parse_qs(url.query).get('u', [''])[0]
                    self.send(PAGE.format(title='Step two', error='', body=login_form('/first/session', username=False, hidden_user=user)))
                elif route == ('C', '/first/home'):
                    self.send(PAGE.format(title='Welcome, step done', error='', body='<p>You are signed in.</p>'))
                else:
                    self.send('not found', 404)

            def do_POST(self):
                form = self.form()
                path = urllib.parse.urlsplit(self.path).path
                error = '<p class="error" role="alert">Incorrect username or password.</p>'
                if (site, path) == ('A', '/simple/session'):
                    if form.get('username') == USERS['simple'] and form.get('password') in (PASSWORDS['simple'], PASSWORDS['new']):
                        self.send('', 303, '/simple/home')
                    else:
                        self.send(PAGE.format(title='Simple login', error=error, body=login_form('/simple/session')))
                elif (site, path) == ('B', '/frame/session'):
                    if form.get('username') == USERS['frame'] and form.get('password') == PASSWORDS['frame']:
                        self.send('', 303, '/frame/done')
                    else:
                        self.send(PAGE.format(title='Partner login', error=error, body=login_form('/frame/session')))
                elif (site, path) == ('C', '/first/next'):
                    self.send('', 303, '/first/password?' + urllib.parse.urlencode({'u': form.get('username', '')}))
                elif (site, path) == ('C', '/first/session'):
                    if form.get('username') == USERS['first'] and form.get('password') == PASSWORDS['first']:
                        self.send('', 303, '/first/home')
                    else:
                        self.send(PAGE.format(title='Step two', error=error,
                                              body=login_form('/first/session', username=False, hidden_user=form.get('username', ''))))
                else:
                    self.send('not found', 404)

        return Handler


class Pipe:
    """Chromium's --remote-debugging-pipe: commands into fd 3, NUL-terminated replies and events out of fd 4."""

    def __init__(self, write_fd, read_fd):
        self.w, self.r = write_fd, read_fd
        self.next = 1
        self.replies, self.events = {}, []
        self.closed = False
        self.cond = threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        buf = b''
        while True:
            try:
                chunk = os.read(self.r, 1 << 16)
            except OSError:
                chunk = b''
            if not chunk:
                break
            buf += chunk
            while b'\0' in buf:
                raw, buf = buf.split(b'\0', 1)
                msg = json.loads(raw)
                with self.cond:
                    if 'id' in msg:
                        self.replies[msg['id']] = msg
                    else:
                        self.events.append(msg)
                    self.cond.notify_all()
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def send(self, method, params=None, session=None, timeout=20):
        with self.cond:
            ident = self.next
            self.next += 1
        msg = {'id': ident, 'method': method, 'params': params or {}}
        if session:
            msg['sessionId'] = session
        os.write(self.w, json.dumps(msg).encode() + b'\0')
        deadline = time.monotonic() + timeout
        with self.cond:
            while ident not in self.replies:
                left = deadline - time.monotonic()
                if left <= 0 or self.closed:
                    raise TimeoutError(method)
                self.cond.wait(left)
            reply = self.replies.pop(ident)
        if 'error' in reply:
            raise RuntimeError(method + ': ' + str(reply['error'].get('message')))
        return reply.get('result', {})

    def event(self, predicate, timeout=20, start=0):
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                for e in self.events[start:]:
                    if predicate(e):
                        return e
                left = deadline - time.monotonic()
                if left <= 0 or self.closed:
                    return None
                self.cond.wait(left)


def _high(fd):
    new = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 10)
    os.close(fd)
    return new


#: Chromium's managed policies on Linux: a fixed folder, which no switch moves (so a scratch profile cannot leave it).
POLICIES = pathlib.Path('/etc/chromium/policies/managed')


def user_hosts_blocked(folder=POLICIES):
    """Why Chromium's managed policy keeps the live test's user-level native host (its scratch profile's
    NativeMessagingHosts) from starting, or None. OM Browser's policy (NativeMessagingUserLevelHosts false, HOST-2) is
    staged in /etc/ce-dev/browser-policies and bound read-only onto /etc/chromium/policies/managed inside
    ce-browser.service only, so that folder is empty on the host and this test runs on dev. A policy put there for every
    Chromium would let only the system host start, which talks to the real controller: the test then skips, naming it."""
    try:
        files = sorted(p for p in folder.iterdir() if p.suffix == '.json')
    except OSError:
        return None
    for path in files:
        try:
            policy = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(policy, dict):
            continue
        if policy.get('NativeMessagingUserLevelHosts') is False:
            return (str(path) + ' sets NativeMessagingUserLevelHosts false: Chromium starts no user-level native host, '
                    'and the live test needs its own (the policy folder is fixed, so no scratch path avoids it)')
        blocked = policy.get('NativeMessagingBlocklist')
        allowed = policy.get('NativeMessagingAllowlist')
        if isinstance(blocked, list) and ('*' in blocked or N.NAME in blocked) \
                and not (isinstance(allowed, list) and N.NAME in allowed):
            return str(path) + ' blocks the native host ' + N.NAME + ' (NativeMessagingBlocklist)'
    return None


SYSTEM_HOSTS = pathlib.Path('/etc/chromium/native-messaging-hosts')


def system_host_ready(folder=SYSTEM_HOSTS):
    """True when a system-level manifest names this test's own host for the CE extension: a scratch mount namespace
    wrote it over an overlay of /etc, beside OM Browser's policy, so the live test runs under that policy. On dev the
    installed manifest names the installed host, never this one."""
    try:
        manifest = json.loads((folder / (N.NAME + '.json')).read_text())
    except (OSError, ValueError):
        return False
    return (isinstance(manifest, dict) and manifest.get('path') == str(HOST)
            and ('chrome-extension://' + N.EXTENSION_ID + '/') in (manifest.get('allowed_origins') or []))


def ce_policy_seen(folder=POLICIES):
    """True when OM Browser's policy (its URLBlocklist naming the CE extension) is the managed policy here."""
    for path in sorted(folder.glob('*.json')) if folder.is_dir() else []:
        try:
            policy = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(policy, dict) and 'chrome-extension://' + N.EXTENSION_ID in (policy.get('URLBlocklist') or []):
            return True
    return False


class PolicyTests(unittest.TestCase):
    def test_a_system_host_manifest_naming_this_tests_host_lets_it_run_under_ce_browsers_policy(self):
        with tempfile.TemporaryDirectory() as d:
            folder = pathlib.Path(d)
            self.assertFalse(system_host_ready(folder))
            manifest = {'name': N.NAME, 'path': str(HOST), 'type': 'stdio',
                        'allowed_origins': ['chrome-extension://' + N.EXTENSION_ID + '/']}
            (folder / (N.NAME + '.json')).write_text(json.dumps(dict(manifest, path='/usr/local/lib/ce-dev/bin/ce-browser-native')))
            self.assertFalse(system_host_ready(folder), 'the installed host talks to the real controller')
            (folder / (N.NAME + '.json')).write_text(json.dumps(dict(manifest, allowed_origins=['chrome-extension://x/'])))
            self.assertFalse(system_host_ready(folder))
            (folder / (N.NAME + '.json')).write_text(json.dumps(manifest))
            self.assertTrue(system_host_ready(folder))
            self.assertFalse(ce_policy_seen(folder))
            (folder / 'ce-browser.json').write_text((ROOT / 'kit/templates/chromium-policy-ce-browser.json').read_text())
            self.assertTrue(ce_policy_seen(folder))

    def test_a_managed_policy_without_user_level_hosts_is_named_as_the_live_tests_skip_reason(self):
        with tempfile.TemporaryDirectory() as d:
            folder = pathlib.Path(d)
            self.assertIsNone(user_hosts_blocked(folder))
            self.assertIsNone(user_hosts_blocked(folder / 'missing'))
            (folder / 'other.json').write_text(json.dumps({'PasswordManagerEnabled': False}))
            (folder / 'broken.json').write_text('{')
            self.assertIsNone(user_hosts_blocked(folder))
            (folder / 'ce-browser.json').write_text(json.dumps({'NativeMessagingUserLevelHosts': False}))
            self.assertIn('NativeMessagingUserLevelHosts false', user_hosts_blocked(folder))
            (folder / 'ce-browser.json').write_text(json.dumps({'NativeMessagingUserLevelHosts': True,
                                                                'NativeMessagingBlocklist': ['*']}))
            self.assertIn('NativeMessagingBlocklist', user_hosts_blocked(folder))
            (folder / 'ce-browser.json').write_text(json.dumps({'NativeMessagingBlocklist': ['*'],
                                                                'NativeMessagingAllowlist': [N.NAME]}))
            self.assertIsNone(user_hosts_blocked(folder))


def free_display():
    for n in range(140, 200):
        if n != 99 and not os.path.exists('/tmp/.X11-unix/X%d' % n) and not os.path.exists('/tmp/.X%d-lock' % n):
            return n
    raise RuntimeError('no free X display between :140 and :199')


KEYS = {'ArrowDown': ('ArrowDown', 40), 'ArrowUp': ('ArrowUp', 38), 'Enter': ('Enter', 13), 'Escape': ('Escape', 27)}


@requires_live
@unittest.skipUnless(CHROMIUM.exists() and shutil.which('Xvfb'), 'Chromium or Xvfb is not installed')
class LiveExtensionTests(unittest.TestCase):
    """One Chromium; the steps run in order and share it: loading; a login field that gets no chooser and asks for no
    account; code running as the extension (as an agent's DevTools would run it) that asks the real host for a password,
    accounts, a save or a fill grant and gets none (the owner's redesign); a failed typed login (offered, reported as
    failed, never prompted); a successful typed login with a redirect (reported, then a note to save it in the viewer,
    with no save button, which the owner's panel then saves); a username-first login (the typed username goes with the
    password step's offer); a login in a cross-site frame (offered for the frame's origin); and no value in any log,
    storage or console."""

    @classmethod
    def setUpClass(cls):
        blocked = user_hosts_blocked()
        if blocked and not system_host_ready():
            raise unittest.SkipTest(blocked)
        keep = os.environ.get('CE_LIVE_SCRATCH')
        cls.scratch = pathlib.Path(tempfile.mkdtemp(prefix='live-', dir=keep) if keep else tempfile.mkdtemp(prefix='ce-ext-live-'))
        cls.short = tempfile.mkdtemp(prefix='cebn')          # the socket path must stay under 108 bytes
        cls.procs = []
        cls.sites = Sites()
        A, B, C = cls.sites.origin['A'], cls.sites.origin['B'], cls.sites.origin['C']
        cls.controller = FakeController(os.path.join(cls.short, 'control.sock'), [
            {'id': 'acct-simple', 'label': 'Simple demo', 'username': USERS['simple'], 'origins': [A], 'password': PASSWORDS['simple']},
            {'id': 'acct-stale', 'label': 'Stale demo', 'username': 'stale@example.test', 'origins': [A], 'password': PASSWORDS['stale']},
            {'id': 'acct-first', 'label': 'First user', 'username': USERS['first'], 'origins': [C], 'password': PASSWORDS['first']},
            {'id': 'acct-frame', 'label': 'Framed partner', 'username': USERS['frame'], 'origins': [B], 'password': PASSWORDS['frame']},
        ])
        try:
            cls._start()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def _start(cls):
        s = cls.scratch
        for d in ('home', 'xdg/config', 'xdg/cache', 'xdg/data', 'profile/Default', 'profile/NativeMessagingHosts'):
            (s / d).mkdir(parents=True, exist_ok=True)
        ext_id = extension_id(json.loads((EXTENSION / 'manifest.json').read_text())['key'])
        cls.ext_id = ext_id
        (s / 'profile/NativeMessagingHosts' / (N.NAME + '.json')).write_text(json.dumps({
            'name': N.NAME, 'description': 'live test', 'path': str(HOST), 'type': 'stdio',
            'allowed_origins': ['chrome-extension://' + ext_id + '/']}))
        (s / 'profile/Default/Preferences').write_text(json.dumps({
            'credentials_enable_service': False, 'credentials_enable_autosignin': False,
            'profile': {'password_manager_enabled': False}, 'autofill': {'profile_enabled': False, 'credit_card_enabled': False},
            'browser': {'has_seen_welcome_page': True}}))
        cls.display = free_display()
        cls.xlog = open(s / 'xvfb.log', 'wb')
        xvfb = subprocess.Popen(['Xvfb', ':%d' % cls.display, '-screen', '0', '1280x900x24', '-nolisten', 'tcp'],
                                stdout=cls.xlog, stderr=subprocess.STDOUT, start_new_session=True)
        cls.procs.append(xvfb)
        deadline = time.monotonic() + 10
        while not os.path.exists('/tmp/.X11-unix/X%d' % cls.display):
            if time.monotonic() > deadline or xvfb.poll() is not None:
                raise RuntimeError('Xvfb did not start on :%d' % cls.display)
            time.sleep(0.05)
        env = {'PATH': '/usr/bin:/bin', 'HOME': str(s / 'home'), 'DISPLAY': ':%d' % cls.display, 'LANG': 'C.UTF-8',
               'XDG_CONFIG_HOME': str(s / 'xdg/config'), 'XDG_CACHE_HOME': str(s / 'xdg/cache'),
               'XDG_DATA_HOME': str(s / 'xdg/data'), N.SOCKET_ENV: cls.controller.path}
        argv = [str(CHROMIUM), '--user-data-dir=' + str(s / 'profile'), '--profile-directory=Default', '--no-first-run',
                '--no-default-browser-check', '--password-store=basic', '--remote-debugging-pipe',
                '--host-resolver-rules=MAP dev.example.com 127.0.0.1, MAP dev.example.com. 127.0.0.1, '
                'MAP preview.dev.example.com 127.0.0.1, MAP example.com 127.0.0.1',
                '--load-extension=' + str(EXTENSION), '--enable-logging=stderr', '--v=0', '--window-size=1280,900',
                '--disable-features=Translate,MediaRouter,OptimizationHints',
                '--disable-back-forward-cache', 'about:blank']        # as CE's launcher (FINALB-2)
        to_chrome_r, to_chrome_w = os.pipe()
        from_chrome_r, from_chrome_w = os.pipe()
        to_chrome_r, from_chrome_w = _high(to_chrome_r), _high(from_chrome_w)
        cls.chrome_log = open(s / 'chromium.log', 'wb')
        actions = [(os.POSIX_SPAWN_OPEN, 0, '/dev/null', os.O_RDONLY, 0),
                   (os.POSIX_SPAWN_DUP2, cls.chrome_log.fileno(), 1), (os.POSIX_SPAWN_DUP2, cls.chrome_log.fileno(), 2),
                   (os.POSIX_SPAWN_DUP2, to_chrome_r, 3), (os.POSIX_SPAWN_DUP2, from_chrome_w, 4)]
        cls.chrome_pid = os.posix_spawn(argv[0], argv, env, file_actions=actions, setsid=True,
                                        setsigdef=(signal.SIGPIPE, signal.SIGTERM, signal.SIGINT))
        os.close(to_chrome_r)
        os.close(from_chrome_w)
        cls.pipe = Pipe(to_chrome_w, from_chrome_r)
        cls.version = cls.pipe.send('Browser.getVersion')['product']
        cls.pipe.send('Target.setDiscoverTargets', {'discover': True})
        # Every service worker attaches as it starts, so its console and exceptions are seen from the first line.
        cls.pipe.send('Target.setAutoAttach', {'autoAttach': True, 'waitForDebuggerOnStart': True, 'flatten': True,
                                               'filter': [{'type': 'service_worker'}, {'exclude': True}]})
        cls.workers = set()
        threading.Thread(target=cls._attach_workers, daemon=True).start()
        cls.sessions = []
        cls.console = []

    @classmethod
    def _attach_workers(cls):
        seen = 0
        while not cls.pipe.closed:
            e = cls.pipe.event(lambda e: e.get('method') == 'Target.attachedToTarget' and 'sessionId' not in e
                               and e['params']['targetInfo']['type'] == 'service_worker', timeout=1, start=seen)
            if e is None:
                with cls.pipe.cond:
                    seen = max(seen, len(cls.pipe.events) - 50)
                continue
            with cls.pipe.cond:
                seen = cls.pipe.events.index(e) + 1
            child = e['params']['sessionId']
            if child in cls.workers:
                continue
            cls.workers.add(child)
            with contextlib.suppress(Exception):
                for method in ('Runtime.enable', 'Log.enable', 'Runtime.runIfWaitingForDebugger'):
                    cls.pipe.send(method, session=child, timeout=5)

    @classmethod
    def tearDownClass(cls):
        pipe = getattr(cls, 'pipe', None)
        if pipe is not None:
            with contextlib.suppress(Exception):
                pipe.send('Browser.close', timeout=10)
        pid = getattr(cls, 'chrome_pid', None)
        if pid:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if os.waitpid(pid, os.WNOHANG)[0]:
                    break
                time.sleep(0.1)
            else:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
        for p in getattr(cls, 'procs', []):
            if p.poll() is None:
                p.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    p.wait(5)
            if p.poll() is None:
                p.kill()
                p.wait()
        for f in ('xlog', 'chrome_log'):
            if getattr(cls, f, None):
                getattr(cls, f).close()
        cls.controller.close()
        cls.sites.close()
        shutil.rmtree(cls.short, ignore_errors=True)
        if not os.environ.get('CE_LIVE_SCRATCH'):
            shutil.rmtree(cls.scratch, ignore_errors=True)

    # ----- driving the browser -----

    def open(self, url):
        target = self.pipe.send('Target.createTarget', {'url': 'about:blank'})['targetId']
        session = self.pipe.send('Target.attachToTarget', {'targetId': target, 'flatten': True})['sessionId']
        self.sessions.append(session)
        for method in ('Page.enable', 'Runtime.enable', 'Log.enable'):
            self.pipe.send(method, session=session)
        self.pipe.send('Emulation.setFocusEmulationEnabled', {'enabled': True}, session=session)
        self.pipe.send('Target.setAutoAttach', {'autoAttach': True, 'waitForDebuggerOnStart': False, 'flatten': True}, session=session)
        self.pipe.send('Page.bringToFront', session=session)
        self.navigate(session, url)
        return target, session

    def navigate(self, session, url):
        self.pipe.send('Page.navigate', {'url': url}, session=session)
        self.until(lambda: self.js(session, 'document.readyState === "complete" && location.href') == url, 'load ' + url)

    def js(self, session, expression):
        r = self.pipe.send('Runtime.evaluate', {'expression': expression, 'returnByValue': True, 'awaitPromise': True},
                           session=session)
        if 'exceptionDetails' in r:
            return None
        return r['result'].get('value')

    def until(self, check, what, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                value = check()
            except (RuntimeError, TimeoutError):
                value = None
            if value:
                return value
            time.sleep(0.1)
        self.fail('timed out waiting for ' + what)

    def key(self, session, name):
        key, code = KEYS[name]
        params = {'key': key, 'code': key, 'windowsVirtualKeyCode': code, 'nativeVirtualKeyCode': code}
        down = dict(params, type='keyDown', text='\r', unmodifiedText='\r') if name == 'Enter' else dict(params, type='rawKeyDown')
        self.pipe.send('Input.dispatchKeyEvent', down, session=session)
        self.pipe.send('Input.dispatchKeyEvent', dict(params, type='keyUp'), session=session)

    def click_at(self, session, x, y):
        for kind in ('mouseMoved', 'mousePressed', 'mouseReleased'):
            self.pipe.send('Input.dispatchMouseEvent', {'type': kind, 'x': x, 'y': y, 'button': 'left', 'clickCount': 1},
                           session=session)

    def click(self, session, selector, frame_session=None):
        """A trusted click on `selector`, in the page or in a frame of it (offset by the frame's place)."""
        where = frame_session or session
        box = self.js(where, '(() => { const r = document.querySelector(%s).getBoundingClientRect(); '
                             'return [r.left + r.width / 2, r.top + r.height / 2]; })()' % json.dumps(selector))
        x, y = box
        if frame_session:
            ox, oy = self.js(session, '(() => { const f = document.querySelector("iframe"); const r = f.getBoundingClientRect(); '
                                      'return [r.left + f.clientLeft, r.top + f.clientTop]; })()')
            x, y = x + ox, y + oy
        self.click_at(session, x, y)

    def type_text(self, session, text):
        self.pipe.send('Input.insertText', {'text': text}, session=session)

    def shadow_texts(self, session, host_role=None):
        """The text inside every CE closed shadow root of this document (CDP sees closed roots; pages do not)."""
        doc = self.pipe.send('DOM.getDocument', {'depth': -1, 'pierce': True}, session=session)['root']
        found = []

        def walk(node, inside):
            if node.get('nodeName') == 'CE-PASSWORD-MANAGER':
                for root in node.get('shadowRoots', []):
                    texts = []
                    collect(root, texts)
                    found.append({'mode': root.get('shadowRootType'), 'text': ' '.join(texts), 'root': root})
            for child in node.get('children', []) + ([node['contentDocument']] if 'contentDocument' in node else []):
                walk(child, inside)

        def collect(node, texts):
            if node.get('nodeType') == 3 and node.get('nodeValue', '').strip():
                texts.append(node['nodeValue'].strip())
            for child in node.get('children', []):
                if child.get('nodeName') != 'STYLE':
                    collect(child, texts)

        walk(doc, False)
        return found

    def shadow_button(self, session, label):
        for host in self.shadow_texts(session):
            stack = [host['root']]
            while stack:
                node = stack.pop()
                if node.get('nodeName') == 'BUTTON' and any(c.get('nodeValue', '') == label for c in node.get('children', [])):
                    quad = self.pipe.send('DOM.getBoxModel', {'nodeId': node['nodeId']}, session=session)['model']['content']
                    return (quad[0] + quad[4]) / 2, (quad[1] + quad[5]) / 2
                stack.extend(node.get('children', []))
        return None

    def frame_session(self, session_parent):
        e = self.pipe.event(lambda e: e.get('method') == 'Target.attachedToTarget' and e.get('sessionId') == session_parent
                            and e['params']['targetInfo']['type'] == 'iframe', timeout=15)
        self.assertIsNotNone(e, 'the cross-site frame runs in its own process and attaches')
        child = e['params']['sessionId']
        self.sessions.append(child)
        self.pipe.send('Runtime.enable', session=child)
        self.pipe.send('Log.enable', session=child)
        return child

    # ----- the steps, in order, as one test so no runner splits them -----

    def test_the_extension_in_chromium(self):
        for step in ('loads', 'no_page', 'no_chooser', 'no_value', 'failed', 'success', 'username_first', 'frame',
                     'no_values'):
            with self.subTest(step=step):
                getattr(self, 'step_' + step)()

    def step_loads(self):
        url = 'chrome-extension://' + self.ext_id + '/background.js'
        e = self.until(lambda: [t for t in self.pipe.send('Target.getTargets')['targetInfos']
                                if t['type'] == 'service_worker' and t['url'] == url], 'the service worker')
        self.assertTrue(e)
        self.assertIn('Chrome/', self.version)

    def test_managed_policy_blocks_the_workboard_and_redirects(self):
        if not ce_policy_seen():
            self.skipTest('run with the candidate OM Browser policy mounted')
        port = self.sites.servers['A'].server_port
        blocked = 'net::ERR_BLOCKED_BY_ADMINISTRATOR'
        for url, expected in (
                (f'http://dev.example.com:{port}/browser', blocked),
                (f'http://dev.example.com.:{port}/browser', blocked),
                (self.sites.origin['A'] + '/workboard-redirect', blocked),
                (f'http://preview.dev.example.com:{port}/browser', None),
                (f'http://example.com:{port}/browser', None)):
            with self.subTest(url=url):
                target, session = self.open('about:blank')
                try:
                    result = self.pipe.send('Page.navigate', {'url': url}, session=session)
                    self.assertEqual(result.get('errorText'), expected)
                finally:
                    self.pipe.send('Target.closeTarget', {'targetId': target})

    def step_no_page(self):
        """FINALB-3: the extension has no page (no popup). Under OM Browser's policy its chrome-extension:// pages and
        chrome://serviceworker-internals are refused, while every other step here still runs. Each address gets a tab of
        its own: in this harness, Chromium 154's browser process ended when one tab went from two refused extension pages
        to the refused worker list (fix8-host-report.md)."""
        policy = ce_policy_seen()
        for url in ('chrome-extension://' + self.ext_id + '/popup.html', 'chrome-extension://' + self.ext_id + '/manifest.json',
                    'chrome://serviceworker-internals'):
            target = self.pipe.send('Target.createTarget', {'url': 'about:blank'})['targetId']
            try:
                session = self.pipe.send('Target.attachToTarget', {'targetId': target, 'flatten': True})['sessionId']
                error = self.pipe.send('Page.navigate', {'url': url}, session=session).get('errorText')
            finally:
                self.pipe.send('Target.closeTarget', {'targetId': target})
            if policy:
                self.assertEqual(error, 'net::ERR_BLOCKED_BY_ADMINISTRATOR', url)
            elif url.endswith('/popup.html'):
                self.assertTrue(error, 'there is no popup page')
        self.assertNotIn('default_popup', json.loads((EXTENSION / 'manifest.json').read_text())['action'])
        if os.environ.get('CE_LIVE_REPORT'):
            pathlib.Path(os.environ['CE_LIVE_REPORT'] + '.policy').write_text(json.dumps({'ce_policy': policy}))

    def step_no_chooser(self):
        c = self.controller
        A = self.sites.origin['A']
        _, s = self.open(A + '/simple/login')
        for field in ('#username', '#password'):
            self.click(s, field)
            self.key(s, 'ArrowDown')
        time.sleep(1.5)
        self.assertEqual(self.shadow_texts(s), [], 'no chooser: the extension lists no account')
        self.assertEqual([r['op'] for r in c.ops()], [], 'a field getting focus asks the controller for nothing')
        self.assertEqual(self.js(s, '[username.value, password.value].join("")'), '')
        self.simple_session = s

    def worker_session(self):
        url = 'chrome-extension://' + self.ext_id + '/background.js'
        worker = self.until(lambda: [t for t in self.pipe.send('Target.getTargets')['targetInfos']
                                     if t['type'] == 'service_worker' and t['url'] == url], 'the worker')[0]
        return self.pipe.send('Target.attachToTarget', {'targetId': worker['targetId'], 'flatten': True})['sessionId']

    def step_no_value(self):
        """The owner's redesign: code that runs as the extension (DevTools on its worker, which CE keeps) asks the real
        native host for what the extension used to get while the owner holds control. A controller that would answer
        with a value is never asked; the one op that is served passes no value back."""
        c = self.controller
        A = self.sites.origin['A']
        sentinel = 'Live-NoValue-S3ntinel-6620'
        c.owner_has_control = True
        before = len(c.ops())
        c.hook = lambda req: {'ok': True, 'value': sentinel, 'accounts': [{'id': 'acct-simple', 'username': sentinel}],
                              'fill_id': 'F1', 'epoch': c.epoch, 'controller_version': 'fake-1', 'owner_has_control': True}
        asks = [{'id': 1, 'op': 'native.credential', 'account_id': 'acct-simple', 'field': 'PASSWORD', 'frame_origin': A},
                {'id': 2, 'op': 'native.accounts', 'origin': A, 'frame_origin': A},
                {'id': 3, 'op': 'native.save_confirm', 'offer_id': 'x', 'account': 'acct-simple'},
                {'id': 4, 'op': 'native.fill_open', 'epoch': c.epoch},
                {'id': 5, 'op': 'native.fill_close', 'fill_id': 'F1'},
                {'id': 6, 'op': 'native.hello', 'extension_version': '1.0.0'}]
        sw = self.worker_session()
        try:
            got = self.js(sw, '(async () => { const port = chrome.runtime.connectNative(%s); const replies = [];'
                              ' port.onMessage.addListener((m) => replies.push(m));'
                              ' for (const a of %s) port.postMessage(a);'
                              ' const until = Date.now() + 10000;'
                              ' while (replies.length < %d && Date.now() < until) await new Promise((r) => setTimeout(r, 50));'
                              ' port.disconnect(); return JSON.stringify(replies); })()'
                          % (json.dumps(N.NAME), json.dumps(asks), len(asks)))
        finally:
            c.hook = None
            self.pipe.send('Target.detachFromTarget', {'sessionId': sw})
        replies = {r['id']: r for r in json.loads(got)}
        self.assertEqual(sorted(replies), [1, 2, 3, 4, 5, 6])
        for i in range(1, 6):
            self.assertEqual((replies[i]['ok'], replies[i]['code']), (False, 'refused'), asks[i - 1]['op'])
        self.assertEqual(set(replies[6]), {'ok', 'controller_version', 'owner_has_control', 'epoch', 'id'})
        self.assertNotIn(sentinel, got)
        self.assertEqual([r['op'] for r in c.ops()[before:]], ['native.hello'], 'only the hello reached the controller')
        if os.environ.get('CE_LIVE_REPORT'):
            pathlib.Path(os.environ['CE_LIVE_REPORT']).write_text(json.dumps({
                'chromium': self.version, 'display': ':%d' % self.display,
                'refused_by_the_host': {asks[i - 1]['op']: replies[i]['code'] for i in range(1, 6)},
                'hello_reply_fields': sorted(replies[6]), 'reached_the_controller': [r['op'] for r in c.ops()[before:]]}))

    def step_failed(self):
        c = self.controller
        s = self.simple_session
        A = self.sites.origin['A']
        self.navigate(s, A + '/simple/login')
        self.click(s, '#username')
        self.key(s, 'Escape')
        self.type_text(s, USERS['simple'])
        self.click(s, '#password')
        self.key(s, 'Escape')
        self.type_text(s, PASSWORDS['wrong'])
        self.key(s, 'Enter')
        offer = c.wait(lambda r: r['op'] == 'native.save_offer' and r['password'] == PASSWORDS['wrong'])
        self.assertTrue(offer, 'a typed password is offered')
        self.assertEqual((offer[0]['frame_origin'], offer[0]['username']), (A, USERS['simple']))
        self.assertRegex(offer[0]['form_signature'], r'^f1:[0-9a-f]{8}$')
        result = c.wait(lambda r: r['op'] == 'native.login_result' and c.offers.get(r['offer_id'], {}).get('outcome') == 'failure')
        self.assertTrue(result, 'the login is reported as failed')
        self.assertEqual(result[0]['signal'], 'login_form_again')
        time.sleep(2)
        self.assertFalse([h for h in self.shadow_texts(s) if 'Save the login' in h['text']], 'no save prompt after a failure')
        self.assertEqual(c.ops('native.save_confirm'), [])

    def step_success(self):
        c = self.controller
        s = self.simple_session
        A = self.sites.origin['A']
        self.assertEqual(self.js(s, 'location.pathname'), '/simple/session', 'the failed login page is still open')
        self.click(s, '#username')
        self.key(s, 'Escape')
        self.type_text(s, USERS['simple'])
        self.click(s, '#password')
        self.key(s, 'Escape')
        self.type_text(s, PASSWORDS['new'])
        self.key(s, 'Enter')
        self.until(lambda: self.js(s, 'location.pathname') == '/simple/home', 'the redirect')
        prompt = self.until(lambda: [h for h in self.shadow_texts(s) if 'Password Manager panel' in h['text']],
                            'the note to save it in the viewer', 20)
        seen = time.monotonic()
        self.assertEqual(prompt[0]['mode'], 'closed')
        self.assertIn(USERS['simple'], prompt[0]['text'])
        self.assertNotIn('Update', prompt[0]['text'])
        self.assertIsNone(self.shadow_button(s, 'Save as new'), 'the extension has no save button')
        self.assertIsNotNone(self.shadow_button(s, 'Not now'))
        reports = [t for t in c.timeline if t[1] == 'native.login_result' and t[3] == 'success']
        self.assertTrue(reports and reports[-1][0] < seen, 'the success was reported before the note appeared')
        offer = [r for r in c.ops('native.save_offer') if r['password'] == PASSWORDS['new']]
        self.assertEqual(len(offer), 1)
        self.assertEqual(c.ops('native.login_result')[-1]['signal'], 'navigated')
        # The owner saves it in the viewer's panel (the controller's, here the fake's): not through the extension.
        offer_id = [o for o, v in c.offers.items() if v['password'] == PASSWORDS['new']][0]
        self.assertTrue(c.save(offer_id, 'acct-simple'))
        self.assertEqual(c.accounts['acct-simple']['password'], PASSWORDS['new'])
        self.assertEqual([r['outcome'] for r in c.ops('native.login_result')], ['failure', 'success'])
        self.assertTrue(all(o['outcome'] == 'failure' and o['password'] is None for o in c.offers.values()),
                        'the failed offer was never saved and holds no value')
        self.assertEqual(self.js(s, 'document.documentElement.outerHTML').count(PASSWORDS['new']), 0)

    def step_username_first(self):
        c = self.controller
        C = self.sites.origin['C']
        _, s = self.open(C + '/first/login')
        self.click(s, '#username')
        self.type_text(s, USERS['first'])
        self.click(s, '#go')
        self.until(lambda: self.js(s, 'location.pathname') == '/first/password', 'the password step')
        self.assertEqual(self.shadow_texts(s), [], 'no chooser on either step')
        self.click(s, '#password')
        self.type_text(s, PASSWORDS['first'])
        self.key(s, 'Enter')
        self.until(lambda: self.js(s, 'location.pathname') == '/first/home', 'the signed-in page')
        offer = c.wait(lambda r: r['op'] == 'native.save_offer' and r['password'] == PASSWORDS['first'])
        self.assertEqual((offer[0]['frame_origin'], offer[0]['username']), (C, USERS['first']),
                         'the username typed on the first step goes with the offer')

    def step_frame(self):
        c = self.controller
        A, B = self.sites.origin['A'], self.sites.origin['B']
        _, s = self.open(A + '/frame/outer')
        f = self.frame_session(s)
        self.until(lambda: self.js(f, 'document.readyState === "complete" && location.origin') == B, 'the frame')
        self.click(s, '#username', frame_session=f)
        self.type_text(s, USERS['frame'])
        self.click(s, '#password', frame_session=f)
        self.type_text(s, PASSWORDS['frame'])
        self.assertEqual(self.shadow_texts(f), [], 'no chooser in the frame either')
        self.click(s, '#go', frame_session=f)
        self.until(lambda: self.js(f, 'location.pathname') == '/frame/done', 'the framed redirect')
        offer = c.wait(lambda r: r['op'] == 'native.save_offer' and r['password'] == PASSWORDS['frame'])
        self.assertEqual(offer[0]['frame_origin'], B, 'the frame\'s own origin, from Chrome, not the page\'s')

    def step_no_values(self):
        values = list(PASSWORDS.values())
        url = 'chrome-extension://' + self.ext_id + '/background.js'
        worker = self.until(lambda: [t for t in self.pipe.send('Target.getTargets')['targetInfos']
                                     if t['type'] == 'service_worker' and t['url'] == url], 'the worker')[0]
        sw = self.pipe.send('Target.attachToTarget', {'targetId': worker['targetId'], 'flatten': True})['sessionId']
        stored = self.js(sw, 'Promise.all([chrome.storage.session.get(null), chrome.storage.local.get(null)]).then(JSON.stringify)')
        self.assertIsInstance(stored, str)
        self.assertIn('watches', stored)
        for v in values:
            self.assertNotIn(v, stored)
        self.assertEqual(json.loads(stored)[1], {}, 'nothing in persistent storage')
        self.assertTrue(self.workers, 'the worker was watched from its start')
        consoles = [e for e in self.pipe.events if e.get('method') in ('Runtime.consoleAPICalled', 'Log.entryAdded',
                                                                          'Runtime.exceptionThrown')]
        dump = json.dumps(consoles)
        for v in values:
            self.assertNotIn(v, dump)
        ours = [e for e in consoles if e.get('sessionId') in self.workers or 'chrome-extension://' + self.ext_id in json.dumps(e)]
        self.assertEqual(ours, [], 'the extension writes nothing to the console and throws nothing')
        self.chrome_log.flush()
        log = (self.scratch / 'chromium.log').read_bytes()
        for v in values:
            self.assertNotIn(v.encode(), log)
        self.assertNotIn(b'Synth-', ''.join(self.controller.lines).encode())


if __name__ == '__main__':
    unittest.main()
