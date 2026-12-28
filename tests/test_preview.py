"""Public previews: local units, the edge route transaction and an unreachable edge."""
import contextlib
import errno
import hashlib
import io
import json
import os
import pathlib
import re
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

import support
import http.client
import om_core


GATEWAY = om_core.EDGE_HOST or 'test-gateway'


def enable_gateway(test):
    gateway = dict(om_core._DEPLOY['gateway'], enabled=True, host=GATEWAY, lan=om_core.EDGE_LAN or '192.0.2.21')
    test.enterContext(patch.object(om_core, '_DEPLOY', dict(om_core._DEPLOY, gateway=gateway)))
    test.enterContext(patch.object(om_core, 'EDGE_HOST', GATEWAY))
    test.enterContext(patch.object(om_core, 'EDGE_LAN', gateway['lan']))
    test.enterContext(patch.object(om_core, 'HOSTS', dict(om_core.HOSTS, edge=GATEWAY)))


class PreviewUnitTests(unittest.TestCase):
    def test_unit_uses_the_configured_linux_account(self):
        import om_preview

        preview = {'id': 'demo', 'root': '/srv/projects/demo', 'writable_paths': ['cache']}
        default = om_preview.unit(preview)
        other = 'alex' if om_core.OWNER != 'alex' else 'bob'
        with patch.object(om_preview, 'OWNER', other):
            alternate = om_preview.unit(preview)
        account = f'User={om_core.OWNER}\n'
        replacement = f'User={other}\n'
        self.assertIn(account, default)
        self.assertIn(replacement, alternate)
        self.assertNotIn('Group=', default)
        self.assertNotIn('Group=', alternate)
        self.assertEqual(alternate, default.replace(account, replacement))

    def test_unit_omits_group_for_owner_with_different_primary_group(self):
        import om_preview

        preview = {'id': 'demo', 'root': '/srv/projects/demo', 'writable_paths': ['cache']}
        with patch.object(om_preview, 'OWNER', 'alex', create=True):
            text = om_preview.unit(preview)
        self.assertIn('User=alex\n', text)
        self.assertNotIn('Group=alex\n', text)
        self.assertNotIn('Group=', text)


class PreviewCleanupTests(unittest.TestCase):
    def setUp(self):
        import om_preview;self.mod=om_preview;self.t=tempfile.TemporaryDirectory();self.reg=pathlib.Path(self.t.name)/'reg';self.reg.mkdir()
        units=pathlib.Path(self.t.name)/'units';units.mkdir()
        self.patches=[patch.object(self.mod,'LOCAL_REG',self.reg),patch.object(self.mod,'UNIT_DIR',units)]
        for q in self.patches:q.start()
        (self.reg/'demo.json').write_text('{}')
    def tearDown(self):
        for q in reversed(self.patches):q.stop()
        self.t.cleanup()
    def test_absent_unit_quiet_no_stop(self):
        with patch.object(self.mod,'capture',return_value=(0,'LoadState=not-found\nActiveState=inactive\nMainPID=0')),patch.object(self.mod,'run') as r:
            self.mod.remove('demo')
        self.assertFalse((self.reg/'demo.json').exists());self.assertFalse(any('stop' in x.args[0] for x in r.call_args_list))
    def test_failed_stop_retains_registry(self):
        with patch.object(self.mod,'capture',return_value=(0,'LoadState=loaded\nActiveState=active\nMainPID=11')),patch.object(self.mod,'run',side_effect=RuntimeError('stop failed')):
            with self.assertRaises(RuntimeError):self.mod.remove('demo')
        self.assertTrue((self.reg/'demo.json').exists())
    def test_uninspectable_unit_retains_registry(self):
        with patch.object(self.mod,'capture',return_value=(1,'error')):
            with self.assertRaises(ValueError):self.mod.remove('demo')
        self.assertTrue((self.reg/'demo.json').exists())
    def test_public_preview_hides_home_credentials(self):
        d={'id':'demo','root':str(om_core.HOME / 'dev/demo')};unit=self.mod.unit(d)
        self.assertIn('ProtectHome=tmpfs',unit);self.assertNotIn('.config/neon',unit);self.assertNotIn('EnvironmentFile=/etc/om/environment',unit)


class UnreachableEdgeTests(unittest.TestCase):
    """Mocked. The edge is driven through restricted SSH.
    When it does not answer, what that costs differs per command, and the listing must
    not lose its local half with it."""

    def setUp(self):
        import om_preview;self.mod=om_preview
        enable_gateway(self)

    def deploy(self, *argv):
        def fake_run(args,**kw):
            if argv[0]=='down' and args[-1]=='list':
                row = {'id': 'demo', 'hostname': f'demo.{om_core.PREVIEW_DOMAIN}'}
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps(row) + '\n')
            print('[]',flush=True);return None
        out,err=io.StringIO(),io.StringIO()
        with patch.object(self.mod,'edge_call',side_effect=subprocess.CalledProcessError(1,['ssh'])), \
             patch.object(self.mod,'run',fake_run),patch.object(self.mod,'require_host'), \
             patch('os.geteuid',return_value=1000), \
             contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            with self.assertRaises(subprocess.CalledProcessError):self.mod.deploy_main(list(argv))
        return out.getvalue(),err.getvalue()

    def test_list_marks_the_edge_section_unavailable_on_stdout(self):
        """The console parses the section markers, so the fact that this half was
        not answered has to arrive in that stream, not only as stderr prose."""
        out,err=self.deploy('list')
        self.assertIn(self.mod.EDGE_UNAVAILABLE,out)
        self.assertIn('local previews above are complete',err)

    def test_list_keeps_its_markers_in_order_when_piped(self):
        """stdout is block-buffered off a terminal, so unflushed markers land after
        the sections they label and the console reads a healthy fleet as empty."""
        out,_=self.deploy('list')
        lines=[l for l in out.splitlines() if l]
        self.assertEqual(lines[0],'LOCAL')
        self.assertEqual(lines[1],'[]')
        self.assertEqual(lines[2],'EDGE')

    def test_down_says_the_route_outlives_the_app(self):
        """Not 'nothing was published': the local app is already stopped, and an
        owner told the wrong thing here does not go and check the live route."""
        _,err=self.deploy('down','demo')
        self.assertIn('edge route remains',err)
        self.assertNotIn('Nothing was published',err)


