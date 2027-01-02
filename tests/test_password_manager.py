"""The Password Manager's Infisical layer (om_password_manager): catalog schema 4, exact values, names, discovery and
verified writes. The CLI is om_pm_cli's (tests/test_pm_cli.py); the broker client both share is om_pm_api.call.

Since PES #149 the broker serves pm.* from the local store (tests/test_pm_store.py). The 4.4 Infisical code stays for
adoption, sync and Hermes's root rows, and is tested here as they call it: discover(), resolve_name() and
read_field(), and the journaled write().

Mocked: an in-memory Infisical (FakeInfisical) that applies the server's edge trimming and answers only the calls
the Password Manager may make; any other call fails the test. No network, no live catalog or bootstrap, no
Telegram. Accounts, values and project ids are synthetic.
"""
import support  # noqa: F401  (first: guards pwd and the network)
import base64
import copy
import datetime
import hashlib
import hmac
import io
import itertools
import json
import os
import pathlib
import re
import socket
import stat
import struct
import sys
import tempfile
import types
import unittest
import urllib.error
import urllib.parse
import uuid
from unittest.mock import Mock, patch

import om_context
import om_password_manager as pm
import om_pm_api as api
import om_pm_cli as cli
import om_secrets as s
import om_secrets_broker as b
import om_secrets_setup as setup
from test_secrets_admission import DOMAINS, RECOVERY, live_shaped, v3
from test_secrets import HYGIENE_SENTINEL, assert_clean_chain

ROOT = pathlib.Path(__file__).resolve().parents[1]
PROJECT = '00000000-0000-0000-0000-0000000000a7'
SENTINEL = 'synthetic-sentinel-value-7Q'
COMMENT = 'synthetic-comment-not-for-output'
OWNER = 'ORDINARY LOGIN SESSION — PRIVILEGES NOT TESTED'
AGENT = 'CE ADMIN AGENT — FULL OWNER PRIVILEGE'
ORCA = 'ORCA CONFINED — ACTIVATION PENDING'
CODING = 'CE CODING SANDBOX'
CONTROLLER = 'CE BROWSER CONTROLLER'
BROWSER = 'CE BROWSER'
DEMO = '/personal/example/demo/'
DEMO_PARTS = ('personal', 'example', 'demo')


def pm_catalog(environments=('prod', 'dev'), schema=4):
    c = v3()
    c['schema_version'] = schema
    if environments is not None:
        c['password_manager'] = {'project_id': PROJECT, 'environments': list(environments)}
    return c