class ReservedNameTests(unittest.TestCase):
    """PES #147: the private viewer's name is never a preview's, whether dev plans it or edge is sent it."""
    def setUp(self):
        self.t=tempfile.TemporaryDirectory();self.home=pathlib.Path(self.t.name)
        self.root=self.home/'dev'/'demo';(self.root/'.ce').mkdir(parents=True)
        self.manifest=self.root/'.ce'/'deploy.yaml'
        self.manifest.write_text('\n'.join(['schema_version: 1','project: demo','deployment:','  id: demo','  type: ephemeral',
            '  target: '+om_core.DEV_HOST,'  hostname: '+om_core.VIEWER_NAME,'  port: 20001','  ttl_minutes: 60',
            '  health_path: /','  working_directory: .','  command: [python, app.py]','  access: public',''])
        )
        self.p=patch.object(om_core,'HOME',self.home);self.p.start()
    def tearDown(self): self.p.stop();self.t.cleanup()
    def test_dev_refuses_to_plan_it(self):
        import om_preview
        with patch.object(om_preview,'config',return_value={'repos':['demo']}), \
             self.assertRaisesRegex(ValueError, re.escape(om_core.VIEWER_NAME) + ' is reserved for the private OM Browser viewer'):
            om_preview.load(str(self.manifest))
    def test_retired_viewer_names_are_reserved_on_dev_and_edge(self):
        import om_preview
        template = self.manifest.read_text()
        for hostname in (f'browser.{om_core.PREVIEW_DOMAIN}',):
            self.manifest.write_text(template.replace('hostname: ' + om_core.VIEWER_NAME,
                                                     'hostname: ' + hostname))
            with self.subTest(hostname=hostname, role='dev'), \
                    patch.object(om_preview, 'config', return_value={'repos': ['demo']}), \
                    self.assertRaisesRegex(ValueError, 'reserved'):
                om_preview.load(str(self.manifest))


class LocalListRefusalTests(unittest.TestCase):
    """From a sandbox, `deploy list` printed sudo's two lines and then a Python argv."""

    def test_a_refused_sudo_is_one_sentence_naming_where_it_works(self):
        import om_preview
        said = 'sudo: The "no new privileges" flag is set, which prevents sudo from running as root.\nsudo: If sudo...'
        boom = subprocess.CalledProcessError(1, ['sudo', '-n'], stderr=said)
        with patch.object(om_preview, 'run', side_effect=boom):
            with self.assertRaises(ValueError) as e:
                om_preview.local_list()
        msg = str(e.exception)
        self.assertIn('no new privileges', msg)
        self.assertIn('omctl preview list in an owner shell', msg)
        self.assertNotIn("['sudo'", msg)

    def test_any_other_failure_keeps_sudos_words_and_fails(self):
        import om_preview
        boom = subprocess.CalledProcessError(2, ['sudo'], stderr='registry unreadable')
        with patch.object(om_preview, 'run', side_effect=boom), \
             contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(ValueError) as e:
                om_preview.local_list()
        self.assertIn('registry unreadable', err.getvalue())
        self.assertIn('exit 2', str(e.exception))


# Exact answers printed in j3w1/ce-edge CONTRACT.md at commit 6b9de17.
CONTRACT_HOST = 'web.example.com'
CONTRACT_LIST_WIRE = (
    b'{"api_version":"ce-edge/v1","ok":true,"result":{"routes":[{"id":"web.example.com",'
    b'"hostname":"web.example.com","owner":"team","kind":"preview","visibility":"public",'
    b'"target":"192.0.2.1:20000","health_path":"/ready","expires_at":1800007200,'
    b'"certificate":"web.example.com","dns":{"mode":"external"}}],'
    b'"last_verified":{"web.example.com":1800000000}}}'
)
CONTRACT_EMPTY_LIST_WIRE = b'{"api_version":"ce-edge/v1","ok":true,"result":{"routes":[],"last_verified":{}}}'
CONTRACT_SET_WIRE = (
    b'{"api_version":"ce-edge/v1","ok":true,"result":{"changed":"web.example.com",'
    b'"tested":["nginx","gateway"],"undo":"route.undo","after":{"id":"web.example.com",'
    b'"hostname":"web.example.com","owner":"team","kind":"preview","visibility":"public",'
    b'"target":"192.0.2.1:20000","health_path":"/ready","expires_at":1800007200,'
    b'"certificate":"web.example.com","dns":{"mode":"external"}}}}'
)
CONTRACT_CLOSE_WIRE = (
    b'{"api_version":"ce-edge/v1","ok":true,"result":{"changed":"web.example.com",'
    b'"tested":["nginx","gateway"],"undo":"route.undo","after":null}}'
)
CONTRACT_UNDO_WIRE = (
    b'{"api_version":"ce-edge/v1","ok":true,"result":{"changed":"web.example.com",'
    b'"tested":["nginx","gateway"],"undo":"route.undo","after":null}}'
)


def _route_digest(row):
    raw = json.dumps(row, sort_keys=True, separators=(',', ':')).encode('utf-8') + b'\n'
    return hashlib.sha256(raw).hexdigest()


class GatewayContractAndRealAddressTests(unittest.TestCase):
    """ce-edge/v1 contract at 6b9de17: nginx+gateway answers, after checks, real HTTPS probe and guarded undo."""

    def setUp(self):
        import om_preview
        enable_gateway(self)
        self.core = om_core
        self.preview = om_preview
        self.record = {
            'id': 'web',
            'hostname': CONTRACT_HOST,
            'port': 20000,
            'ttl_minutes': 120,
            'health_path': '/ready',
        }
        self.contract_route = json.loads(CONTRACT_SET_WIRE)['result']['after']
        clock = patch.object(om_preview.time, 'time', return_value=1800000000)
        clock.start()
        self.addCleanup(clock.stop)

    def _plan_result(self, *, expires_at=1800007195):
        planned_after = dict(self.contract_route, expires_at=expires_at)
        return {
            'operation': 'route.preview.set',
            'before': None,
            'after': planned_after,
            'undo': 'route.undo',
        }

    def _fake_https(self, *, status=200, header=None, error=None):
        conn = MagicMock()
        if error is not None:
            conn.request.side_effect = error
        else:
            resp = MagicMock()
            resp.status = status
            resp.getheader.side_effect = lambda name: header if name.lower() == 'x-gateway-route' else None
            conn.getresponse.return_value = resp
        return conn

    def test_contract_set_and_close_work_with_6b9de17_answers(self):
        # Set: plan (check=True) + apply (exact CONTRACT.md 6b9de17 wire answer) + real HTTPS check.
        calls = []

        def set_call(op, params, *, check=False):
            calls.append((op, dict(params), check))
            if op == 'route.preview.set' and check:
                return self._plan_result(expires_at=1800007195)
            if op == 'route.preview.set' and not check:
                return self.core.edge_reply(CONTRACT_SET_WIRE)
            raise AssertionError(f'unexpected gateway call: {op} check={check}')

        digest = _route_digest(self.contract_route)
        conn = self._fake_https(status=200, header=digest)
        with patch.object(self.preview, 'DEV_LAN', '192.0.2.1'), \
                patch.object(http.client, 'HTTPSConnection', return_value=conn) as https_cls:
            planned = self.preview.preview_plan(set_call, self.record)
            self.preview.publish(set_call, self.record, planned)

        expected_params = {
            'hostname': CONTRACT_HOST,
            'target': '192.0.2.1:20000',
            'ttl_hours': 2,
            'health_path': '/ready',
        }
        self.assertEqual(calls, [
            ('route.preview.set', expected_params, True),
            ('route.preview.set', expected_params, False),
        ])
        https_cls.assert_called_once()
        self.assertEqual(https_cls.call_args.args[0], CONTRACT_HOST)
        context = https_cls.call_args.kwargs.get('context')
        self.assertIsInstance(context, ssl.SSLContext)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        conn.request.assert_called_once_with('GET', '/ready')
        conn.close.assert_called_once_with()

        # Extra future fields on after stay intact for X-Gateway-Route digest and route.list matching.
        future_route = dict(self.contract_route, note='v2-extra')
        future_set = dict(self.core.edge_reply(CONTRACT_SET_WIRE), after=future_route)
        future_conn = self._fake_https(status=204, header=_route_digest(future_route))
        with patch.object(self.preview, 'DEV_LAN', '192.0.2.1'), \
                patch.object(http.client, 'HTTPSConnection', return_value=future_conn):
            self.preview.publish(lambda op, params, *, check=False: future_set, self.record, planned)

        # Close: exact CONTRACT.md 6b9de17 list + close answers.
        close_calls = []
        list_replies = [
            self.core.edge_reply(CONTRACT_LIST_WIRE),
            self.core.edge_reply(CONTRACT_EMPTY_LIST_WIRE),
        ]

        def close_call(op, params, *, check=False):
            close_calls.append((op, dict(params), check))
            if op == 'route.list':
                return list_replies.pop(0)
            if op == 'route.preview.close' and check:
                return {
                    'operation': 'route.preview.close',
                    'before': dict(self.contract_route),
                    'after': None,
                    'undo': 'route.undo',
                }
            if op == 'route.preview.close' and not check:
                return self.core.edge_reply(CONTRACT_CLOSE_WIRE)
            raise AssertionError(f'unexpected gateway call: {op} check={check}')

        self.assertTrue(self.core.close_preview(close_call, CONTRACT_HOST))
        self.assertEqual(close_calls, [
            ('route.list', {}, False),
            ('route.preview.close', {'hostname': CONTRACT_HOST}, True),
            ('route.preview.close', {'hostname': CONTRACT_HOST}, False),
            ('route.list', {}, False),
        ])

    def test_old_answer_missing_or_different_after_and_wrong_name_are_refused(self):
        planned = self.core.edge_route(self.contract_route)
        good_set = self.core.edge_reply(CONTRACT_SET_WIRE)
        good_close = self.core.edge_reply(CONTRACT_CLOSE_WIRE)

        bad_closes = [
            ('old tested', dict(good_close, tested=['nginx', 'outside'])),
            ('old tested without after', {'changed': CONTRACT_HOST, 'tested': ['nginx', 'outside'], 'undo': 'route.undo'}),
            ('only nginx', dict(good_close, tested=['nginx'])),
            ('missing after', {k: v for k, v in good_close.items() if k != 'after'}),
            ('non-null after route', dict(good_close, after=dict(self.contract_route))),
            ('non-null after false', dict(good_close, after=False)),
            ('wrong name', dict(good_close, changed='other.example.com')),
            ('wrong undo', dict(good_close, undo=None)),
        ]
        for label, reply in bad_closes:
            with self.subTest(kind='close', label=label):
                with self.assertRaises(ValueError):
                    self.core.changed_route(reply, CONTRACT_HOST)

        bad_sets = [
            ('old tested', dict(good_set, tested=['nginx', 'outside'])),
            ('only nginx', dict(good_set, tested=['nginx'])),
            ('missing after', {k: v for k, v in good_set.items() if k != 'after'}),
            ('null after', dict(good_set, after=None)),
            ('wrong name', dict(good_set, changed='other.example.com')),
            ('wrong undo', dict(good_set, undo='other')),
            ('different target', dict(good_set, after=dict(self.contract_route, target='192.0.2.1:20001'))),
            ('different health_path', dict(good_set, after=dict(self.contract_route, health_path='/other'))),
            ('different owner', dict(good_set, after=dict(self.contract_route, owner='other'))),
            ('different hostname in after', dict(good_set, after=dict(
                self.contract_route, id='other.example.com', hostname='other.example.com',
                certificate='other.example.com'))),
            ('different certificate', dict(good_set, after=dict(self.contract_route, certificate='other.example.com'))),
            ('site kind', dict(good_set, after=dict(
                self.contract_route, kind='site', target='192.0.2.1:8080', expires_at=None))),
            ('missing expires_at', dict(good_set, after=dict(self.contract_route, expires_at=None))),
            ('bool expires_at', dict(good_set, after=dict(self.contract_route, expires_at=True))),
            ('missing dns', dict(good_set, after={k: v for k, v in self.contract_route.items() if k != 'dns'})),
        ]
        for label, reply in bad_sets:
            with self.subTest(kind='set', label=label):
                calls = []

                def bad_set_call(op, params, *, check=False):
                    calls.append(op)
                    if op == 'route.preview.set':
                        return reply
                    raise AssertionError(f'should not call {op} after unconfirmed set')

                with patch.object(self.preview, 'DEV_LAN', '192.0.2.1'), \
                        patch.object(http.client, 'HTTPSConnection') as https_cls:
                    with self.assertRaises(ValueError):
                        self.preview.publish(bad_set_call, self.record, planned)
                self.assertEqual(calls, ['route.preview.set'])
                https_cls.assert_not_called()

    def test_failed_real_address_check_undoes_once_when_entry_is_unchanged(self):
        planned = self.core.edge_route(self.contract_route)
        failures = [
            ('cert error', self._fake_https(error=ssl.SSLCertVerificationError('untrusted'))),
            ('timeout', self._fake_https(error=TimeoutError('timed out'))),
            ('http 502', self._fake_https(status=502, header=_route_digest(self.contract_route))),
            ('expired 410', self._fake_https(status=410, header=_route_digest(self.contract_route))),
            ('redirect 302', self._fake_https(status=302, header=_route_digest(self.contract_route))),
            ('missing header', self._fake_https(status=200, header=None)),
            ('wrong digest', self._fake_https(status=200, header='0' * 64)),
        ]
        for label, conn in failures:
            with self.subTest(label=label):
                calls = []

                def call(op, params, *, check=False):
                    calls.append((op, dict(params), check))
                    if op == 'route.preview.set':
                        return self.core.edge_reply(CONTRACT_SET_WIRE)
                    if op == 'route.list':
                        return self.core.edge_reply(CONTRACT_LIST_WIRE)
                    if op == 'route.undo':
                        return self.core.edge_reply(CONTRACT_UNDO_WIRE)
                    raise AssertionError(f'unexpected op {op}')

                with patch.object(self.preview, 'DEV_LAN', '192.0.2.1'), \
                        patch.object(http.client, 'HTTPSConnection', return_value=conn):
                    with self.assertRaises(ValueError) as err:
                        self.preview.publish(call, self.record, planned)
                self.assertEqual(calls, [
                    ('route.preview.set', {
                        'hostname': CONTRACT_HOST, 'target': '192.0.2.1:20000',
                        'ttl_hours': 2, 'health_path': '/ready'}, False),
                    ('route.list', {}, False),
                    ('route.undo', {'hostname': CONTRACT_HOST}, False),
                ])
                self.assertIn('undone', str(err.exception).lower())

        # Undo restoring a prior route reports restoration clearly and still refuses publication.
        prior_route = dict(self.contract_route, target='192.0.2.1:20001', expires_at=1800003600)
        restored_calls = []

        def call_restored(op, params, *, check=False):
            restored_calls.append(op)
            if op == 'route.preview.set':
                return self.core.edge_reply(CONTRACT_SET_WIRE)
            if op == 'route.list':
                return self.core.edge_reply(CONTRACT_LIST_WIRE)
            if op == 'route.undo':
                return {'changed': CONTRACT_HOST, 'tested': ['nginx', 'gateway'],
                        'undo': 'route.undo', 'after': prior_route}
            raise AssertionError(f'unexpected op {op}')

        with patch.object(self.preview, 'DEV_LAN', '192.0.2.1'), \
                patch.object(http.client, 'HTTPSConnection', return_value=self._fake_https(status=503)):
            with self.assertRaises(ValueError) as err:
                self.preview.publish(call_restored, self.record, planned)
        self.assertEqual(restored_calls, ['route.preview.set', 'route.list', 'route.undo'])
        self.assertIn('restored the previous route', str(err.exception).lower())

        # Undo failure or unconfirmed undo reply: attempted exactly once, never retried, reported as unknown.
        for label, undo_outcome in [
            ('undo transport error', ValueError('Gateway outcome unknown. Read back routes before retrying.')),
            ('undo old tested', {'changed': CONTRACT_HOST, 'tested': ['nginx', 'outside'], 'undo': 'route.undo', 'after': None}),
            ('undo missing after', {'changed': CONTRACT_HOST, 'tested': ['nginx', 'gateway'], 'undo': 'route.undo'}),
            ('undo unchanged after', {'changed': CONTRACT_HOST, 'tested': ['nginx', 'gateway'],
                                      'undo': 'route.undo', 'after': dict(self.contract_route)}),
        ]:
            with self.subTest(undo_outcome=label):
                calls = []
                conn = self._fake_https(error=TimeoutError('timed out'))

                def call_unknown(op, params, *, check=False):
                    calls.append(op)
                    if op == 'route.preview.set':
                        return self.core.edge_reply(CONTRACT_SET_WIRE)
                    if op == 'route.list':
                        return self.core.edge_reply(CONTRACT_LIST_WIRE)
                    if op == 'route.undo':
                        if isinstance(undo_outcome, BaseException):
                            raise undo_outcome
                        return undo_outcome
                    raise AssertionError(f'unexpected op {op}')

                with patch.object(self.preview, 'DEV_LAN', '192.0.2.1'), \
                        patch.object(http.client, 'HTTPSConnection', return_value=conn):
                    with self.assertRaises(ValueError) as err:
                        self.preview.publish(call_unknown, self.record, planned)
                self.assertEqual(calls, ['route.preview.set', 'route.list', 'route.undo'])
                self.assertIn('unknown', str(err.exception).lower())

        # Already-expired preview (expires_at <= now): refused and undone once even if HTTPS would return 200.
        for now in (1800007200, 1800007201):
            with self.subTest(expired_at_now=now):
                calls = []

                def call_expired(op, params, *, check=False):
                    calls.append(op)
                    if op == 'route.preview.set':
                        return self.core.edge_reply(CONTRACT_SET_WIRE)
                    if op == 'route.list':
                        return self.core.edge_reply(CONTRACT_LIST_WIRE)
                    if op == 'route.undo':
                        return self.core.edge_reply(CONTRACT_UNDO_WIRE)
                    raise AssertionError(f'unexpected op {op}')

                with patch.object(self.preview, 'DEV_LAN', '192.0.2.1'), \
                        patch.object(self.preview.time, 'time', return_value=now), \
                        patch.object(http.client, 'HTTPSConnection') as https_cls:
                    with self.assertRaises(ValueError) as err:
                        self.preview.publish(call_expired, self.record, planned)
                https_cls.assert_not_called()
                self.assertEqual(calls, ['route.preview.set', 'route.list', 'route.undo'])
                self.assertIn('already expired', str(err.exception).lower())
                self.assertIn('undone', str(err.exception).lower())

    def test_failed_real_address_check_skips_undo_when_changed_absent_or_unreadable(self):
        planned = self.core.edge_route(self.contract_route)
        changed_expiry = dict(self.contract_route, expires_at=1800007201)
        changed_target = dict(self.contract_route, target='192.0.2.1:20001')
        changed_path = dict(self.contract_route, health_path='/other')

        cases = [
            ('expiry changed', {'routes': [changed_expiry], 'last_verified': {CONTRACT_HOST: 1800000000}}, 'changed'),
            ('target changed', {'routes': [changed_target], 'last_verified': {CONTRACT_HOST: 1800000000}}, 'changed'),
            ('health_path changed', {'routes': [changed_path], 'last_verified': {CONTRACT_HOST: 1800000000}}, 'changed'),
            ('extra field changed', {
                'routes': [dict(self.contract_route, note='v2-changed')],
                'last_verified': {CONTRACT_HOST: 1800000000},
            }, 'changed'),
            ('absent from list', self.core.edge_reply(CONTRACT_EMPTY_LIST_WIRE), 'no longer present'),
            ('list unreadable error', ValueError('Gateway outcome unknown.'), 'unknown'),
            ('list malformed', {'routes': [self.contract_route], 'last_verified': {}}, 'unknown'),
            ('list duplicate host', {
                'routes': [self.contract_route, dict(self.contract_route)],
                'last_verified': {CONTRACT_HOST: 1800000000},
            }, 'unknown'),
        ]
        for label, list_outcome, expected_word in cases:
            with self.subTest(label=label):
                calls = []
                conn = self._fake_https(status=200, header='stale')

                def call(op, params, *, check=False):
                    calls.append(op)
                    if op == 'route.preview.set':
                        return self.core.edge_reply(CONTRACT_SET_WIRE)
                    if op == 'route.list':
                        if isinstance(list_outcome, BaseException):
                            raise list_outcome
                        return list_outcome
                    raise AssertionError(f'must not call {op} for case {label}')

                with patch.object(self.preview, 'DEV_LAN', '192.0.2.1'), \
                        patch.object(http.client, 'HTTPSConnection', return_value=conn):
                    with self.assertRaises(ValueError) as err:
                        self.preview.publish(call, self.record, planned)
                self.assertEqual(calls, ['route.preview.set', 'route.list'])
                self.assertIn('no undo', str(err.exception).lower())
                self.assertIn(expected_word, str(err.exception).lower())

    def test_unconfirmed_preview_is_never_reported_as_published(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            root = home / 'dev' / 'demo'
            (root / '.ce').mkdir(parents=True)
            manifest = root / '.ce' / 'deploy.yaml'
            host = f'demo.{om_core.PREVIEW_DOMAIN}'
            manifest.write_text('\n'.join([
                'schema_version: 1',
                'project: demo',
                'deployment:',
                '  id: demo',
                '  type: ephemeral',
                f'  target: {self.core.DEV_HOST}',
                f'  hostname: {host}',
                '  port: 20001',
                '  ttl_minutes: 120',
                '  health_path: /ready',
                '  working_directory: .',
                '  command: [python, app.py]',
                '  access: public',
                '',
            ]))
            after_row = {
                'id': host, 'hostname': host, 'owner': 'team', 'kind': 'preview',
                'visibility': 'public', 'target': '192.0.2.1:20001', 'health_path': '/ready',
                'expires_at': 1800007200, 'certificate': om_core.PREVIEW_DOMAIN, 'dns': {'mode': 'external'},
            }
            plan_reply = {
                'operation': 'route.preview.set', 'before': None,
                'after': dict(after_row, expires_at=1800007195), 'undo': 'route.undo',
            }
            set_reply = {'changed': host, 'tested': ['nginx', 'gateway'], 'undo': 'route.undo', 'after': after_row}
            undo_reply = {'changed': host, 'tested': ['nginx', 'gateway'], 'undo': 'route.undo', 'after': None}

            for label, set_override, list_reply, https_conn, expected_ops in [
                ('real address mismatch with undo',
                 set_reply,
                 {'routes': [after_row], 'last_verified': {host: 1800000000}},
                 self._fake_https(status=200, header='wrong'),
                 [('route.preview.set', True), ('route.preview.set', False), ('route.list', False), ('route.undo', False)]),
                ('real address cert error and unreadable list',
                 set_reply,
                 ValueError('Gateway outcome unknown.'),
                 self._fake_https(error=ssl.SSLCertVerificationError('bad cert')),
                 [('route.preview.set', True), ('route.preview.set', False), ('route.list', False)]),
                ('old gateway set answer refused before probe',
                 dict(set_reply, tested=['nginx', 'outside']),
                 None,
                 self._fake_https(status=200, header=_route_digest(after_row)),
                 [('route.preview.set', True), ('route.preview.set', False)]),
            ]:
                with self.subTest(label=label):
                    edge_ops = []
                    local_cmds = []

                    def fake_edge(op, params, *, check=False):
                        edge_ops.append((op, check))
                        if op == 'route.preview.set' and check:
                            return plan_reply
                        if op == 'route.preview.set' and not check:
                            return set_override
                        if op == 'route.list':
                            if isinstance(list_reply, BaseException):
                                raise list_reply
                            return list_reply
                        if op == 'route.undo':
                            return undo_reply
                        raise AssertionError(f'unexpected op {op}')

                    with patch.object(self.core, 'HOME', home), \
                            patch.object(self.preview, 'DEV_LAN', '192.0.2.1'), \
                            patch.object(self.preview, 'config', return_value={'repos': ['demo']}), \
                            patch.object(self.preview, 'require_host'), \
                            patch('os.geteuid', return_value=os.getuid()):
                        record = self.preview.load(str(manifest))

                        def fake_run(args, **kw):
                            local_cmds.append(list(args))
                            if 'apply' in args:
                                return subprocess.CompletedProcess(args, 0, stdout=json.dumps(record))
                            return subprocess.CompletedProcess(args, 0, stdout='')

                        out, err = io.StringIO(), io.StringIO()
                        with patch.object(self.preview, 'edge_call', side_effect=fake_edge), \
                                patch.object(self.preview, 'run', side_effect=fake_run), \
                                patch.object(http.client, 'HTTPSConnection', return_value=https_conn), \
                                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                            with self.assertRaises(ValueError):
                                self.preview.deploy_main(['apply', str(manifest)])

                    self.assertEqual(edge_ops, expected_ops)
                    self.assertEqual(out.getvalue(), '')
                    self.assertIn('Publication did not complete', err.getvalue())
                    self.assertTrue(any('remove' in cmd and 'demo' in cmd for cmd in local_cmds))

            # A local cleanup timeout after an unknown undo must report cleanup failure and keep the original error.
            def fake_edge_unknown_undo(op, params, *, check=False):
                if op == 'route.preview.set' and check:
                    return plan_reply
                if op == 'route.preview.set' and not check:
                    return set_reply
                if op == 'route.list':
                    return {'routes': [after_row], 'last_verified': {host: 1800000000}}
                if op == 'route.undo':
                    raise ValueError('Gateway outcome unknown. Read back routes before retrying.')
                raise AssertionError(f'unexpected op {op}')

            with patch.object(self.core, 'HOME', home), \
                    patch.object(self.preview, 'DEV_LAN', '192.0.2.1'), \
                    patch.object(self.preview, 'config', return_value={'repos': ['demo']}), \
                    patch.object(self.preview, 'require_host'), \
                    patch('os.geteuid', return_value=os.getuid()):
                record = self.preview.load(str(manifest))

                def fake_run_timeout(args, **kw):
                    if 'apply' in args:
                        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(record))
                    raise subprocess.TimeoutExpired(args, 150)

                out, err = io.StringIO(), io.StringIO()
                with patch.object(self.preview, 'edge_call', side_effect=fake_edge_unknown_undo), \
                        patch.object(self.preview, 'run', side_effect=fake_run_timeout), \
                        patch.object(http.client, 'HTTPSConnection',
                                     return_value=self._fake_https(status=200, header='wrong')), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    with self.assertRaises(ValueError) as preserved:
                        self.preview.deploy_main(['apply', str(manifest)])

            self.assertEqual(out.getvalue(), '')
            self.assertIn('LOCAL CLEANUP FAILED', err.getvalue())
            self.assertIn('unknown', str(preserved.exception).lower())

    def test_publish_and_close_preview_serialize_so_completed_close_cannot_be_reversed(self):
        import om_admin_fam_edge as admin_edge
        from test_admin_edge import EDGE, KEY

        host = f'smoke.{om_core.PREVIEW_DOMAIN}'
        route = dict(self.contract_route, id=host, hostname=host, target='192.0.2.1:20000',
                     certificate=om_core.PREVIEW_DOMAIN)
        planned = self.core.edge_route(route)
        record = dict(self.record, hostname=host)

        for closer_kind in ('close_preview', 'admin_edge_step'):
            with self.subTest(closer_kind=closer_kind):
                gate_lock = threading.Lock()
                routes = {}
                previous = {}
                events = []
                publish_listed = threading.Event()
                close_started = threading.Event()
                publish_errors = []
                close_results = []
                close_errors = []

                def stateful_gateway(actor):
                    def call(op, params, *, check=False):
                        with gate_lock:
                            events.append((actor, op, check))
                            if op == 'route.preview.set' and not check:
                                previous[host] = routes.get(host)
                                routes[host] = dict(route)
                                return {
                                    'changed': host, 'tested': ['nginx', 'gateway'],
                                    'undo': 'route.undo', 'after': dict(route),
                                }
                            if op == 'route.list':
                                snapshot = {
                                    'routes': [dict(v) for v in routes.values()],
                                    'last_verified': {k: 1800000000 for k in routes},
                                }
                            elif op == 'route.preview.close' and check:
                                if host not in routes:
                                    raise ValueError('no route')
                                return {
                                    'operation': 'route.preview.close', 'before': dict(routes[host]),
                                    'after': None, 'undo': 'route.undo',
                                }
                            elif op == 'route.preview.close' and not check:
                                if host not in routes:
                                    raise ValueError('no route')
                                previous[host] = routes.pop(host)
                                return {
                                    'changed': host, 'tested': ['nginx', 'gateway'],
                                    'undo': 'route.undo', 'after': None,
                                }
                            elif op == 'route.undo' and not check:
                                # Exact 6b9de17 single-slot undo: reverses whatever wrote most recently.
                                prior = previous.get(host)
                                previous[host] = routes.get(host)
                                if prior is None:
                                    routes.pop(host, None)
                                else:
                                    routes[host] = dict(prior)
                                return {
                                    'changed': host, 'tested': ['nginx', 'gateway'],
                                    'undo': 'route.undo', 'after': None if prior is None else dict(prior),
                                }
                            else:
                                raise AssertionError(f'unexpected gateway call: {actor} {op} check={check}')
                        if actor == 'publish' and op == 'route.list':
                            # Snapshot was taken first; now wake the closer and wait until it contends on the lock.
                            publish_listed.set()
                            close_started.wait(timeout=5)
                            threading.Event().wait(0.05)
                        return snapshot
                    return call

                conn = self._fake_https(error=socket.gaierror(socket.EAI_NONAME, 'dns failed'))

                def run_publish():
                    try:
                        self.preview.publish(stateful_gateway('publish'), record, planned)
                    except ValueError as err:
                        publish_errors.append(err)

                def run_close():
                    self.assertTrue(publish_listed.wait(timeout=5))
                    close_started.set()
                    try:
                        if closer_kind == 'close_preview':
                            close_results.append(self.core.close_preview(stateful_gateway('close'), host))
                        else:
                            step = {
                                'capability': 'edge.preview.remove',
                                'args': {'id': host},
                                'facts': admin_edge.facts_for('edge.preview.remove', {'id': host}, EDGE),
                            }
                            close_results.append(admin_edge.edge_step(step, KEY))
                    except BaseException as err:
                        close_errors.append(err)

                fake_session = MagicMock()
                fake_session.__enter__.return_value = stateful_gateway('admin_close')
                fake_session.__exit__.return_value = False
                with patch.object(self.preview, 'DEV_LAN', '192.0.2.1'), \
                        patch.object(http.client, 'HTTPSConnection', return_value=conn), \
                        patch.object(admin_edge, 'Session', return_value=fake_session):
                    t_pub = threading.Thread(target=run_publish)
                    t_close = threading.Thread(target=run_close)
                    t_pub.start()
                    t_close.start()
                    t_pub.join(timeout=10)
                    t_close.join(timeout=10)

                self.assertFalse(t_pub.is_alive())
                self.assertFalse(t_close.is_alive())

                self.assertEqual(close_errors, [])
                self.assertEqual(len(publish_errors), 1)
                self.assertIn('undone', str(publish_errors[0]).lower())
                self.assertEqual(routes, {}, 'completed close/undo must never reopen the public route')
                publish_ops = [e for e in events if e[0] == 'publish']
                close_ops = [e for e in events if e[0] != 'publish']
                self.assertEqual(publish_ops, [
                    ('publish', 'route.preview.set', False),
                    ('publish', 'route.list', False),
                    ('publish', 'route.undo', False),
                ])
                # Close waited for the shared lock until after publish finished undo, then observed absence.
                self.assertEqual(events[:3], publish_ops)
                self.assertEqual(len(close_ops), 1)
                self.assertEqual(close_ops[0][1], 'route.list')
                if closer_kind == 'close_preview':
                    self.assertEqual(close_results, [False])
                else:
                    self.assertEqual(close_results[0]['verdict'], 'Preview already absent.')

    def test_edge_preview_lock_fails_closed_when_missing_symlink_unsafe_or_busy(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            missing = base / 'missing.lock'
            with self.assertRaisesRegex(ValueError, 'unavailable'):
                with self.core.edge_preview_lock(timeout=0.05, path=missing):
                    self.fail('missing lock must refuse')

            created = self.core.ensure_edge_preview_lock(base / 'shared.lock')
            self.assertEqual(created.stat().st_mode & 0o777, 0o644)

            link = base / 'link.lock'
            link.symlink_to(created)
            with self.assertRaisesRegex(ValueError, 'unavailable'):
                with self.core.edge_preview_lock(timeout=0.05, path=link):
                    self.fail('symlink lock must refuse')

            writable = base / 'writable.lock'
            writable.write_text('')
            os.chmod(writable, 0o664)
            with self.assertRaisesRegex(ValueError, 'unsafe'):
                with self.core.edge_preview_lock(timeout=0.05, path=writable):
                    self.fail('group-writable lock must refuse')

            with patch.object(self.core, '_EDGE_PREVIEW_LOCK_UIDS', (-1,)):
                with self.assertRaisesRegex(ValueError, 'unsafe'):
                    with self.core.edge_preview_lock(timeout=0.05, path=created):
                        self.fail('wrong owner lock must refuse')

            with self.core.edge_preview_lock(timeout=0.1, path=created):
                with self.assertRaises(self.core.LockBusy):
                    with self.core.edge_preview_lock(timeout=0.05, path=created):
                        self.fail('contended lock must raise LockBusy')

        tmpfiles = (support.ROOT / 'kit/templates/om-admin.tmpfiles').read_text()
        self.assertIn('f /run/om-preview-edge.lock 0644 root root -\n', tmpfiles)

    def test_admin_edge_preview_remove_admits_under_read_only_run_and_executes_read_only_lock(self):
        import om_admin as adm
        import om_admin_credential as cred
        import om_admin_exec as ex
        import om_admin_store as st
        from test_admin import Clock, OWNER_TG, REGISTERED, Relay, Runner, SERVED_BASE
        from test_admin_edge import CLOSE, CLOSED, CLOSE_PLAN, EDGE, FakeSsh, KEY, LIST, MESSAGE, OWNER, ROUTE, listing

        host = f'smoke.{om_core.PREVIEW_DOMAIN}'
        route = dict(ROUTE, id=host, hostname=host, certificate=om_core.PREVIEW_DOMAIN)

        def removal_answers():
            return {LIST: [listing(route), listing()],
                    CLOSE: [dict(CLOSE_PLAN, before=route), dict(CLOSED, changed=host)]}

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            store = st.Store(base / 'admin', base / 'anchor/instance')
            store.init()
            store.update_state(lambda s: s.update(setup={'at': '2026-10-05T00:00:00+00:00', 'by': 'owner',
                                                         'journal': 'j-test', 'release': '4.0.0'}, mode='normal'))
            policy_path = base / 'admin.json'
            policy_path.write_text(json.dumps({'owner': dict(OWNER, login=om_core.GITHUB_USER), 'edge': EDGE}))
            clock, inner_relay, runner = Clock(), Relay(), Runner()

            def relay(req):
                reply = inner_relay(req)
                return {'ok': True, 'message': dict(MESSAGE)} if req.get('op') == 'ingress.get' else reply

            lock_path = self.core.ensure_edge_preview_lock(base / 'om-preview-edge.lock')
            real_open = os.open

            def read_only_lock_open(path, flags, *args, **kwargs):
                if os.fspath(path) == str(lock_path) and (flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)):
                    raise OSError(errno.EROFS, 'Read-only file system', os.fspath(path))
                return real_open(path, flags, *args, **kwargs)

            import om_telegram_relay as telegram
            with patch.object(adm, 'POLICY', policy_path), \
                    patch.object(adm.c, 'config', return_value={'repos': REGISTERED}), \
                    patch.object(st, 'boottime_ns', side_effect=clock), \
                    patch.object(adm, 'owner_telegram_id', return_value=OWNER_TG), \
                    patch.object(telegram, 'SERVED_BASE', SERVED_BASE, create=True), \
                    patch.object(st, 'boot_id', return_value='boot-1'), \
                    patch.object(adm, 'PACMAN_LOCK', base / 'db.lck'), \
                    patch.object(self.core, 'EDGE_PREVIEW_LOCK', lock_path), \
                    patch.object(os, 'open', side_effect=read_only_lock_open):
                admin = adm.Admin(store, registered=list(REGISTERED), relay=relay, runner=runner,
                                  now_ns=clock, wall=lambda: 1790003600)
                admin.ctx['store'] = store
                who = {'kind': 'admission', 'peer': 'owner', 'unit': None, 'scope': None}
                req = support.named({'v': 3, 'capability': 'edge.preview.remove', 'args': {'id': host},
                                     'source': {'kind': 'telegram'}})
                reply = admin.request(req, who)
                op = store.read(reply['op']['id'])
                self.assertEqual(op['state'], 'running')
                self.assertTrue(any(a[0] == 'systemd-run' for a in runner.argvs))

                unit, n = op['steps'][-1]['unit'], op['steps'][-1]['n']
                instructions = json.loads(cred.deliver(unit, 'step', store))
                fake = FakeSsh(removal_answers())
                with tempfile.TemporaryDirectory() as step_tmp, fake.installed(step_tmp):
                    result = ex.run_step(instructions, lambda name: KEY if name == 'gateway-key' else self.fail(name))
                self.assertEqual(result['verdict'], 'Preview removed.')

                # If the lock file is missing on a read-only mount, the executor fails closed before dispatch.
                lock_path.unlink()
                intent = {'dispatched': False}
                tok = ex.DISPATCH.set(intent)
                try:
                    fake_missing = FakeSsh(removal_answers())
                    with tempfile.TemporaryDirectory() as step_tmp, fake_missing.installed(step_tmp):
                        with self.assertRaises(ex.StepError) as err:
                            ex.run_step(instructions, lambda name: KEY if name == 'gateway-key' else self.fail(name))
                    self.assertEqual(err.exception.code, 'gateway')
                    self.assertFalse(intent['dispatched'])
                    self.assertEqual(fake_missing.calls, [])
                finally:
                    ex.DISPATCH.reset(tok)