def fake_pyotp():
    """A stand-in for python-pyotp (not installed here): RFC 6238 TOTP, HMAC-SHA1, 6 digits, 30 s. The real
    library is checked against the same RFC vectors in scratch (impl-b3b report)."""
    mod = types.ModuleType('pyotp')

    class TOTP:
        def __init__(self, secret, digits=6, interval=30):
            self.secret, self.digits, self.interval = secret, digits, interval

        def at(self, for_time, counter_offset=0):
            stamp = for_time.timestamp() if isinstance(for_time, datetime.datetime) else int(for_time)
            key = base64.b32decode(self.secret + '=' * (-len(self.secret) % 8))
            mac = hmac.new(key, struct.pack('>Q', int(stamp // self.interval) + counter_offset), hashlib.sha1).digest()
            offset = mac[-1] & 0x0f
            return str((struct.unpack('>I', mac[offset:offset + 4])[0] & 0x7fffffff) % 10 ** self.digits).zfill(self.digits)
    mod.TOTP = TOTP
    return mod


#: RFC 6238 appendix B (SHA-1, seed "12345678901234567890"), last six digits: (time, code).
RFC6238_SEED = base64.b32encode(b'12345678901234567890').decode()
RFC6238 = ((59, '287082'), (1111111109, '081804'), (1111111111, '050471'), (1234567890, '005924'),
           (2000000000, '279037'), (20000000000, '353130'))


# ---------- an in-memory Infisical ----------

#: What JavaScript's String.prototype.trim removes: WhiteSpace and LineTerminator.
JS_SPACE = frozenset('\t\n\v\f\r \u00a0\u1680\u2028\u2029\u202f\u205f\u3000\ufeff'
                     + ''.join(chr(c) for c in range(0x2000, 0x200b)))


def js_trim(value):
    start, end = 0, len(value)
    while start < end and value[start] in JS_SPACE:
        start += 1
    while end > start and value[end - 1] in JS_SPACE:
        end -= 1
    return value[start:end]


def server_transform(value):
    """secret-router.ts: val.at(-1) === "\\n" ? `${val.trim()}\\n` : val.trim()"""
    return js_trim(value) + '\n' if value[-1:] == '\n' else js_trim(value)


class FakeInfisical:
    """One project with environments of folders and shared secrets with versions. Answers exactly the calls the
    Password Manager is allowed to make, and raises AssertionError for any other."""

    def __init__(self, environments=('prod', 'dev')):
        self.ids = itertools.count(1)
        self.envs = {e: {'folders': {'/': 'root-' + e}, 'secrets': {}} for e in environments}
        self.calls = []
        self.faults = []

    # seeding
    def mkdir(self, env, path):
        parts = path.strip('/').split('/') if path.strip('/') else []
        for i in range(1, len(parts) + 1):
            self.envs[env]['folders'].setdefault('/' + '/'.join(parts[:i]), 'folder-' + str(next(self.ids)))

    def put(self, env, path, key, stored, version=1, kind='shared'):
        self.mkdir(env, path)
        self.envs[env]['secrets'][(path, key)] = {'value': stored, 'version': version, 'kind': kind,
                                                  'id': 'secret-' + str(next(self.ids))}

    def account(self, parts=DEMO_PARTS, env='prod', password=None, totp=None, **fields):
        record = {'schema_version': 1, 'id': str(uuid.uuid4()), 'label': 'Demo', 'service': parts[1],
                  'origins': ['https://example.com'], 'auth': 'password', 'username': 'demo-user', 'totp_auto': False}
        record.update(fields)
        record = {k: v for k, v in record.items() if v is not None}
        path = '/' + '/'.join(parts)
        self.put(env, path, 'ACCOUNT', pm.encode(pm.canonical(record)))
        if password is not None:
            self.put(env, path, 'PASSWORD', pm.encode(password))
        if totp is not None:
            self.put(env, path, 'TOTP_SEED', pm.encode(totp))
        return record

    def stored(self, path, key, env='prod'):
        item = self.envs[env]['secrets'].get((path, key))
        return None if item is None else item['value']

    def version(self, path, key, env='prod'):
        return self.envs[env]['secrets'][(path, key)]['version']

    def fault(self, match, kind, then=None, times=1):
        self.faults.append({'match': match, 'kind': kind, 'then': then, 'times': times})

    # the API
    def send(self, method, path, body=None):
        split = urllib.parse.urlsplit(path)
        route = split.path
        query = {k: v[0] for k, v in urllib.parse.parse_qs(split.query, keep_blank_values=True).items()}
        self.calls.append((method, route, query, copy.deepcopy(body)))
        for fault in list(self.faults):
            if fault['match'](method, route, query, body):
                fault['times'] -= 1
                if fault['times'] <= 0:
                    self.faults.remove(fault)
                kind = fault['kind']
                if kind.startswith('status:'):
                    raise s.VaultStatus(int(kind[7:]))
                if kind == 'lost':
                    raise s.VaultLost()
                if kind == 'approval':
                    return {'approval': {'id': 'synthetic-approval'}}
                result = self.dispatch(method, route, query, body)
                if fault['then']:
                    fault['then'](self)
                if kind == 'lost_after':
                    raise s.VaultLost()
                return result
        return self.dispatch(method, route, query, body)

    def env(self, environment, project):
        assert project == PROJECT, 'a call outside the Password Manager project'
        if environment not in self.envs:
            raise s.VaultStatus(404)
        return self.envs[environment]

    def dispatch(self, method, route, q, body):
        secret = re.fullmatch(r'/api/v4/secrets/([^/]+)', route)
        folder_id = re.fullmatch(r'/api/v2/folders/([^/]+)', route)
        if method == 'GET' and route == '/api/v2/folders':
            e = self.env(q['environment'], q['projectId'])
            base = q['path'].rstrip('/') or '/'
            if base not in e['folders']:
                return {'folders': []}           # an unknown base is [], not 404
            out = []
            for path, fid in e['folders'].items():
                if path in ('/', base):
                    continue
                parent = path.rsplit('/', 1)[0] or '/'
                inside = path.startswith(base.rstrip('/') + '/')
                if (q['recursive'] == 'true' and inside) or (q['recursive'] == 'false' and parent == base):
                    out.append({'id': fid, 'name': path.rsplit('/', 1)[1], 'parentId': e['folders'][parent],
                                'version': 1, 'isReserved': False, 'relativePath': path[len(base.rstrip('/')):]})
            return {'folders': out}
        if method == 'GET' and route == '/api/v4/secrets':
            assert (q['type'], q['expandSecretReferences'], q['includeImports'], q['viewSecretValue']) == \
                ('shared', 'false', 'false', 'false'), q
            e = self.env(q['environment'], q['projectId'])
            base = q['secretPath'].rstrip('/') or '/'
            depth = lambda p: len([x for x in p.split('/') if x])   # noqa: E731
            out = []
            for (path, key), item in e['secrets'].items():
                inside = path == base or path.startswith(base.rstrip('/') + '/')
                if (q['recursive'] == 'true' and inside and depth(path) - depth(base) <= 20) or path == base:
                    out.append({'id': item['id'], 'secretKey': key, 'version': item['version'],
                                'type': item.get('kind', 'shared'), 'secretPath': path, 'secretValueHidden': True, 'secretValue': '<hidden-by-infisical>',
                                'secretComment': COMMENT,
                                'secretMetadata': [{'key': 'note', 'value': COMMENT, 'isEncrypted': True}]})
            return {'secrets': out}
        if method == 'GET' and secret:
            assert (q['type'], q['expandSecretReferences'], q['includeImports'], q['viewSecretValue']) == \
                ('shared', 'false', 'false', 'true'), q
            e = self.env(q['environment'], q['projectId'])
            item = e['secrets'].get((q['secretPath'], urllib.parse.unquote(secret[1])))
            if item is None:
                raise s.VaultStatus(404)
            return {'secret': {'id': item['id'], 'secretKey': urllib.parse.unquote(secret[1]), 'version': item['version'],
                               'type': 'shared', 'environment': q['environment'], 'secretPath': q['secretPath'],
                               'secretValue': item['value'], 'secretValueHidden': False, 'secretComment': COMMENT}}
        if method in ('POST', 'PATCH', 'DELETE') and secret:
            fields = {'projectId', 'environment', 'secretPath', 'type'} | ({'secretValue'} if method != 'DELETE' else set())
            assert set(body) == fields and body['type'] == 'shared', body     # never comments, metadata or tags
            e = self.env(body['environment'], body['projectId'])
            key, path = urllib.parse.unquote(secret[1]), body['secretPath']
            if path not in e['folders']:
                raise s.VaultStatus(404)
            item = e['secrets'].get((path, key))
            if method == 'POST':
                if item is not None:
                    raise s.VaultStatus(400)
                item = e['secrets'][(path, key)] = {'value': server_transform(body['secretValue']), 'version': 1,
                                                    'id': 'secret-' + str(next(self.ids))}
            elif item is None:
                raise s.VaultStatus(404)
            elif method == 'PATCH':
                item.update(value=server_transform(body['secretValue']), version=item['version'] + 1)
            else:
                del e['secrets'][(path, key)]
            # Like the real service, the answer echoes the input; it is not proof of what is stored.
            return {'secret': {'id': item['id'], 'secretKey': key, 'version': item['version'], 'type': 'shared',
                               'secretValue': body.get('secretValue', '')}}
        if method == 'POST' and route == '/api/v2/folders':
            assert set(body) == {'projectId', 'environment', 'name', 'path'}, body
            e = self.env(body['environment'], body['projectId'])
            full = body['path'].rstrip('/') + '/' + body['name']
            if full in e['folders']:
                raise s.VaultStatus(400)
            self.mkdir(body['environment'], full)                    # creates missing parents, like the service
            return {'folder': {'id': e['folders'][full], 'name': body['name']}}
        if method == 'DELETE' and folder_id:
            assert set(body) == {'projectId', 'environment', 'path'}, body   # never forceDelete
            e = self.env(body['environment'], body['projectId'])
            path = next((p for p, fid in e['folders'].items() if fid == folder_id[1]), None)
            if path is None:
                raise s.VaultStatus(404)
            assert (path.rsplit('/', 1)[0] or '/') == body['path']
            if any(p == path for p, _ in e['secrets']) or any(f.startswith(path + '/') for f in e['folders']):
                raise s.VaultStatus(400)
            del e['folders'][path]
            return {'folder': {'id': folder_id[1]}}
        raise AssertionError('a call outside the Password Manager allowlist: ' + method + ' ' + route)


class FakeClient:
    """Stands in for om_secrets.Client: one login, then the fake service."""
    instances = []

    def __init__(self, server):
        self.server, self.token, self.logins = server, None, 0
        FakeClient.instances.append(self)

    def authenticate(self):
        if self.token is None:
            self.logins += 1
            self.token = 'synthetic-session'

    def send(self, method, path, body=None):
        assert self.token, 'a vault call before authentication'
        return self.server.send(method, path, body)


def legacy(request, catalog, server):
    """The 4.4 Infisical layer: discovery with the journal's unresolved writes, name resolution and exact reads, and
    the journaled write()."""
    if not isinstance(request, dict):
        raise s.Coded('refused')
    alias = request.get('alias')
    if not isinstance(alias, str):
        raise s.Coded('refused', 'Invalid alias.')
    project_id, environment = s.pm_binding(catalog, alias)

    def vault():
        v = pm.Vault(FakeClient(server), catalog['endpoint'], project_id, environment)
        v.open()
        return v
    op = request.get('operation')
    if op == 'pm.tree' and set(request) == {'operation', 'alias'}:
        found = pm.discover(vault(), lambda: None)
        found['unresolved_writes'] = pm.unresolved(project_id, environment)
        return found
    if op == 'pm.get':
        form = set(request) - {'operation', 'alias'}
        if form == {'account', 'field'}:
            parts = pm.account_path(request['account'])
            if request['field'] not in pm.FIELDS:
                raise s.Coded('refused', 'A field is PASSWORD, TOTP_SEED, USERNAME or ACCOUNT.')
            return {'value': pm.read_field(vault(), parts, request['field'])}
        if form != {'name'} or not isinstance(request['name'], str) or not pm.NAME.fullmatch(request['name']):
            raise s.Coded('refused', 'pm.get takes a name, or an account and a field.')
        v = vault()
        parts, field = pm.resolve_name(request['name'], pm.account_folders(v))
        return {'value': pm.read_field(v, parts, field)}
    if op == 'pm.write':
        return pm.write(request, project_id, environment, vault, lambda: None)
    raise s.Coded('refused', 'Unknown operation.')


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.chmod(self.tmp.name, 0o700)
        state = patch.object(pm, 'STATE', pathlib.Path(self.tmp.name))
        state.start()
        self.addCleanup(state.stop)
        self.addCleanup(self.tmp.cleanup)
        self.server = FakeInfisical()
        self.catalog = pm_catalog()

    def broker(self, request, mode=OWNER, catalog=None):
        """One request to the 4.4 Infisical layer, as adoption, sync and Hermes's rows call it (the broker answers
        pm.* from the local store since PES #149). `mode` is kept for the call sites; the layer has no peer."""
        return {'ok': True, 'result': legacy(request, catalog or self.catalog, self.server)}

    def refused(self, request, mode=OWNER, code=None):
        with self.assertRaises(s.Refusal) as caught:
            self.broker(request, mode)
        if code is not None:
            self.assertIsInstance(caught.exception, s.Coded)
            self.assertEqual(caught.exception.code, code)
        return caught.exception

    def write(self, action, account=DEMO, mode=OWNER, alias='password-manager', **fields):
        return self.broker({'operation': 'pm.write', 'alias': alias, 'action': action, 'account': account, **fields},
                           mode)['result']

    def put_value(self, field, value, account=DEMO, **extra):
        return self.write('set', account, field=field, value_b64=pm.value_to_b64(value), **extra)

    def get(self, name, alias='password-manager', mode=OWNER):
        return self.broker({'operation': 'pm.get', 'alias': alias, 'name': name}, mode)['result']['value']

    def tree(self, alias='password-manager', mode=OWNER):
        return self.broker({'operation': 'pm.tree', 'alias': alias}, mode)['result']

    def journal(self):
        path = pathlib.Path(self.tmp.name) / 'journal.json'
        return json.loads(path.read_text())['entries'] if path.exists() else []

    def state_bytes(self):
        return b''.join(p.read_bytes() for p in pathlib.Path(self.tmp.name).iterdir() if p.is_file())


# ---------- catalog schema 4 ----------

class SchemaFour(unittest.TestCase):
    def test_valid_bindings_validate_and_are_returned_untouched(self):
        for environments in (('prod',), ('prod', 'dev'), None):
            c = pm_catalog(environments)
            before = json.dumps(c, sort_keys=True)
            with self.subTest(environments=environments):
                self.assertIs(s.checked_catalog(c), c)
                self.assertEqual(json.dumps(c, sort_keys=True), before)

    def test_invalid_bindings_are_refused(self):
        cases = {
            'dev only': lambda c: c['password_manager'].update(environments=['dev']),
            'reversed': lambda c: c['password_manager'].update(environments=['dev', 'prod']),
            'repeated': lambda c: c['password_manager'].update(environments=['prod', 'prod']),
            'staging': lambda c: c['password_manager'].update(environments=['prod', 'staging']),
            'tuple': lambda c: c['password_manager'].update(environments=('prod',)),
            'uppercase id': lambda c: c['password_manager'].update(project_id=PROJECT.upper()),
            'compact id': lambda c: c['password_manager'].update(project_id=PROJECT.replace('-', '')),
            'extra key': lambda c: c['password_manager'].update(path='/'),
            'missing environments': lambda c: c['password_manager'].pop('environments'),
            'not an object': lambda c: c.update(password_manager=PROJECT),
            'a domain project': lambda c: c['password_manager'].update(project_id=DOMAINS['j3w1']),
            'the recovery project': lambda c: c['password_manager'].update(project_id=RECOVERY),
        }
        for name, change in cases.items():
            c = pm_catalog()
            change(c)
            with self.subTest(name), self.assertRaises(s.Refusal):
                s.checked_catalog(c)

    def test_schema_4_keeps_every_schema_3_rule(self):
        for name, change in {'native alias': lambda c: c['aliases'].update(native={'secrets': {}, 'runtime': {}}),
                             'admin runtime': lambda c: c['aliases']['ops-admin'].update(runtime={'X': 'CLOUD_TOKEN'}),
                             'placement path': lambda c: c['native_placements']['gateway-key'].update(path='/root/key')}.items():
            c = pm_catalog()
            change(c)
            with self.subTest(name), self.assertRaises(s.Refusal):
                s.checked_catalog(c)

    def test_schemas_2_and_3_still_validate_and_refuse_the_binding(self):
        self.assertIsNotNone(s.checked_catalog(live_shaped()))
        self.assertIsNotNone(s.checked_catalog(v3()))
        for schema, base in ((2, live_shaped()), (3, v3())):
            base['password_manager'] = {'project_id': PROJECT, 'environments': ['prod']}
            with self.subTest(schema=schema), self.assertRaises(s.Refusal):
                s.checked_catalog(base)
        for version in (4.0, '4', True, 6):
            c = pm_catalog()
            c['schema_version'] = version
            with self.subTest(version=version), self.assertRaises(s.Refusal):
                s.checked_catalog(c)

    def test_reserved_alias_names_are_refused_in_every_schema(self):
        for alias in ('password-manager', 'password-manager-dev'):
            for name, c in (('2', live_shaped()), ('3', v3()), ('4', pm_catalog())):
                c['aliases'][alias] = copy.deepcopy(c['aliases'][next(iter(c['aliases']))])
                with self.subTest(alias=alias, schema=name), self.assertRaisesRegex(s.Refusal, 'reserved'):
                    s.checked_catalog(c)

    def test_status_reports_the_binding_as_metadata_only(self):
        for environments, aliases in ((('prod',), ['password-manager']),
                                      (('prod', 'dev'), ['password-manager', 'password-manager-dev'])):
            with patch.object(s, 'protected_json', return_value=pm_catalog(environments)), \
                    patch.object(s, 'Client') as client, patch.object(s, 'exchange') as broker, \
                    patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(s.execute('status'), 0)
                client.assert_not_called(); broker.assert_not_called()
            status = json.loads(out.getvalue())
            self.assertEqual(status['schema_version'], 4)
            self.assertEqual(status['password_manager'],
                             {'project_id': PROJECT, 'environments': list(environments), 'aliases': aliases})
            self.assertNotIn('password-manager', status['aliases'])
        with patch.object(s, 'protected_json', return_value=pm_catalog(None)), \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            s.execute('status')
        self.assertIsNone(json.loads(out.getvalue())['password_manager'])

    def test_schema_2_and_3_status_has_no_password_manager_key(self):
        for c in (live_shaped(), v3()):
            with patch.object(s, 'protected_json', return_value=c), patch('sys.stdout', new_callable=io.StringIO) as out:
                s.execute('status')
            self.assertNotIn('password_manager', json.loads(out.getvalue()))

    def test_binding_lookup_needs_the_environment_bound(self):
        self.assertEqual(s.pm_binding(pm_catalog(), 'password-manager-dev'), (PROJECT, 'dev'))
        self.assertEqual(s.pm_binding(pm_catalog(('prod',)), 'password-manager'), (PROJECT, 'prod'))
        for catalog, alias in ((pm_catalog(('prod',)), 'password-manager-dev'), (pm_catalog(None), 'password-manager'),
                               (pm_catalog(), 'fixture'), (v3(), 'password-manager')):
            with self.subTest(alias=alias), self.assertRaises(s.Coded) as caught:
                s.pm_binding(catalog, alias)
            self.assertEqual(caught.exception.code, 'not_bound')


class ExistingAliasesUnchanged(unittest.TestCase):
    """Regression: a schema 4 catalog serves the static aliases exactly as before."""

    def test_list_info_get_and_run_of_static_aliases(self):
        c = pm_catalog()
        with patch.object(s, 'protected_json', return_value=c), patch.object(s, 'exchange') as broker, \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            s.execute('list', 'fixture')
            s.execute('info', 'fixture', 'FIXTURE')
            broker.assert_not_called()
        rows, info = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual(rows, [{'name': 'FIXTURE', 'class': 'SYNTHETIC_FIXTURE', 'admitted': True}])
        self.assertEqual({k: value for k, value in info.items() if k not in ('target', 'target_ref')},
                         c['aliases']['fixture']['secrets']['FIXTURE'])
        stdout = Mock(); stdout.buffer = io.BytesIO()
        with patch.object(s, 'owner_shell'), patch.object(s, 'protected_json', return_value=c), \
                patch.object(s, 'broker_values', return_value={'value': 'synthetic'}) as values, \
                patch.object(s.resource, 'setrlimit'), patch('sys.stdout', stdout):
            s.execute('get', 'fixture', 'FIXTURE')
        values.assert_called_once_with('get', 'fixture', {'value'}, 'FIXTURE')
        with patch.object(s, 'protected_json', return_value=c), patch.object(s.os, 'execvpe') as launch, \
                patch.object(s, 'broker_values', return_value={'APP_VALUE': 'synthetic'}), \
                patch.object(s.resource, 'setrlimit'), patch.dict(os.environ, {}, clear=True):
            s.execute('run', 'fixture', command=['/usr/bin/true'])
        self.assertEqual(launch.call_args.args[2]['APP_VALUE'], 'synthetic')

    def test_broker_get_and_runtime_of_static_aliases_keep_their_answers(self):
        with patch.object(s, 'protected_json', return_value=pm_catalog()), patch.object(s, 'Client') as client:
            client.return_value.fetch.return_value = 'synthetic'
            self.assertEqual(b.handle({'operation': 'runtime', 'alias': 'fixture'}, Mock(initial={'mode': CODING})),
                             {'ok': True, 'values': {'APP_VALUE': 'synthetic'}})
            self.assertEqual(b.handle({'operation': 'get', 'alias': 'fixture', 'name': 'FIXTURE'}, Mock(initial={'mode': OWNER})),
                             {'ok': True, 'values': {'value': 'synthetic'}})

    def test_existing_failures_keep_the_bare_shape(self):
        self.assertEqual(b.failure({'operation': 'get', 'alias': 'x', 'name': 'y'}, s.Coded('absent')), b'{"ok":false}')
        self.assertEqual(b.failure({'operation': 'runtime', 'alias': 'x'}, s.VaultStatus(429)), b'{"ok":false}')
        self.assertEqual(b.failure(None, s.Coded('absent')), b'{"ok":false}')
        self.assertEqual(b.failure({'operation': 'pm.get'}, s.Coded('ambiguous')), b'{"ok": false, "code": "ambiguous"}')
        self.assertEqual(b.failure({'operation': 'pm.get'}, ValueError(SENTINEL)), b'{"ok":false}')
        self.assertEqual(b.failure({'operation': 'pm.get'}, s.Refusal(SENTINEL)), b'{"ok":false}')

    def test_run_and_runtime_never_resolve_a_password_manager_alias(self):
        for alias in ('password-manager', 'password-manager-dev'):
            with patch.object(s, 'protected_json', return_value=pm_catalog()), patch.object(s, 'exchange') as broker, \
                    patch.object(s, 'broker_values') as values, patch.object(s.os, 'execvpe') as launch, \
                    patch.dict(os.environ, {}, clear=True):
                with self.subTest(alias=alias), self.assertRaises(s.Refusal):
                    s.execute('run', alias, command=['/usr/bin/true'])
                broker.assert_not_called(); values.assert_not_called(); launch.assert_not_called()
            for mode in (OWNER, AGENT, ORCA, CODING):
                with patch.object(s, 'protected_json', return_value=pm_catalog()), patch.object(s, 'Client') as client:
                    with self.subTest(alias=alias, mode=mode), self.assertRaises(s.Refusal):
                        b.handle({'operation': 'runtime', 'alias': alias}, Mock(initial={'mode': mode}))
                    client.assert_not_called()


# ---------- exact values ----------

class Encoding(unittest.TestCase):
    def test_values_that_survive_the_vault_are_stored_verbatim(self):
        for value in ('simple', 'in ner spaces', 'quotes " and \'', 'back\\slash', 'line\ninterior',
                      'emoji \U0001F600 non-BMP', 'zero\u200bwidth', '$ {not a reference}', 'om-enc', 'x' * 4096):
            with self.subTest(value=value[:20]):
                self.assertEqual(pm.encode(value), value)
                self.assertEqual(pm.decode(pm.encode(value)), value)

    def test_trimmed_edges_references_and_the_prefix_are_encoded(self):
        edges = sorted(JS_SPACE) + ['\x1c', '\x85', '\u180e']
        for char in edges:
            for value in (char + 'x', 'x' + char, char):
                with self.subTest(char=hex(ord(char)), value=repr(value)):
                    stored = pm.encode(value)
                    self.assertTrue(stored.startswith('ce-enc:b64:'))
                    self.assertEqual(pm.decode(stored), value)
                    self.assertEqual(server_transform(stored), stored)   # the vault keeps it exactly
        for value in ('${REF}', 'a${b}c', 'ce-enc:literal', 'ce-enc:b64:aGk=', 'ce-enc:'):
            with self.subTest(value=value):
                self.assertTrue(pm.encode(value).startswith('ce-enc:b64:'))
                self.assertEqual(pm.decode(pm.encode(value)), value)
        self.assertEqual(pm.encode(' a'), 'ce-enc:b64:' + base64.b64encode(b' a').decode())

    def test_malformed_encodings_are_refused_never_passed_through(self):
        for stored in ('ce-enc:', 'ce-enc:b64:', 'ce-enc:b64:!!!!', 'ce-enc:b64:aGk', 'ce-enc:b64:aGk=\n',
                       'ce-enc:hex:6869', 'ce-enc:B64:aGk=', 'ce-enc:b64:' + base64.b64encode(b'\xff\xfe').decode(),
                       'ce-enc:b64:' + base64.b64encode(b'a\x00b').decode(), 'ce-enc:b64:aGk==', '', 'a\x00b'):
            with self.subTest(stored=stored), self.assertRaises(s.Coded) as caught:
                pm.decode(stored)
            self.assertEqual(caught.exception.code, 'malformed')

    def test_empty_nul_and_lone_surrogates_are_never_stored(self):
        for value in ('', 'a\x00b', 'lone \ud800 surrogate', None, b'bytes'):
            with self.subTest(value=repr(value)), self.assertRaises(s.Coded):
                pm.encode(value)

    def test_size_and_shape_limits(self):
        pm.checked_value('PASSWORD', 'x' * 4096)
        pm.checked_value('PASSWORD', '\u00e9' * 2048)                     # 4096 UTF-8 bytes
        for value in ('x' * 4097, '\u00e9' * 2049, '\U0001F600' * 1025):
            with self.subTest(n=len(value)), self.assertRaises(s.Coded):
                pm.checked_value('PASSWORD', value)
        pm.checked_value('TOTP_SEED', 'JBSWY3DPEHPK3PXP')
        pm.checked_value('TOTP_SEED', 'A' * 256)
        for value in ('A' * 264, 'jbswy3dpehpk3pxp', 'JBSW Y3DP', 'JBSWY3DP1', '========'):
            with self.subTest(totp=value[:20]), self.assertRaises(s.Coded):
                pm.checked_value('TOTP_SEED', value)
        with self.assertRaises(s.Coded):
            pm.checked_value('USERNAME', 'x')
        record = {'schema_version': 1, 'id': str(uuid.uuid4()), 'label': 'Demo', 'service': 'example',
                  'origins': [], 'auth': 'password', 'note': 'n' * 500}
        pm.checked_record(record, 'prod')
        too_big = dict(record, origins=['https://' + 'a' * 60 + str(i) + '.example.com' for i in range(16)],
                       label='l' * 120, service='s' * 120, username='u' * 320, login_url='https://x')
        with self.assertRaises(s.Coded):
            pm.checked_record(too_big, 'prod')


class Records(unittest.TestCase):
    def base(self, **change):
        record = {'schema_version': 1, 'id': '6a1b8c2d-0e4f-4a5b-9c6d-7e8f9a0b1c2d', 'label': 'Demo',
                  'service': 'example', 'origins': ['https://example.com', 'https://login.example.com:8443'],
                  'auth': 'sso', 'idp_account': '1a1b8c2d-0e4f-4a5b-9c6d-7e8f9a0b1c2d', 'totp_auto': True,
                  'login_url': 'https://login.example.com:8443/sign-in?next=%2F', 'username': 'demo@example.com',
                  'note': 'synthetic'}
        record.update(change)
        return {k: v for k, v in record.items() if v is not None}

    def test_valid_records(self):
        self.assertEqual(pm.checked_record(self.base(), 'prod'), self.base())
        self.assertFalse(pm.checked_record(self.base(totp_auto=None), 'prod')['totp_auto'])
        local = self.base(origins=['http://localhost:3000', 'http://127.0.0.1'], login_url='http://localhost:3000/x')
        self.assertEqual(pm.checked_record(local, 'dev')['origins'], local['origins'])

    def test_invalid_records(self):
        cases = {
            'unknown field': {'password': 'x'}, 'schema 2': {'schema_version': 2}, 'uuid1': {'id': str(uuid.uuid1())},
            'uppercase id': {'id': '6A1B8C2D-0E4F-4A5B-9C6D-7E8F9A0B1C2D'}, 'auth': {'auth': 'magic'},
            'http origin': {'origins': ['http://example.com'], 'login_url': None},
            'localhost in prod': {'origins': ['http://localhost:3000'], 'login_url': None},
            'origin path': {'origins': ['https://example.com/'], 'login_url': None},
            'origin uppercase': {'origins': ['https://Example.com'], 'login_url': None},
            'default port': {'origins': ['https://example.com:443'], 'login_url': None},
            'port range': {'origins': ['https://example.com:65536'], 'login_url': None},
            'duplicate origin': {'origins': ['https://example.com', 'https://example.com'], 'login_url': None},
            'login elsewhere': {'login_url': 'https://other.example.net/'},
            'login userinfo': {'login_url': 'https://user@login.example.com:8443/'},
            'self idp': {'idp_account': '6a1b8c2d-0e4f-4a5b-9c6d-7e8f9a0b1c2d'},
            'control text': {'label': 'a\nb'}, 'empty label': {'label': ''}, 'long note': {'note': 'n' * 501},
            'totp string': {'totp_auto': 'yes'}, 'missing label': {'label': None},
        }
        for name, change in cases.items():
            with self.subTest(name), self.assertRaises(s.Coded):
                pm.checked_record(self.base(**change), 'prod')

    def test_stored_records_need_one_json_object_without_duplicate_keys(self):
        for stored in ('[]', '{"a":1,"a":2}', 'not json', pm.encode(' {}')):
            with self.subTest(stored=stored), self.assertRaises(s.Coded) as caught:
                pm.parsed_record(stored, 'prod')
            self.assertEqual(caught.exception.code, 'malformed')


# ---------- names ----------

class Names(unittest.TestCase):
    PATHS = [('personal', 'example', 'demo'), ('work', 'example', 'demo'), ('personal', 'my-svc', 'x'),
             ('personal', 'my_svc', 'x'), ('personal', 'a_b', 'c'), ('personal', 'a', 'b_c'),
             ('personal', 'other', 'solo-one')]

    def test_short_and_qualified_names(self):
        self.assertEqual(pm.resolve_name('OTHER_SOLO_ONE_PASSWORD', self.PATHS), (('personal', 'other', 'solo-one'), 'PASSWORD'))
        self.assertEqual(pm.resolve_name('PERSONAL_OTHER_SOLO_ONE_TOTP_SEED', self.PATHS),
                         (('personal', 'other', 'solo-one'), 'TOTP_SEED'))
        self.assertEqual(pm.resolve_name('WORK_EXAMPLE_DEMO_USERNAME', self.PATHS), (('work', 'example', 'demo'), 'USERNAME'))
        self.assertEqual(pm.resolve_name('PERSONAL_EXAMPLE_DEMO_ACCOUNT', self.PATHS), (('personal', 'example', 'demo'), 'ACCOUNT'))

    def test_ambiguity_is_refused_never_guessed(self):
        for name in ('EXAMPLE_DEMO_PASSWORD', 'MY_SVC_X_PASSWORD', 'PERSONAL_MY_SVC_X_PASSWORD', 'A_B_C_PASSWORD'):
            with self.subTest(name), self.assertRaises(s.Coded) as caught:
                pm.resolve_name(name, self.PATHS)
            self.assertEqual(caught.exception.code, 'ambiguous')

    def test_unknown_and_invalid_names(self):
        for name, code in (('NOBODY_HERE_PASSWORD', 'absent'), ('OTHER_SOLO_ONE', 'refused'), ('other_solo_one_password', 'refused'),
                           ('OTHER-SOLO_PASSWORD', 'refused'), ('', 'refused'), ('X' * 300, 'refused'), (None, 'refused')):
            with self.subTest(name=name), self.assertRaises(s.Coded) as caught:
                pm.resolve_name(name, self.PATHS)
            self.assertEqual(caught.exception.code, code)

    def test_account_references(self):
        self.assertEqual(pm.resolve_account('/personal/other/solo-one/', self.PATHS), ('personal', 'other', 'solo-one'))
        self.assertEqual(pm.resolve_account('/personal/other/solo-one', self.PATHS), ('personal', 'other', 'solo-one'))
        self.assertEqual(pm.resolve_account('OTHER_SOLO_ONE', self.PATHS), ('personal', 'other', 'solo-one'))
        self.assertEqual(pm.resolve_account('OTHER_SOLO_ONE_PASSWORD', self.PATHS), ('personal', 'other', 'solo-one'))
        with self.assertRaises(s.Coded):
            pm.resolve_account('EXAMPLE_DEMO', self.PATHS)

    def test_account_paths(self):
        self.assertEqual(pm.account_path('/a/b/c/'), ('a', 'b', 'c'))
        for bad in ('a/b/c', '/a/b', '/a/b/c/d', '/A/b/c', '/a/b/c d', '/a//c', '/a/b/-c', '/a/b/' + 'c' * 64,
                    '/a/b/c.d', '/a/b/c@d', '/../b/c', None, 7):
            with self.subTest(bad=bad), self.assertRaises(s.Coded):
                pm.account_path(bad)


# ---------- discovery ----------

class Discovery(Harness):
    def test_tree_lists_accounts_keys_and_versions_without_values(self):
        record = self.server.account(password=SENTINEL, totp='JBSWY3DPEHPK3PXP', note='nonsecret note')
        self.server.account(('work', 'example', 'demo'))
        found = self.tree()
        self.assertTrue(found['complete'])
        self.assertEqual(found['base'], 'present')
        self.assertEqual(found['source'], {'endpoint': 'https://app.infisical.com', 'project_id': PROJECT, 'environment': 'prod'})
        self.assertEqual([a['path'] for a in found['accounts']], [DEMO, '/work/example/demo/'])
        demo = found['accounts'][0]
        self.assertEqual(demo['record'], record)
        self.assertEqual(demo['versions'], {'ACCOUNT': 1, 'PASSWORD': 1, 'TOTP_SEED': 1})
        self.assertEqual((demo['has_password'], demo['has_totp'], demo['status']), (True, True, 'ok'))
        self.assertEqual(demo['names'], ['EXAMPLE_DEMO', 'PERSONAL_EXAMPLE_DEMO'])
        self.assertFalse(demo['short_unique'])
        text = json.dumps(found)
        for absent in (SENTINEL, 'JBSWY3DPEHPK3PXP', COMMENT):
            self.assertNotIn(absent, text)
        # Discovery never reads a secret value: only ACCOUNT records, one call each.
        reads = [c for c in self.server.calls if c[0] == 'GET' and c[1].startswith('/api/v4/secrets/')]
        self.assertEqual({c[1] for c in reads}, {'/api/v4/secrets/ACCOUNT'})

    def test_records_are_cached_by_version(self):
        self.server.account()
        self.tree()
        self.server.calls.clear()
        self.tree()
        self.assertFalse([c for c in self.server.calls if c[1].startswith('/api/v4/secrets/')])
        item = self.server.envs['prod']['secrets'][('/personal/example/demo', 'ACCOUNT')]
        changed = json.loads(item['value'])
        changed['label'] = 'Changed'
        item.update(value=pm.canonical(changed), version=2)
        self.assertEqual(self.tree()['accounts'][0]['record']['label'], 'Changed')
        cache = (pathlib.Path(self.tmp.name) / 'accounts.cache.json')
        self.assertEqual(stat.S_IMODE(cache.stat().st_mode), 0o600)

    def test_absent_is_not_empty(self):
        empty = self.tree()
        self.assertEqual((empty['base'], empty['complete'], empty['accounts']), ('present', True, []))
        self.server.envs.pop('prod')
        absent = self.tree()
        self.assertEqual((absent['base'], absent['complete']), ('absent', False))
        self.assertEqual(absent['partial_reasons'], [{'reason': 'absent'}])

    def test_rate_limits_make_the_result_partial(self):
        stages = {'folders': lambda m, r, q, body: r == '/api/v2/folders',
                  'secrets': lambda m, r, q, body: r == '/api/v4/secrets',
                  'record': lambda m, r, q, body: r == '/api/v4/secrets/ACCOUNT'}
        for stage, match in stages.items():
            self.server = FakeInfisical()
            self.server.account()
            with patch.object(pm, 'STATE', pathlib.Path(self.tmp.name) / 'none'):   # no cache to answer from
                self.server.fault(match, 'status:429')
                found = self.tree()
            with self.subTest(stage):
                self.assertFalse(found['complete'])
                self.assertIn({'reason': 'rate_limited'}, found['partial_reasons'])
                if stage != 'folders':
                    self.assertEqual(found['accounts'][0]['status'], 'unread')

    def test_depth_malformed_missing_duplicate_and_foreign(self):
        record = self.server.account()
        self.server.account(('personal', 'copy', 'demo'), id=record['id'])                  # duplicate id
        self.server.put('prod', '/personal/broken/one', 'ACCOUNT', '{"schema_version": 1}')   # malformed
        self.server.put('prod', '/personal/broken/two', 'ACCOUNT', 'ce-enc:b64:!!')           # malformed encoding
        self.server.mkdir('prod', '/personal/empty/three')                                   # no ACCOUNT
        self.server.put('prod', '/personal/example/demo', 'OTHER_KEY', 'x')                  # foreign in an account
        self.server.put('prod', '/', 'ROOT_KEY', 'x')
        self.server.put('prod', '/personal', 'CATEGORY_KEY', 'x')
        self.server.put('prod', '/personal/copy/demo', 'PASSWORD', 'x', kind='personal')     # never a CE key
        self.server.mkdir('prod', '/Personal/x/y')                                          # outside the layout
        self.server.mkdir('prod', '/' + '/'.join('d%d' % i for i in range(21)))              # 21 deep
        found = self.tree()
        self.assertFalse(found['complete'])
        reasons = found['partial_reasons']
        for reason in ({'reason': 'duplicate_id', 'path': '/personal/example/demo/'},
                       {'reason': 'malformed_account', 'path': '/personal/broken/one/'},
                       {'reason': 'malformed_account', 'path': '/personal/broken/two/'},
                       {'reason': 'missing_account_record', 'path': '/personal/empty/three/'}):
            self.assertIn(reason, reasons)
        self.assertIn('depth', {r['reason'] for r in reasons})
        status = {a['path']: a['status'] for a in found['accounts']}
        self.assertEqual(status['/personal/broken/one/'], 'malformed')
        self.assertEqual(status['/personal/empty/three/'], 'missing_record')
        self.assertEqual(sorted((f['path'], f['key']) for f in found['foreign_keys']),
                         [('/', 'ROOT_KEY'), ('/personal/', 'CATEGORY_KEY'), ('/personal/copy/demo/', 'PASSWORD'),
                          ('/personal/example/demo/', 'OTHER_KEY')])
        self.assertFalse(next(a for a in found['accounts'] if a['path'] == '/personal/copy/demo/')['has_password'])
        self.assertIn('/Personal/', found['foreign_folders'])
        self.assertIn('/d0/d1/d2/d3/', found['foreign_folders'])
        self.assertEqual(len([f for f in found['foreign_folders'] if f.startswith('/d0/')]), 1)

    def test_dev_alias_reads_the_dev_environment_only(self):
        self.server.account(env='dev', origins=['http://localhost:5173'])
        self.assertEqual(self.tree()['accounts'], [])
        dev = self.tree('password-manager-dev')
        self.assertEqual(dev['source']['environment'], 'dev')
        self.assertEqual(dev['accounts'][0]['status'], 'ok')
        self.server.account(env='prod', origins=['http://localhost:5173'])    # localhost is dev-only
        self.assertEqual(self.tree()['accounts'][0]['status'], 'malformed')

    def test_one_login_per_broker_request(self):
        FakeClient.instances.clear()
        self.server.account(password='synthetic-one')
        self.tree()
        self.get('EXAMPLE_DEMO_PASSWORD')
        self.put_value('PASSWORD', 'synthetic-two')
        self.assertEqual([c.logins for c in FakeClient.instances], [1, 1, 1])


# ---------- the broker: operations by peer mode ----------

class Classification(unittest.TestCase):
    """The OM Browser units' classification and the broker's peer facts for them. Which principal is served which
    pm.* operation is om_pm_api's table, tested in tests/test_pm_store.py (PES #149 changed the 4.4 mode table)."""

    def test_peer_facts_serve_the_controller_and_never_the_browser(self):
        def facts(mode, nnp, cgroup='0::/om.slice/om-browser.slice/om-browser-controller.service'):
            with patch.object(b.pathlib.Path, 'read_text', side_effect=['Uid: 1000 1000 1000 1000\nNoNewPrivs: ' + str(nnp), cgroup]), \
                    patch.object(b, 'classify', return_value=mode), patch.object(b.pwd, 'getpwnam', return_value=Mock(pw_uid=1000)):
                return b.facts(123, 1000)
        self.assertEqual(facts(CONTROLLER, 1)['mode'], CONTROLLER)
        # A mocked label cannot replace the matching kernel cgroup.
        for mode in (CONTROLLER,):
            with self.subTest(mode=mode), self.assertRaises(s.Refusal):
                facts(mode, 1, '0::/fixture')
        for mode, nnp in ((CONTROLLER, 0), (BROWSER, 1), (BROWSER, 0), ('CE BROWSER — ISOLATION MISMATCH', 0)):
            with self.subTest(mode=mode, nnp=nnp), self.assertRaises(s.Refusal):
                facts(mode, nnp)

    def test_classification_of_the_browser_units_is_anchored(self):
        base = '0::/om.slice/om-browser.slice/'
        self.assertEqual(om_context.classify(base + 'om-browser-controller.service', 1, 1000), CONTROLLER)
        self.assertEqual(om_context.classify(base + 'om-browser-controller.service/child', 1, 1000), CONTROLLER)
        self.assertEqual(om_context.classify(base + 'om-browser.service', 1, 1000), BROWSER)
        self.assertEqual(om_context.classify(base + 'om-browser.service/app.scope', 1, 1000), BROWSER)
        self.assertEqual(om_context.classify('/om.slice/om-browser.slice/om-browser-controller.service', 1, 1000), CONTROLLER)
        self.assertEqual(om_context.classify(base + 'om-browser-controller.service', 0, 1000),
                         'CE BROWSER CONTROLLER — ISOLATION MISMATCH')
        self.assertEqual(om_context.classify(base + 'om-browser.service', 0, 1000), 'CE BROWSER — ISOLATION MISMATCH')
        for cgroup in ('0::/user.slice/om.slice/om-browser.slice/om-browser-controller.service',
                       '0::/system.slice/orca-serve.service/om.slice/om-browser.slice/om-browser-controller.service',
                       base + 'om-browser-controllerx.service', base + 'om-browser-display.service',
                       '0::/om.slice/om-workloads.slice/om-browser-controller.service'):
            with self.subTest(cgroup=cgroup):
                self.assertNotIn('CE BROWSER', om_context.classify(cgroup, 1, 1000))



class UnboundAliases(Harness):
    def test_unbound_aliases_are_refused_before_authentication(self):
        FakeClient.instances.clear()
        for catalog, alias in ((pm_catalog(('prod',)), 'password-manager-dev'), (pm_catalog(None), 'password-manager'),
                               (v3(), 'password-manager')):
            with self.subTest(alias=alias), self.assertRaises(s.Coded) as caught:
                self.broker({'operation': 'pm.tree', 'alias': alias}, catalog=catalog)
            self.assertEqual(caught.exception.code, 'not_bound')
        self.assertEqual(FakeClient.instances, [])


class Values(Harness):
    def test_round_trips_through_a_trimming_vault(self):
        self.server.account()
        values = [' leading space', 'trailing space ', '\ttab', 'newline\n', 'crlf\r\n', '\n', ' ', '\u00a0nbsp',
                  '\ufeffbom', 'ls\u2028', 'ps\u2029', 'ideographic\u3000', 'quotes "\' ', 'back\\slash',
                  'multi\nline\ninterior', 'emoji \U0001F600 \U0001F9EA', '${REFERENCE}', 'a${b}c', 'ce-enc:literal',
                  'ce-enc:b64:aGk=', 'plain', 'x' * 4096, '\u00e9' * 2048]
        for value in values:
            with self.subTest(value=repr(value[:24])):
                self.put_value('PASSWORD', value)
                self.assertEqual(self.get('EXAMPLE_DEMO_PASSWORD'), value)
                stored = self.server.stored('/personal/example/demo', 'PASSWORD')
                needs = value != js_trim(value) or '${' in value or value.startswith('ce-enc:') or value[0] in '\x1c\x85'
                self.assertEqual(stored.startswith('ce-enc:b64:'), needs)

    def test_values_cross_the_socket_as_base64(self):
        for bad in ('not base64!', 'eA', base64.b64encode(b'\xff').decode(), base64.b64encode(b'').decode(),
                    base64.b64encode(b'x' * 4097).decode()):
            self.server.account()
            with self.subTest(bad=bad[:20]):
                self.refused({'operation': 'pm.write', 'alias': 'password-manager', 'action': 'set', 'account': DEMO,
                              'field': 'PASSWORD', 'value_b64': bad})
        self.assertFalse([c for c in self.server.calls if c[0] != 'GET'])

    def test_get_fields_and_malformed_values(self):
        record = self.server.account(password='synthetic-pass', totp='JBSWY3DPEHPK3PXP')
        self.assertEqual(self.get('EXAMPLE_DEMO_USERNAME'), 'demo-user')
        self.assertEqual(self.get('PERSONAL_EXAMPLE_DEMO_TOTP_SEED'), 'JBSWY3DPEHPK3PXP')
        self.assertEqual(json.loads(self.get('EXAMPLE_DEMO_ACCOUNT')), record)
        self.server.put('prod', '/personal/example/demo', 'PASSWORD', 'ce-enc:b64:' + SENTINEL)
        error = self.refused({'operation': 'pm.get', 'alias': 'password-manager', 'name': 'EXAMPLE_DEMO_PASSWORD'},
                             code='malformed')
        self.assertNotIn(SENTINEL, str(error))
        self.assertEqual(b.failure({'operation': 'pm.get'}, error), b'{"ok": false, "code": "malformed"}')
        self.server.put('prod', '/personal/example/demo', 'TOTP_SEED', 'lowercase-not-base32')
        self.refused({'operation': 'pm.get', 'alias': 'password-manager', 'name': 'EXAMPLE_DEMO_TOTP_SEED'}, code='malformed')
        self.server.account(('personal', 'example', 'nouser'), username=None)
        self.refused({'operation': 'pm.get', 'alias': 'password-manager', 'name': 'EXAMPLE_NOUSER_USERNAME'}, code='absent')
        self.refused({'operation': 'pm.get', 'alias': 'password-manager', 'name': 'EXAMPLE_NOUSER_PASSWORD'}, code='absent')

    def test_get_resolves_names_and_refuses_ambiguity(self):
        self.server.account(password='personal-synthetic')
        self.server.account(('work', 'example', 'demo'), password='work-synthetic')
        self.refused({'operation': 'pm.get', 'alias': 'password-manager', 'name': 'EXAMPLE_DEMO_PASSWORD'}, code='ambiguous')
        self.assertEqual(self.get('WORK_EXAMPLE_DEMO_PASSWORD'), 'work-synthetic')
        self.assertEqual(self.get('PERSONAL_EXAMPLE_DEMO_PASSWORD'), 'personal-synthetic')
        self.refused({'operation': 'pm.get', 'alias': 'password-manager', 'name': 'NOBODY_PASSWORD'}, code='absent')

    def test_get_by_account_reads_exactly_that_account(self):
        # F4: the private UI reveals by account path and field. A name can be ambiguous, or answer for another account
        # once the one meant is gone; an account path is exact.
        self.server.account(password='personal-synthetic', totp='JBSWY3DPEHPK3PXP')
        self.server.account(('work', 'example', 'demo'), password='work-synthetic')

        def get(account, field, mode=OWNER):
            return self.broker({'operation': 'pm.get', 'alias': 'password-manager', 'account': account, 'field': field},
                               mode)['result']['value']
        self.refused({'operation': 'pm.get', 'alias': 'password-manager', 'name': 'EXAMPLE_DEMO_PASSWORD'}, code='ambiguous')
        self.assertEqual(get(DEMO, 'PASSWORD'), 'personal-synthetic')
        self.assertEqual(get('/work/example/demo', 'PASSWORD', mode=CONTROLLER), 'work-synthetic')
        self.assertEqual(get(DEMO, 'TOTP_SEED'), 'JBSWY3DPEHPK3PXP')
        self.assertEqual(get(DEMO, 'USERNAME'), 'demo-user')
        # The account meant is gone, and another answers to its qualified name as its short name: the name form gives
        # that other account's value; the account form says the account is absent.
        self.server.account(('a', 'b', 'c'), password='removed-synthetic')
        self.server.account(('x', 'a-b', 'c'), password='other-synthetic')
        self.assertEqual(get('/a/b/c/', 'PASSWORD'), 'removed-synthetic')
        prod = self.server.envs['prod']                      # removed meanwhile (by another device, say)
        for key in [k for k in prod['secrets'] if k[0] == '/a/b/c']:
            del prod['secrets'][key]
        for path in ('/a/b/c', '/a/b', '/a'):
            del prod['folders'][path]
        self.assertEqual(self.get('A_B_C_PASSWORD'), 'other-synthetic')
        self.refused({'operation': 'pm.get', 'alias': 'password-manager', 'account': '/a/b/c/', 'field': 'PASSWORD'},
                     code='absent')
        for account, field in ((DEMO, 'NOTE'), (DEMO, None), ('/../etc/passwd', 'PASSWORD'), ('EXAMPLE_DEMO', 'PASSWORD'),
                               (None, 'PASSWORD')):
            with self.subTest(account=account, field=field):
                self.refused({'operation': 'pm.get', 'alias': 'password-manager', 'account': account, 'field': field},
                             code='refused')

# ---------- TOTP codes ----------

class TotpCode(unittest.TestCase):
    """totp_code: RFC 6238, never a code about to expire (pm.totp's use of it is in tests/test_pm_store.py)."""

    def test_the_code_is_the_rfc_6238_code_and_waits_near_the_end_of_a_period(self):
        now, slept = [0.0], []
        with patch.dict(sys.modules, {'pyotp': fake_pyotp()}):
            for stamp, code in RFC6238:
                now[0] = float(stamp - stamp % 30 + 1)
                self.assertEqual(pm.totp_code(RFC6238_SEED, clock=lambda: now[0], sleep=slept.append), (code, 29))
            self.assertEqual(slept, [])
            now[0] = 27.5
            code, left = pm.totp_code(RFC6238_SEED, clock=lambda: now[0],
                                      sleep=lambda seconds: (slept.append(seconds), now.__setitem__(0, now[0] + seconds)))
            self.assertEqual(code, '287082')
            self.assertGreaterEqual(left, pm.TOTP_MIN_VALID)
            self.assertGreater(slept[0], 2.5)


class ClockCheck(unittest.TestCase):
    def test_the_clock_check_reads_the_timesyncd_flag_then_the_kernel(self):
        with tempfile.TemporaryDirectory() as d:
            flag = pathlib.Path(d) / 'synchronized'
            self.assertTrue(pm.clock_synchronized(flag, max_error=lambda: 900_000))
            self.assertFalse(pm.clock_synchronized(flag, max_error=lambda: 16_000_000))
            self.assertFalse(pm.clock_synchronized(flag, max_error=lambda: (_ for _ in ()).throw(OSError(1, 'EPERM'))))
            self.assertFalse(pm.clock_synchronized(flag, max_error=lambda: -1))
            flag.write_text('')
            self.assertTrue(pm.clock_synchronized(flag, max_error=lambda: 16_000_000))
        self.assertIsInstance(pm._kernel_max_error(), int)          # the real read-only adjtimex answers here


# ---------- writes ----------

class Writes(Harness):
    def test_set_creates_then_updates_with_verified_readback(self):
        self.server.account()
        first = self.put_value('PASSWORD', 'synthetic-1', expected_version=0)
        self.assertEqual(first, {'action': 'set', 'account': DEMO, 'verified': True, 'values_emitted': False,
                                 'field': 'PASSWORD', 'version': 1, 'concurrent_change': False})
        second = self.put_value('PASSWORD', 'synthetic-2', expected_version=1)
        self.assertEqual((second['version'], second['concurrent_change']), (2, False))
        methods = [c[0] for c in self.server.calls if c[1] == '/api/v4/secrets/PASSWORD']
        self.assertEqual(methods, ['POST', 'GET', 'PATCH', 'GET'])
        self.assertEqual([e['status'] for e in self.journal()], ['applied', 'applied'])
        self.assertNotIn(b'synthetic-1', self.state_bytes())

    def test_set_needs_an_account_record(self):
        self.refused({'operation': 'pm.write', 'alias': 'password-manager', 'action': 'set', 'account': DEMO,
                      'field': 'PASSWORD', 'value_b64': pm.value_to_b64('x')}, code='absent')
        self.server.mkdir('prod', '/personal/example/demo')
        self.refused({'operation': 'pm.write', 'alias': 'password-manager', 'action': 'set', 'account': DEMO,
                      'field': 'PASSWORD', 'value_b64': pm.value_to_b64('x')}, code='absent')
        self.assertFalse([c for c in self.server.calls if c[0] != 'GET'])

    def test_conflict_when_the_stored_version_differs(self):
        self.server.account(password='synthetic-old')
        for expected in (0, 2, 7):
            with self.subTest(expected=expected):
                with self.assertRaises(s.Coded) as caught:
                    self.put_value('PASSWORD', 'synthetic-new', expected_version=expected)
                self.assertEqual(caught.exception.code, 'conflict')
        self.assertFalse([c for c in self.server.calls if c[0] != 'GET'])
        self.assertEqual(self.server.stored('/personal/example/demo', 'PASSWORD'), 'synthetic-old')

    def test_a_concurrent_create_is_a_conflict(self):
        self.server.account()
        self.server.fault(lambda m, r, q, body: m == 'POST' and r == '/api/v4/secrets/PASSWORD', 'status:400')
        with self.assertRaises(s.Coded) as caught:
            self.put_value('PASSWORD', 'synthetic')
        self.assertEqual(caught.exception.code, 'conflict')
        self.assertEqual(self.journal()[-1]['status'], 'refused')

    def test_readback_mismatch_is_reported_and_recorded_without_the_value(self):
        self.server.account(password='synthetic-old')

        def overwrite(server):
            server.envs['prod']['secrets'][('/personal/example/demo', 'PASSWORD')]['value'] = 'someone-else'
        self.server.fault(lambda m, r, q, body: m == 'PATCH', 'after', then=overwrite)
        with self.assertRaises(s.Coded) as caught:
            self.put_value('PASSWORD', SENTINEL)
        self.assertEqual(caught.exception.code, 'readback_mismatch')
        self.assertNotIn(SENTINEL, str(caught.exception))
        entry = self.journal()[-1]
        self.assertEqual((entry['status'], entry['code'], entry['version_after']), ('mismatch', 'readback_mismatch', 2))
        self.assertNotIn(SENTINEL.encode(), self.state_bytes())
        self.put_value('PASSWORD', 'synthetic-next')         # a mismatch does not block the next write

    def test_a_version_jump_is_a_concurrent_change_detected_after_the_fact(self):
        self.server.account(password='synthetic-old')

        def bump(server):
            server.envs['prod']['secrets'][('/personal/example/demo', 'PASSWORD')]['version'] += 1
        self.server.fault(lambda m, r, q, body: m == 'PATCH', 'after', then=bump)
        result = self.put_value('PASSWORD', 'synthetic-new')
        self.assertEqual((result['version'], result['concurrent_change'], result['verified']), (3, True, True))
        self.assertTrue(self.journal()[-1]['concurrent_change'])

    def test_unknown_outcome_blocks_until_an_explicit_acknowledged_write(self):
        self.server.account(password='synthetic-old')
        self.server.fault(lambda m, r, q, body: m == 'PATCH', 'lost_after')
        with self.assertRaises(s.Coded) as caught:
            self.put_value('PASSWORD', SENTINEL)
        self.assertEqual(caught.exception.code, 'unknown_outcome')
        self.assertEqual(len([c for c in self.server.calls if c[0] == 'PATCH']), 1)      # never replayed
        entry = self.journal()[-1]
        self.assertEqual((entry['status'], entry['field'], entry['accounts']), ('unknown', 'PASSWORD', [DEMO]))
        with self.assertRaises(s.Coded) as caught:
            self.put_value('PASSWORD', 'synthetic-again')
        self.assertEqual(caught.exception.code, 'unresolved_unknown')
        with self.assertRaises(s.Coded) as caught:
            self.write('remove_account')
        self.assertEqual(caught.exception.code, 'unresolved_unknown')
        self.put_value('TOTP_SEED', 'JBSWY3DPEHPK3PXP')     # another field of the account is not blocked
        self.assertIn({'status': 'unknown', 'action': 'set', 'field': 'PASSWORD'},
                      [{k: e[k] for k in ('status', 'action', 'field')} for e in self.tree()['unresolved_writes']])
        result = self.put_value('PASSWORD', 'synthetic-checked', acknowledge_unknown=True)
        self.assertTrue(result['verified'])
        statuses = [(e['action'], e['field'], e['status']) for e in self.journal()]
        self.assertIn(('set', 'PASSWORD', 'acknowledged'), statuses)
        self.assertEqual(self.tree()['unresolved_writes'], [])
        self.assertNotIn(SENTINEL.encode(), self.state_bytes())
        self.assertNotIn(base64.b64encode(SENTINEL.encode()), self.state_bytes())

    def test_server_errors_and_lost_answers_are_unknown_but_refusals_are_not(self):
        cases = (('status:500', 'unknown_outcome', 'unknown'), ('status:503', 'unknown_outcome', 'unknown'),
                 ('lost', 'unknown_outcome', 'unknown'), ('status:429', 'rate_limited', 'refused'),
                 ('status:403', 'refused', 'refused'), ('approval', 'refused', 'refused'))
        for kind, code, status in cases:
            self.server = FakeInfisical()
            self.server.account(password='synthetic-old')
            for f in pathlib.Path(self.tmp.name).iterdir():
                f.unlink()
            self.server.fault(lambda m, r, q, body: m == 'PATCH', kind)
            with self.subTest(kind=kind):
                with self.assertRaises(s.Coded) as caught:
                    self.put_value('PASSWORD', 'synthetic-new')
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(self.journal()[-1]['status'], status)

    def test_an_unverifiable_answer_is_unknown(self):
        self.server.account(password='synthetic-old')
        self.server.fault(lambda m, r, q, body: m == 'GET' and r == '/api/v4/secrets/PASSWORD', 'status:429')
        with self.assertRaises(s.Coded) as caught:
            self.put_value('PASSWORD', 'synthetic-new')
        self.assertEqual(caught.exception.code, 'unknown_outcome')
        self.assertEqual(self.journal()[-1]['status'], 'unknown')

    def test_writes_are_serialized_by_the_root_lock(self):
        self.server.account()
        import fcntl
        fd = os.open(pathlib.Path(self.tmp.name) / 'write.lock', os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with patch.object(pm, 'LOCK_SECONDS', 0.2), self.assertRaises(s.Coded) as caught:
                self.put_value('PASSWORD', 'synthetic')
            self.assertEqual(caught.exception.code, 'busy')
        finally:
            os.close(fd)
        self.assertFalse([c for c in self.server.calls if c[0] != 'GET'])
        self.put_value('PASSWORD', 'synthetic')

    def test_an_unsafe_or_unreadable_state_refuses_writes(self):
        self.server.account()
        (pathlib.Path(self.tmp.name) / 'journal.json').write_text('{"schema_version": 1, "entries": "x"}')
        os.chmod(pathlib.Path(self.tmp.name) / 'journal.json', 0o600)
        with self.assertRaises(s.Coded):
            self.put_value('PASSWORD', 'synthetic')
        (pathlib.Path(self.tmp.name) / 'journal.json').unlink()
        os.chmod(self.tmp.name, 0o755)
        with self.assertRaises(s.Coded):
            self.put_value('PASSWORD', 'synthetic')
        os.chmod(self.tmp.name, 0o700)
        with patch.object(pm, 'STATE', pathlib.Path(self.tmp.name) / 'missing'), self.assertRaises(s.Coded):
            self.put_value('PASSWORD', 'synthetic')
        self.assertFalse([c for c in self.server.calls if c[0] != 'GET'])

    def test_a_state_file_replaced_while_it_is_read_is_its_previous_version(self):
        # Integration (PES #149 W7): pm.tree reads the journal without the lock while a 4.4 write() (Hermes's rows) or
        # adoption's record cache replaces a state file. The reader's file then has no name (link count 0): it is the
        # complete previous version, never a refusal. A second name is still refused.
        pm.write_private('journal.json', {'schema_version': 1, 'entries': []})
        real_open, fired = os.open, []

        def racing_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if not fired and pathlib.Path(path).name == 'journal.json' and not flags & (os.O_WRONLY | os.O_RDWR):
                fired.append(True)
                pm.write_private('journal.json', {'schema_version': 1, 'entries': [], 'replaced': True})
            return fd
        with patch.object(pm.os, 'open', racing_open):
            self.assertEqual(pm.read_private('journal.json', 4096), {'schema_version': 1, 'entries': []})
        self.assertEqual((fired, pm.read_private('journal.json', 4096)['replaced']), ([True], True))
        os.link(pathlib.Path(self.tmp.name) / 'journal.json', pathlib.Path(self.tmp.name) / 'second-name')
        with self.assertRaises(s.Coded):
            pm.read_private('journal.json', 4096)

    def test_add_edit_and_remove_an_account(self):
        added = self.write('add_account', record={'label': 'Demo', 'username': 'demo-user', 'origins': ['https://example.com'],
                                                  'login_url': 'https://example.com/login'})
        self.assertTrue(pm.UUID4.fullmatch(added['id']))
        record = json.loads(self.get('EXAMPLE_DEMO_ACCOUNT'))
        self.assertEqual((record['service'], record['auth'], record['totp_auto'], record['id']),
                         ('example', 'password', False, added['id']))
        with self.assertRaises(s.Coded) as caught:
            self.write('add_account', record={'label': 'Again'})
        self.assertEqual(caught.exception.code, 'exists')
        edited = self.write('meta', changes={'label': 'Renamed', 'login_url': None, 'totp_auto': True}, expected_version=1)
        self.assertEqual((edited['version'], edited['changed']), (2, True))
        record = json.loads(self.get('EXAMPLE_DEMO_ACCOUNT'))
        self.assertEqual((record['label'], record['totp_auto'], record['id']), ('Renamed', True, added['id']))
        self.assertNotIn('login_url', record)
        self.assertEqual(self.write('meta', changes={'label': 'Renamed'})['changed'], False)
        for changes in ({'id': str(uuid.uuid4())}, {'schema_version': 2}, {'label': None}, {'auth': 'magic'}, {}):
            with self.subTest(changes=changes), self.assertRaises(s.Coded):
                self.write('meta', changes=changes)
        self.put_value('PASSWORD', 'synthetic')
        self.put_value('TOTP_SEED', 'JBSWY3DPEHPK3PXP')
        self.assertEqual(self.write('remove_field', field='TOTP_SEED', expected_version=1)['removed'], True)
        self.assertIsNone(self.server.stored('/personal/example/demo', 'TOTP_SEED'))
        removed = self.write('remove_account')
        self.assertEqual(removed['removed'], ['PASSWORD', 'ACCOUNT'])
        self.assertNotIn('/personal/example/demo', self.server.envs['prod']['folders'])
        deletes = [c[1] for c in self.server.calls if c[0] == 'DELETE']
        self.assertEqual(deletes[-3:-1], ['/api/v4/secrets/PASSWORD', '/api/v4/secrets/ACCOUNT'])
        self.assertTrue(deletes[-1].startswith('/api/v2/folders/'))

    def test_username_changes_are_metadata(self):
        self.server.account(password='synthetic')
        self.write('meta', changes={'username': 'renamed-user'})
        self.assertEqual(self.get('EXAMPLE_DEMO_USERNAME'), 'renamed-user')
        self.refused({'operation': 'pm.write', 'alias': 'password-manager', 'action': 'set', 'account': DEMO,
                      'field': 'USERNAME', 'value_b64': pm.value_to_b64('x')})
        self.refused({'operation': 'pm.write', 'alias': 'password-manager', 'action': 'set', 'account': DEMO,
                      'field': 'ACCOUNT', 'value_b64': pm.value_to_b64('{}')})

    def test_remove_refuses_folders_with_foreign_content(self):
        for extra in (lambda srv: srv.put('prod', '/personal/example/demo', 'OTHER', 'x'),
                      lambda srv: srv.mkdir('prod', '/personal/example/demo/nested')):
            self.server = FakeInfisical()
            self.server.account(password='synthetic')
            extra(self.server)
            with self.subTest(), self.assertRaises(s.Coded) as caught:
                self.write('remove_account')
            self.assertEqual(caught.exception.code, 'foreign_keys')
            self.assertFalse([c for c in self.server.calls if c[0] == 'DELETE'])
        with self.assertRaises(s.Coded):
            self.write('move_account', to='/work/example/demo/')

    def test_move_copies_verifies_then_deletes_and_keeps_the_id(self):
        record = self.server.account(password=' synthetic-edge ', totp='JBSWY3DPEHPK3PXP')
        result = self.write('move_account', to='/work/example/demo/')
        self.assertEqual((result['to'], result['copied']), ('/work/example/demo/', ['ACCOUNT', 'PASSWORD', 'TOTP_SEED']))
        self.assertNotIn('/personal/example/demo', self.server.envs['prod']['folders'])
        self.assertEqual(self.get('WORK_EXAMPLE_DEMO_PASSWORD'), ' synthetic-edge ')
        self.assertEqual(json.loads(self.get('EXAMPLE_DEMO_ACCOUNT'))['id'], record['id'])
        methods = [c[0] for c in self.server.calls if c[0] != 'GET']
        self.assertEqual(methods, ['POST', 'POST', 'POST', 'POST', 'DELETE', 'DELETE', 'DELETE', 'DELETE'])
        self.assertNotIn('/api/v4/secrets/move', [c[1] for c in self.server.calls])
        self.assertNotIn('/api/v2/folders/move', [c[1] for c in self.server.calls])

    def test_an_interrupted_move_blocks_both_paths_until_acknowledged(self):
        self.server.account(password='synthetic')
        self.server.fault(lambda m, r, q, body: m == 'POST' and r == '/api/v4/secrets/PASSWORD', 'status:429')
        with self.assertRaises(s.Coded) as caught:
            self.write('move_account', to='/work/example/demo/')
        self.assertEqual(caught.exception.code, 'rate_limited')
        entry = self.journal()[-1]
        self.assertEqual((entry['status'], entry['step']), ('interrupted', 'create:PASSWORD'))
        for account in (DEMO, '/work/example/demo/'):
            with self.subTest(account=account), self.assertRaises(s.Coded) as caught:
                self.write('meta', account=account, changes={'label': 'x'})
            self.assertEqual(caught.exception.code, 'unresolved_unknown')
        self.assertEqual(self.server.stored('/personal/example/demo', 'PASSWORD'), 'synthetic')   # source intact
        self.write('remove_account', account='/work/example/demo/', acknowledge_unknown=True)
        self.write('move_account', to='/work/example/demo/', acknowledge_unknown=True)
        self.assertEqual(self.get('WORK_EXAMPLE_DEMO_PASSWORD'), 'synthetic')

    def test_a_source_key_changed_during_a_move_is_kept_and_the_move_stops(self):
        # PM-6: each source key is read again just before it is deleted; a version or id other than the one copied
        # stops the move as an interrupted conflict, with the owner's newer value left in the source.
        for key in ('PASSWORD', 'TOTP_SEED', 'ACCOUNT'):
            with self.subTest(key=key):
                self.setUp()
                self.server.account(password='synthetic-old', totp='JBSWY3DPEHPK3PXP')
                source = '/personal/example/demo'
                newer = pm.encode(pm.canonical(dict(json.loads(pm.decode(self.server.stored(source, 'ACCOUNT'))),
                                                    label='Changed'))) \
                    if key == 'ACCOUNT' else 'synthetic-owner-new' if key == 'PASSWORD' else 'GEZDGNBVGY3TQOJQ'

                def owner_changed_the_original(server, key=key, newer=newer):
                    item = server.envs['prod']['secrets'][(source, key)]
                    item.update(value=newer, version=item['version'] + 1)
                self.server.fault(lambda m, r, q, body, key=key: m == 'POST' and r == '/api/v4/secrets/' + key,
                                  'after', then=owner_changed_the_original)
                with self.assertRaises(s.Coded) as caught:
                    self.write('move_account', to='/work/example/demo/')
                self.assertEqual(caught.exception.code, 'conflict')
                self.assertEqual(self.server.stored(source, key), newer, 'the newer original was deleted')
                entry = self.journal()[-1]
                self.assertEqual((entry['status'], entry['code'], entry['step']), ('interrupted', 'conflict',
                                                                                  'delete:' + key))
                deleted = [c[1].rsplit('/', 1)[1] for c in self.server.calls
                           if c[0] == 'DELETE' and c[3].get('secretPath') == source]
                self.assertNotIn(key, deleted)
                self.assertIn('/personal/example/demo', self.server.envs['prod']['folders'])
                for account in (DEMO, '/work/example/demo/'):
                    with self.assertRaises(s.Coded) as blocked:
                        self.write('meta', account=account, changes={'label': 'x'})
                    self.assertEqual(blocked.exception.code, 'unresolved_unknown')
        # What the CLI then says: not that nothing was written, but how to check the interrupted move.
        self.assertIn('omctl secrets tree', s.MESSAGES['conflict'])
        self.assertNotIn('nothing was written', s.MESSAGES['conflict'])

    def test_add_refuses_a_path_outside_the_layout_before_any_call(self):
        for account in ('/a/b/', '/a/b/c/d/', '/A/b/c/', '/a/b/c d/'):
            with self.subTest(account=account):
                self.refused({'operation': 'pm.write', 'alias': 'password-manager', 'action': 'add_account',
                              'account': account, 'record': {'label': 'x'}})
        self.assertEqual(self.server.calls, [])
        for record in ({'label': 'x', 'id': str(uuid.uuid4())}, {'label': 'x', 'password': 'y'}, {'origins': ['x']}, []):
            with self.subTest(record=record):
                self.refused({'operation': 'pm.write', 'alias': 'password-manager', 'action': 'add_account',
                              'account': DEMO, 'record': record})
        self.assertEqual(self.server.calls, [])

    def test_only_the_allowlisted_calls_are_made(self):
        self.server.account(password='synthetic', totp='JBSWY3DPEHPK3PXP')
        self.tree()
        self.get('EXAMPLE_DEMO_PASSWORD')
        self.put_value('PASSWORD', 'synthetic-2')
        self.write('meta', changes={'label': 'x'})
        self.write('add_account', account='/personal/example/other/', record={'label': 'Other'})
        self.write('move_account', account='/personal/example/other/', to='/work/example/other/')
        self.write('remove_field', field='TOTP_SEED')
        self.write('remove_account')
        seen = {(m, re.sub(r'/(?:folder|root)-[\w-]+$', '/{id}', re.sub(r'secrets/[A-Z_]+$', 'secrets/{key}', r)))
                for m, r, q, body in self.server.calls}
        self.assertEqual(seen, {('GET', '/api/v2/folders'), ('GET', '/api/v4/secrets'), ('GET', '/api/v4/secrets/{key}'),
                                ('POST', '/api/v4/secrets/{key}'), ('PATCH', '/api/v4/secrets/{key}'),
                                ('DELETE', '/api/v4/secrets/{key}'), ('POST', '/api/v2/folders'),
                                ('DELETE', '/api/v2/folders/{id}')})
        for method, route, query, body in self.server.calls:
            self.assertNotIn('forceDelete', json.dumps([query, body]))
            if route.startswith('/api/v4/secrets') and method == 'GET':
                self.assertEqual((query['expandSecretReferences'], query['includeImports'], query['type']),
                                 ('false', 'false', 'shared'))


# ---------- the broker transport ----------

class Transport(unittest.TestCase):
    def peer(self):
        peer = Mock()
        peer.credentials = (123, 1000, 1000)
        return peer

    def receive(self, payload):
        valid = (socket.SOL_SOCKET, socket.SCM_CREDENTIALS, struct.pack('3i', 123, 1000, 1000))
        conn = Mock()
        conn.recvmsg.side_effect = [(payload, [valid], 0, None), (b'', [], 0, None)]
        return b.receive(conn, self.peer())

    def test_client_call_maps_the_answer(self):
        # The broker client is om_pm_api.call (the CLI's, the controller's and Hermes's rows'): ported from the 4.4
        # CLI half's pm.call, which it replaced.
        with patch.object(s, 'exchange', return_value=b'{"ok":true,"result":{"value":"x"}}') as exchange:
            self.assertEqual(api.call({'operation': 'pm.get', 'alias': 'password-manager', 'name': 'A_B_PASSWORD'}),
                             {'value': 'x'})
        self.assertEqual(json.loads(exchange.call_args.args[0]),
                         {'operation': 'pm.get', 'alias': 'password-manager', 'name': 'A_B_PASSWORD'})
        for answer, code in ((b'{"ok":false,"code":"conflict"}', 'conflict'), (b'{"ok":false}', None),
                             (b'{"ok":false,"code":"invented"}', None), (b'{"ok":true,"values":{}}', None),
                             (b'{"ok":false,"code":"conflict","detail":"x"}', None), (b'[]', None)):
            with self.subTest(answer=answer), patch.object(s, 'exchange', return_value=answer), \
                    self.assertRaises(s.Refusal) as caught:
                api.call({'operation': 'pm.tree', 'alias': 'password-manager'})
            self.assertEqual(getattr(caught.exception, 'code', None), code)

    def test_vault_send_classifies_without_keeping_bodies(self):
        client = s.Client('https://app.infisical.com')
        client.token = 'synthetic-session'

        def http_error(status):
            return urllib.error.HTTPError('https://app.infisical.com/x', status, 'synthetic', {},
                                          io.BytesIO(json.dumps({'message': SENTINEL}).encode()))
        for status in (400, 403, 404, 429, 500, 503):
            with self.subTest(status=status), patch.object(client.opener, 'open', side_effect=http_error(status)), \
                    self.assertRaises(s.VaultStatus) as caught:
                client.send('PATCH', '/api/v4/secrets/X', {'secretValue': SENTINEL})
            self.assertEqual(caught.exception.status, status)
            self.assertEqual(caught.exception.code, {404: 'absent', 429: 'rate_limited'}.get(
                status, 'unavailable' if status >= 500 else 'refused'))
            self.assertNotIn(SENTINEL, str(caught.exception))
        for error in (urllib.error.URLError(ConnectionRefusedError()), urllib.error.URLError(socket.gaierror())):
            with self.subTest(error=error), patch.object(client.opener, 'open', side_effect=error), \
                    self.assertRaises(s.Refusal) as caught:
                client.send('GET', '/api/v2/folders')
            self.assertNotIsInstance(caught.exception, s.VaultLost)
        for error in (TimeoutError(SENTINEL), urllib.error.URLError(TimeoutError()), ConnectionResetError(SENTINEL)):
            with self.subTest(error=error), patch.object(client.opener, 'open', side_effect=error), \
                    self.assertRaises(s.VaultLost) as caught:
                client.send('PATCH', '/api/v4/secrets/X', {'secretValue': SENTINEL})
            self.assertNotIn(SENTINEL, str(caught.exception))
        for body in (b'not json', b'[]', b'{"a":1,"a":2}', b'x' * (1024 * 1024 + 1)):
            response = Mock()
            response.read.return_value = body
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            with self.subTest(body=body[:10]), patch.object(client.opener, 'open', return_value=response), \
                    self.assertRaises(s.VaultLost):
                client.send('POST', '/api/v2/folders', {})
        with patch.object(client.opener, 'open', side_effect=s.Refusal('redirect')), self.assertRaises(s.Refusal) as caught:
            client.send('DELETE', '/api/v2/folders/x', {})
        self.assertNotIsInstance(caught.exception, s.VaultLost)
        response = Mock()
        response.read.return_value = b'{"secret":{}}'
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with patch.object(client.opener, 'open', return_value=response) as opened:
            self.assertEqual(client.send('PATCH', '/api/v4/secrets/X', {'a': 1}), {'secret': {}})
        sent = opened.call_args.args[0]
        self.assertEqual((sent.get_method(), sent.full_url, sent.get_header('Authorization')),
                         ('PATCH', 'https://app.infisical.com/api/v4/secrets/X', 'Bearer synthetic-session'))

    def test_the_unit_keeps_its_confinement_and_gains_only_a_private_state_folder(self):
        unit = (ROOT / 'kit/templates/om-secrets-broker@.service').read_text()
        for line in ('User=root', 'CapabilityBoundingSet=', 'NoNewPrivileges=yes', 'ProtectSystem=strict',
                     'ProtectHome=yes', 'PrivateTmp=yes', 'PrivateDevices=yes', 'RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6',
                     'RestrictSUIDSGID=yes', 'RestrictNamespaces=yes', 'LockPersonality=yes', 'LimitCORE=0', 'UMask=0077',
                     'InaccessiblePaths=-/run/dbus -/run/systemd/private -/run/user -/root', 'RuntimeMaxSec=90',
                     'StateDirectory=om-secrets-broker', 'StateDirectoryMode=0700'):
            self.assertIn('\n' + line + '\n', unit)
        # R12 c (PES #149 PR B, a deliberate change): besides its state folder, only the certificate window's folder.
        self.assertEqual([line for line in unit.splitlines() if line.startswith('ReadWritePaths')],
                         ['ReadWritePaths=-/etc/om/browser-policies'])
        self.assertEqual(pm.CERT_WINDOW.parent, pathlib.Path('/etc/om/browser-policies'))
        self.assertEqual(pm.STATE, pathlib.Path('/var/lib/om-secrets-broker'))


class ExceptionHygiene(unittest.TestCase):
    """PM-7: value decoding, the broker's request parse and the CLI's client raise their refusal outside the except,
    so no original exception (a UnicodeError's object, a JSONDecodeError's doc) travels with it."""

    def refusal(self, call, *args, kind=s.Refusal):
        with self.assertRaises(kind) as caught:
            call(*args)
        error = caught.exception
        self.assertIsNone(error.__context__, 'the original exception is still attached')
        self.assertIsNone(error.__cause__)
        assert_clean_chain(self, error)
        return error

    def test_value_decoding(self):
        bad_utf8 = b'\xff' + HYGIENE_SENTINEL.encode()
        for call, args in ((pm.checked_text, ('\ud800' + HYGIENE_SENTINEL,)),
                           (pm.encode, (HYGIENE_SENTINEL + '\udfff',)),
                           (pm.decode, (pm.B64 + base64.b64encode(bad_utf8).decode(),)),
                           (pm.value_from_b64, (base64.b64encode(bad_utf8).decode(),)),
                           (pm.parsed_record, ('{"label":"' + HYGIENE_SENTINEL + '",', 'prod')),
                           (pm.checked_value, ('TOTP_SEED', 'AAA'))):
            with self.subTest(call=call.__name__):
                self.refusal(call, *args, kind=s.Coded)

    def test_a_stored_value_outside_its_limits(self):
        vault = Mock()
        vault.read.return_value = {'stored': 'A' * (pm.MAX_TOTP + 1), 'version': 1, 'id': 'x'}
        self.assertEqual(self.refusal(pm.read_field, vault, DEMO_PARTS, 'TOTP_SEED', kind=s.Coded).code, 'malformed')

    def test_a_totp_library_failure(self):
        broken = types.ModuleType('pyotp')

        class TOTP:
            def __init__(self, secret):
                raise ValueError(HYGIENE_SENTINEL + secret)
        broken.TOTP = TOTP
        with patch.dict(sys.modules, {'pyotp': broken}):
            self.refusal(pm.totp_code, 'JBSWY3DPEHPK3PXP', kind=s.Coded)

    def test_the_cli_client_and_its_input(self):
        for answer in (('{"ok":true,"result":{"value":"' + HYGIENE_SENTINEL + '"},').encode(),
                       b'\xff{"ok":true,"result":{"value":"' + HYGIENE_SENTINEL.encode() + b'"}}'):
            with self.subTest(answer=answer[:8]), patch.object(s, 'exchange', return_value=answer):
                self.refusal(api.call, {'operation': 'pm.get', 'alias': 'password-manager', 'name': 'A_B_PASSWORD'})
        # The CLI's value input is om_pm_cli.read_value now (ported from the 4.4 pm.read_value): not UTF-8 is an
        # explained refusal, raised outside the except that saw the input.
        stdin = io.TextIOWrapper(io.BytesIO(b'\xff' + HYGIENE_SENTINEL.encode()))
        with patch('sys.stdin', stdin):
            self.refusal(cli.read_value, True, kind=s.Explained)

    def test_the_broker_request_parse(self):
        valid = (socket.SOL_SOCKET, socket.SCM_CREDENTIALS, struct.pack('3i', 123, 1000, 1000))
        peer = Mock()
        peer.credentials = (123, 1000, 1000)
        for payload in (('{"operation":"pm.write","value_b64":"' + HYGIENE_SENTINEL + '",').encode(),
                        b'\xff{"value_b64":"' + HYGIENE_SENTINEL.encode() + b'"}'):
            conn = Mock()
            conn.recvmsg.side_effect = [(payload, [valid], 0, None), (b'', [], 0, None)]
            with self.subTest(payload=payload[:8]):
                self.refusal(b.receive, conn, peer)

    def test_a_lost_write_answer_reaches_the_journal_caller_clean(self):
        # The whole path: a real Client whose answer is malformed, through Vault._write's unknown outcome.
        client = s.Client('https://app.infisical.com')
        client.token = 'synthetic-session'
        response = Mock()
        response.read.return_value = ('{"secret":{"secretValue":"' + HYGIENE_SENTINEL + '"},').encode()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        vault = pm.Vault(client, 'https://app.infisical.com', PROJECT, 'prod')
        with patch.object(client.opener, 'open', return_value=response), self.assertRaises(s.Coded) as caught:
            vault.update('/personal/example/demo', 'PASSWORD', 'synthetic-request')
        self.assertEqual(caught.exception.code, 'unknown_outcome')
        assert_clean_chain(self, caught.exception)


# ---------- binding the project ----------

class Binding(unittest.TestCase):
    BOOT = {'clientId': 'synthetic', 'clientSecret': 'synthetic'}

    def reader(self, catalog):
        return lambda path, private=False: copy.deepcopy(self.BOOT if path == s.BOOTSTRAP else catalog)

    def test_plan_changes_nothing_and_apply_writes_schema_4_with_the_same_bootstrap(self):
        for apply in (False, True):
            with patch.object(s, 'protected_json', side_effect=self.reader(v3())), \
                    patch.object(setup, 'transact', return_value={'catalog_changes': True}) as transact, \
                    patch.object(setup, 'start_adoption', return_value={'unit': setup.ADOPTION, 'ok': True}) as adopt, \
                    patch('builtins.print') as printed:
                self.assertEqual(setup.bind_password_manager(PROJECT, True, apply), 0)
            self.assertEqual(adopt.call_count, 1 if apply else 0)
            data, applied = transact.call_args.args
            self.assertEqual(applied, apply)
            self.assertEqual(data['bootstrap'], self.BOOT)
            self.assertEqual(data['catalog']['schema_version'], 4)
            self.assertEqual(data['catalog']['password_manager'], {'project_id': PROJECT, 'environments': ['prod', 'dev']})
            self.assertEqual({k: v for k, v in data['catalog'].items() if k not in ('schema_version', 'password_manager')},
                             {k: v for k, v in v3().items() if k != 'schema_version'})
            summary = json.loads(printed.call_args.args[0])
            self.assertEqual(summary['password_manager']['before'], None)
            self.assertNotIn('synthetic', printed.call_args.args[0])

    def test_invalid_bindings_never_reach_the_transaction(self):
        for project in (DOMAINS['providers'], RECOVERY, PROJECT.upper(), 'not-a-uuid'):
            with self.subTest(project=project), patch.object(s, 'protected_json', side_effect=self.reader(v3())), \
                    patch.object(setup, 'transact') as transact, self.assertRaises(s.Refusal):
                setup.bind_password_manager(project)
            transact.assert_not_called()
        with patch.object(s, 'protected_json', side_effect=FileNotFoundError), patch.object(setup, 'transact') as transact, \
                self.assertRaises(s.Refusal):
            setup.bind_password_manager(PROJECT)
        transact.assert_not_called()

    def test_main_routes_the_command_and_refuses_without_values(self):
        with patch.object(setup, 'require_host'), patch.object(setup.os, 'getuid', return_value=0), \
                patch.object(setup.os, 'geteuid', return_value=0), \
                patch.object(setup, 'bind_password_manager', return_value=0) as bind:
            self.assertEqual(setup.main(['password-manager', PROJECT, '--with-dev', 'apply']), 0)
            bind.assert_called_once_with(PROJECT, True, True)
            setup.main(['password-manager', PROJECT])
            bind.assert_called_with(PROJECT, False, False)
        with patch.object(setup, 'require_host'), patch.object(setup.os, 'getuid', return_value=1000), \
                patch('builtins.print') as printed:
            self.assertEqual(setup.main(['password-manager', PROJECT, 'apply']), 3)
        self.assertIn('values withheld', printed.call_args.args[0])

    def test_the_real_transaction_keeps_the_previous_catalog_and_reads_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp)
            (p / 'catalog.json').write_text(json.dumps(v3()))
            (p / 'bootstrap.json').write_text(json.dumps(self.BOOT))
            real = os.fstat

            def protected(path, private=False):
                return json.loads(pathlib.Path(path).read_text())

            def stat_root(fd):
                st = real(fd)
                return Mock(st_uid=0, st_mode=st.st_mode, st_nlink=st.st_nlink)
            with patch.object(s, 'CONFIG', p / 'catalog.json'), patch.object(s, 'BOOTSTRAP', p / 'bootstrap.json'), \
                    patch.object(s, 'protected_json', side_effect=protected), \
                    patch.object(setup, 'directory', side_effect=lambda create: os.open(p, os.O_RDONLY | os.O_DIRECTORY)), \
                    patch.object(setup.os, 'fstat', side_effect=stat_root), patch.object(setup, 'run') as run, \
                    patch('builtins.print'):
                mask = os.umask(0o077)
                try:
                    setup.bind_password_manager(PROJECT, False, True)
                finally:
                    os.umask(mask)
            written = json.loads((p / 'catalog.json').read_text())
            self.assertEqual((written['schema_version'], written['password_manager']),
                             (4, {'project_id': PROJECT, 'environments': ['prod']}))
            previous = list(p.glob('.catalog.previous.*.json'))
            self.assertEqual(len(previous), 1)
            self.assertEqual(json.loads(previous[0].read_text()), v3())
            self.assertEqual(json.loads((p / 'bootstrap.json').read_text()), self.BOOT)
            self.assertFalse((p / '.configure.pending').exists())
            # Both sockets enabled and checked, then the new binding's adoption (PES #149).
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             [['systemctl', 'enable', '--now', 'om-secrets-broker.socket'],
                              ['systemctl', 'is-active', '--quiet', 'om-secrets-broker.socket'],
                              ['systemctl', 'enable', '--now', 'om-secrets-relay.socket'],
                              ['systemctl', 'is-active', '--quiet', 'om-secrets-relay.socket'],
                              ['systemctl', 'start', 'om-pm-adopt.service']])

    def _run_real_bind(self, initial, primary, with_dev):
        settings = copy.deepcopy(setup.om_settings.fallback_values())
        settings['passwords']['environment'] = primary
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp)
            (p / 'catalog.json').write_text(json.dumps(initial))
            (p / 'bootstrap.json').write_text(json.dumps(self.BOOT))
            real = os.fstat

            def protected(path, private=False):
                return json.loads(pathlib.Path(path).read_text())

            def stat_root(fd):
                st = real(fd)
                return Mock(st_uid=0, st_mode=st.st_mode, st_nlink=st.st_nlink)

            with patch.object(setup.om_settings, 'core_snapshot', return_value=settings), \
                    patch.object(s, 'CONFIG', p / 'catalog.json'), patch.object(s, 'BOOTSTRAP', p / 'bootstrap.json'), \
                    patch.object(s, 'protected_json', side_effect=protected), \
                    patch.object(setup, 'directory', side_effect=lambda create: os.open(p, os.O_RDONLY | os.O_DIRECTORY)), \
                    patch.object(setup.os, 'fstat', side_effect=stat_root), patch.object(setup, 'run'), \
                    patch('builtins.print'):
                mask = os.umask(0o077)
                try:
                    rc = setup.bind_password_manager(PROJECT, with_dev, True)
                finally:
                    os.umask(mask)
                raw = (p / 'catalog.json').read_bytes()
                written = s.checked_catalog(json.loads(raw.decode('utf-8')))
                return rc, raw, written

    def test_prod_and_dev_binding_writes_byte_identical_catalog(self):
        for with_dev, envs, aliases in ((False, ['prod'], ['password-manager']),
                                        (True, ['prod', 'dev'], ['password-manager', 'password-manager-dev'])):
            with self.subTest(with_dev=with_dev):
                initial = v3()
                expected = copy.deepcopy(initial)
                expected['schema_version'] = 4
                expected['password_manager'] = {'project_id': PROJECT, 'environments': envs}
                rc, raw, written = self._run_real_bind(initial, 'prod', with_dev)
                self.assertEqual(rc, 0)
                self.assertEqual(raw, json.dumps(expected).encode('utf-8'))
                self.assertEqual(written, expected)
                self.assertEqual(list(s.pm_aliases(written['password_manager'])), aliases)

    def test_settings_environment_is_used_and_read_back(self):
        cases = (
            ('staging', False, ['staging'], ['password-manager']),
            ('staging', True, ['staging', 'dev'], ['password-manager', 'password-manager-dev']),
        )
        for primary, with_dev, expected_envs, expected_aliases in cases:
            with self.subTest(primary=primary, with_dev=with_dev):
                rc, _, written = self._run_real_bind(v3(), primary, with_dev)
                self.assertEqual(rc, 0)
                self.assertEqual(written['password_manager'], {'project_id': PROJECT, 'environments': expected_envs})
                self.assertEqual(s.pm_binding(written, 'password-manager'), (PROJECT, primary))
                if with_dev:
                    self.assertEqual(s.pm_binding(written, 'password-manager-dev'), (PROJECT, 'dev'))
                else:
                    with self.assertRaises(s.Coded) as caught:
                        s.pm_binding(written, 'password-manager-dev')
                    self.assertEqual(caught.exception.code, 'not_bound')
                with patch.object(s, 'protected_json', return_value=written), \
                        patch('sys.stdout', new_callable=io.StringIO) as out:
                    self.assertEqual(s.execute('status'), 0)
                status = json.loads(out.getvalue())
                self.assertEqual(status['password_manager'],
                                 {'project_id': PROJECT, 'environments': expected_envs, 'aliases': expected_aliases})
        # Rebinding an existing prod catalog after switching settings.toml to staging succeeds cleanly.
        rc, _, rebound = self._run_real_bind(pm_catalog(('prod',)), 'staging', False)
        self.assertEqual(rc, 0)
        self.assertEqual(rebound['password_manager'], {'project_id': PROJECT, 'environments': ['staging']})

    def test_changing_or_unreadable_settings_does_not_affect_existing_binding_reads(self):
        stored = pm_catalog(('prod', 'dev'))
        changed = copy.deepcopy(setup.om_settings.fallback_values())
        changed['passwords']['environment'] = 'staging'
        with patch.object(setup.om_settings, 'core_snapshot', return_value=changed):
            self.assertIs(s.checked_catalog(stored), stored)
            self.assertEqual(s.pm_binding(stored, 'password-manager'), (PROJECT, 'prod'))
            self.assertEqual(s.pm_binding(stored, 'password-manager-dev'), (PROJECT, 'dev'))
            with patch.object(s, 'protected_json', return_value=stored), \
                    patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(s.execute('status'), 0)
            self.assertEqual(json.loads(out.getvalue())['password_manager'],
                             {'project_id': PROJECT, 'environments': ['prod', 'dev'],
                              'aliases': ['password-manager', 'password-manager-dev']})
        with patch.object(setup.om_settings, 'core_snapshot',
                          side_effect=setup.om_settings.SettingsError('unreadable settings')), \
                patch.object(s, 'protected_json', side_effect=self.reader(stored)), \
                patch.object(setup, 'transact') as transact:
            with self.assertRaises(s.Refusal):
                setup.bind_password_manager(PROJECT, False, True)
            transact.assert_not_called()
            self.assertIs(s.checked_catalog(stored), stored)
            self.assertEqual(s.pm_binding(stored, 'password-manager'), (PROJECT, 'prod'))
            self.assertEqual(s.pm_binding(stored, 'password-manager-dev'), (PROJECT, 'dev'))
            with patch.object(s, 'protected_json', return_value=stored), \
                    patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(s.execute('status'), 0)
            self.assertEqual(json.loads(out.getvalue())['password_manager']['aliases'],
                             ['password-manager', 'password-manager-dev'])

    def test_unfit_settings_environments_refuse_before_any_write(self):
        cases = (
            ('dev_primary', 'dev', False, 'primary environment cannot be dev'),
            ('dev_with_dev', 'dev', True, 'primary environment cannot be dev'),
            ('unknown', 'qa', False, 'must be prod or staging'),
            ('uppercase', 'DEV', False, 'must be prod or staging'),
            ('empty', '', False, 'must be prod or staging'),
            ('traversal', '../dev', False, 'must be prod or staging'),
            ('non_string', None, False, 'must be prod or staging'),
        )
        for label, primary, with_dev, pattern in cases:
            settings = copy.deepcopy(setup.om_settings.fallback_values())
            settings['passwords']['environment'] = primary
            with self.subTest(label=label), \
                    patch.object(setup.om_settings, 'core_snapshot', return_value=settings), \
                    patch.object(s, 'protected_json', side_effect=self.reader(v3())) as reader, \
                    patch.object(setup, 'transact') as transact, \
                    self.assertRaisesRegex(s.Refusal, pattern):
                setup.bind_password_manager(PROJECT, with_dev, True)
            reader.assert_not_called()
            transact.assert_not_called()

    def test_local_web_address_rule_stays_dev_only(self):
        for origin in ('http://localhost:8000', 'http://127.0.0.1:8000'):
            self.assertEqual(pm.checked_origin(origin, 'dev'), origin)
            self.assertEqual(api.checked_origin(origin, 'dev'), origin)
            for env in ('prod', 'staging'):
                with self.subTest(origin=origin, env=env):
                    with self.assertRaises(s.Coded):
                        pm.checked_origin(origin, env)
                    with self.assertRaises(ValueError):
                        api.checked_origin(origin, env)

    def test_staging_binding_runs_adopt_broker_ops_status_sync_notes_and_release_migration(self):
        import om_pm_store as pms
        import om_release
        server = FakeInfisical(environments=('staging', 'dev'))
        staging_account = server.account(DEMO_PARTS, env='staging', password='synthetic-staging-pw', note='staging-note')
        server.account(('work', 'local', 'dev1'), env='dev', password='synthetic-dev-pw',
                       origins=['http://localhost:8000'])
        catalog = pm_catalog(('staging', 'dev'))
        client_factory = lambda: FakeClient(server)
        owner_ctx = {'principal': api.OWNER, 'mode': s.OWNER_MODES[0]}
        with tempfile.TemporaryDirectory() as tmp:
            state = pathlib.Path(tmp)
            st = pms.Store(state)
            with patch.object(pm, 'STATE', state):
                adopted = pm.adopt(catalog, client_factory, store=st)
                self.assertEqual(adopted['partitions']['prod']['state'], 'complete')
                self.assertEqual(adopted['partitions']['prod']['adopted'], 1)
                self.assertEqual(adopted['partitions']['dev']['state'], 'complete')
                self.assertEqual(adopted['partitions']['dev']['adopted'], 1)
                body = st.body()
                self.assertIn(staging_account['id'], body['partitions']['prod']['accounts'])
                self.assertEqual(body['partitions']['prod']['adoption']['source']['environment'], 'staging')
                status = pm.serve({'operation': 'pm.status'}, catalog, owner_ctx, lambda: None, client_factory)
                self.assertTrue(status['partitions']['prod']['bound'])
                self.assertTrue(status['partitions']['dev']['bound'])
                tree = pm.serve({'operation': 'pm.tree', 'alias': 'password-manager'}, catalog, owner_ctx,
                                lambda: None, client_factory)
                self.assertEqual(tree['source']['partition'], 'prod')
                self.assertEqual([a['id'] for a in tree['accounts']], [staging_account['id']])
                got = pm.serve({'operation': 'pm.get', 'alias': 'password-manager',
                                'account': staging_account['id'], 'field': 'PASSWORD'},
                               catalog, owner_ctx, lambda: None, client_factory)
                self.assertEqual(got['value'], 'synthetic-staging-pw')
                # Localhost origin stays refused on password-manager even when bound to staging.
                ui_ctx = {'principal': api.OWNER_UI, 'mode': s.OWNER_MODES[0]}
                with self.assertRaises(s.Coded) as caught:
                    pm.serve({'operation': 'pm.fill', 'alias': 'password-manager',
                              'account': staging_account['id'], 'field': 'PASSWORD',
                              'origin': 'http://localhost:8000'},
                             catalog, ui_ctx, lambda: None, client_factory)
                self.assertEqual(caught.exception.code, 'refused')
                # sync_notes writes the unsynced note to the remote staging environment.
                note_counts = pm.sync_notes(catalog, client_factory)
                self.assertEqual((note_counts['synced'], note_counts['failed']), (1, 0))
                self.assertIsNotNone(server.stored('/' + '/'.join(DEMO_PARTS), 'NOTE', env='staging'))
            # Release migration adopts into a fresh store and names the remote environments in its status text.
            with tempfile.TemporaryDirectory() as fresh_tmp:
                fresh_state = pathlib.Path(fresh_tmp)
                fresh_store = pms.Store(fresh_state)

                def fake_run(argv, timeout=20):
                    if argv[:2] == ['systemctl', 'start']:
                        pm.adopt(catalog, client_factory, store=fresh_store)
                    return 0, ''

                with patch.object(pm, 'STATE', fresh_state):
                    outcome, text = om_release.migrate_password_manager(
                        catalog=catalog, store=fresh_store, run=fake_run)
            self.assertEqual(outcome, 'done', text)
            self.assertIn('staging complete (1 adopted, 0 not adopted)', text)
            self.assertIn('dev complete (1 adopted, 0 not adopted)', text)

    def test_existing_prod_store_and_journal_read_unchanged(self):
        import om_pm_store as pms
        server = FakeInfisical(environments=('prod', 'dev'))
        prod_account = server.account(DEMO_PARTS, env='prod', password='synthetic-prod-pw')
        catalog = pm_catalog(('prod', 'dev'))
        client_factory = lambda: FakeClient(server)
        owner_ctx = {'principal': api.OWNER, 'mode': s.OWNER_MODES[0]}
        with tempfile.TemporaryDirectory() as tmp:
            state = pathlib.Path(tmp)
            st = pms.Store(state)
            with patch.object(pm, 'STATE', state):
                pm.adopt(catalog, client_factory, store=st)
                journal = pm.Journal(PROJECT, 'prod')
                opened = journal.start('set', ['/' + '/'.join(DEMO_PARTS)], field='PASSWORD')
                tree = pm.serve({'operation': 'pm.tree', 'alias': 'password-manager'}, catalog, owner_ctx,
                                lambda: None, client_factory)
                self.assertEqual([a['id'] for a in tree['accounts']], [prod_account['id']])
                self.assertEqual([e['id'] for e in tree['unresolved_writes']], [opened['id']])
                status = pm.serve({'operation': 'pm.status'}, catalog, owner_ctx, lambda: None, client_factory)
                self.assertTrue(status['partitions']['prod']['bound'])
                self.assertTrue(status['partitions']['dev']['bound'])


if __name__ == '__main__':
    unittest.main()