class GatewayCallRefusalWithoutGatewayTests(unittest.TestCase):
    """os#2 c1: gateway calls fail closed before any SSH/subprocess connection when no gateway is configured."""

    def test_edge_call_and_preview_operations_refuse_before_connection_without_gateway(self):
        import om_preview

        record = {
            'hostname': f'demo.{om_core.PREVIEW_DOMAIN}',
            'port': 20001,
            'owner': om_core.OWNER,
            'ttl_minutes': 120,
            'expires_at': 2000000000,
            'health_path': '/health',
        }
        for enabled, edge_host in ((False, ''), (False, GATEWAY), (True, '')):
            deploy = dict(om_core._DEPLOY, gateway=dict(om_core._DEPLOY['gateway'], enabled=enabled, host=edge_host))
            with self.subTest(enabled=enabled, edge_host=edge_host), \
                    patch.object(om_core, '_DEPLOY', deploy), \
                    patch.object(om_core, 'EDGE_HOST', edge_host), \
                    patch.object(om_preview, 'edge_preview_lock', contextlib.nullcontext), \
                    patch.object(om_core.subprocess, 'Popen', side_effect=AssertionError('connection attempted')) as popen:
                for call in (
                    lambda: om_core.edge_call('route.list', {}),
                    lambda: om_core.edge_routes(om_core.edge_call),
                    lambda: om_core.close_preview(om_core.edge_call, record['hostname']),
                    lambda: om_preview.preview_plan(om_core.edge_call, record),
                    lambda: om_preview.publish(om_core.edge_call, record, {}),
                ):
                    with self.assertRaisesRegex(ValueError, 'No gateway is configured'):
                        call()
                popen.assert_not_called()

    def test_doctor_and_net_probes_report_not_configured_without_gateway(self):
        import om_doctor
        from omctl import net_probes as probes

        sudo_hint = 'not inspected under sudo; run without sudo'
        for enabled, edge_host in ((False, ''), (False, GATEWAY), (True, '')):
            deploy = dict(om_core._DEPLOY, gateway=dict(om_core._DEPLOY['gateway'], enabled=enabled, host=edge_host))
            with self.subTest(enabled=enabled, edge_host=edge_host), \
                    patch.object(om_core, '_DEPLOY', deploy), \
                    patch.object(om_core, 'EDGE_HOST', edge_host), \
                    patch.object(om_doctor, 'edge_ssh_unavailable_for_root', return_value=sudo_hint), \
                    patch.object(probes, 'edge_ssh_unavailable_for_root', return_value=sudo_hint), \
                    patch.object(probes, '_gateway_identity_readable', return_value=True), \
                    patch.object(probes, '_run', side_effect=AssertionError('preview list attempted')), \
                    patch.object(om_core.subprocess, 'Popen', side_effect=AssertionError('connection attempted')) as popen:
                rows = om_doctor.edge_rows()
                self.assertEqual(rows, [('INFO', 'edge:reachable', 'not configured')])
                row = {'check': 'edge:reachable', 'level': 'INFO', 'detail': 'not configured'}
                self.assertEqual(om_doctor.category(row), 'info')
                self.assertIsNone(om_doctor.remedy(row, False))

                edge_probe = probes.edge_checks()
                self.assertEqual((edge_probe.level, edge_probe.summary, edge_probe.data),
                                 (probes.INFO, 'not configured', {'link': 'unconfigured'}))

                preview_probe = probes.previews()
                self.assertEqual((preview_probe.level, preview_probe.summary, preview_probe.data),
                                 (probes.INFO, 'not configured', {'local': [], 'edge': []}))
                popen.assert_not_called()

        # When a gateway IS configured, the sudo hint precedes the gateway call.
        enabled_deploy = dict(om_core._DEPLOY, gateway=dict(om_core._DEPLOY['gateway'], enabled=True, host=GATEWAY))
        with patch.object(om_core, '_DEPLOY', enabled_deploy), \
                patch.object(om_core, 'EDGE_HOST', GATEWAY), \
                patch.object(om_doctor, 'edge_ssh_unavailable_for_root', return_value=sudo_hint), \
                patch.object(probes, 'edge_ssh_unavailable_for_root', return_value=sudo_hint), \
                patch.object(om_core.subprocess, 'Popen', side_effect=AssertionError('connection attempted')) as popen:
            self.assertEqual(om_doctor.edge_rows(), [('NOT_TESTED', 'edge:reachable', sudo_hint)])
            edge_probe = probes.edge_checks()
            self.assertEqual((edge_probe.level, edge_probe.summary), (probes.NA, sudo_hint))
            popen.assert_not_called()

    def test_edge_call_reaches_transport_identically_when_gateway_enabled(self):

        class _TransportReached(RuntimeError):
            pass

        deploy = dict(om_core._DEPLOY, gateway=dict(om_core._DEPLOY['gateway'], enabled=True, host=GATEWAY))
        with patch.object(om_core, '_DEPLOY', deploy), \
                patch.object(om_core, 'EDGE_HOST', GATEWAY), \
                patch.object(om_core.subprocess, 'Popen', side_effect=_TransportReached) as popen:
            with self.assertRaises(_TransportReached):
                om_core.edge_call('route.list', {})
        popen.assert_called_once()
        self.assertEqual(popen.call_args.args[0], om_core.EDGE_SSH)


if __name__ == '__main__':
    unittest.main()
