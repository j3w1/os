"""Ordinary vault tests: synthetic in-memory Infisical, private state in a temporary directory; never live."""
import support
import copy
import io
import json
import os
import pathlib
import struct
import tempfile
import unittest
import urllib.parse
from unittest.mock import Mock, patch

import om_admin_fam_owner as fam
from om_admin_exec import StepError
from omctl import cli as public_cli, registry
import om_password_manager as pm
import om_pm_api as principal
import om_secrets as s
import om_secrets_broker as broker
import om_secrets_setup as setup
import om_vault as v
import om_vault_api as api
import om_vault_cli as vault_cli
from test_secrets import catalog

VALUE = 'synthetic-value-one'
OTHER = 'synthetic-value-two'
META = 'synthetic-private-metadata'
MAIN_DOMAIN = api.DOMAINS[0]
TARGET = MAIN_DOMAIN + ':dev:/FIXTURE'
PUBLIC_TARGET = MAIN_DOMAIN + ':dev:/om-fixtures/PUBLIC_CLI'
ITEM = 'v0123456789abcdef'


def granted():
    c = catalog(); c['schema_version'] = 5
    c['domain_access'] = {d: {'environments': ['dev', 'prod'], 'writable': True} for d in api.DOMAINS}
    return c


class FakeClient:
    def __init__(self):
        self.calls, self.db, self.dirs = [], {}, {}
        self.token = None
        self.failures, self.listings = {}, {}
        self.jump, self.mismatch, self.metadata_change, self.delete_stays = False, False, False, False
        self.before_write = lambda: None
        self.read_hook = lambda: None
        self.write_count = 0

    def authenticate(self):
        if self.token is None:
            self.calls.append(('POST', '/api/v1/auth/universal-auth/login', {}, None))
            self.token = 'synthetic-session'

    def put(self, project, env='dev', path='/', key='FIXTURE', stored=VALUE, version=1):
        self.db[(project, env, path, key)] = {'secretKey': key, 'environment': env, 'secretPath': path,
            'type': 'shared', 'secretValue': stored, 'version': version, 'id': 'fixture-secret-id',
            'secretComment': META, 'tags': [{'id': 'fixture-tag', 'name': META}],
            'secretMetadata': [{'key': 'fixture-meta', 'value': META}]}

    def send(self, method, url, body=None):
        parsed = urllib.parse.urlsplit(url)
        path, query = parsed.path, dict(urllib.parse.parse_qsl(parsed.query))
        self.calls.append((method, path, copy.deepcopy(query), copy.deepcopy(body)))
        fault = self.failures.get((method, path))
        if callable(fault):
            fault = fault(query, body)
        if isinstance(fault, BaseException):
            raise fault
        project = (body or query)['projectId']; env = (body or query)['environment']
        where = (body or query).get('secretPath', '/')
        if path == '/api/v2/folders':
            dirs = self.dirs.setdefault((project, env), {})
            if method == 'GET':
                base = query['path']
                rows = []
                for folder, folder_id in dirs.items():
                    parent, name = folder.rsplit('/', 1); parent = parent or '/'
                    if (query['recursive'] == 'true' and folder.startswith(base.rstrip('/') + '/')) or parent == base:
                        rows.append({'id': folder_id, 'name': name, 'parentId': dirs.get(parent)})
                return {'folders': rows, **self.listings.get('folders', {})}
            self.before_write()
            folder = body['path'].rstrip('/') + '/' + body['name']
            if folder in dirs:
                raise s.VaultStatus(409)
            dirs[folder] = 'folder-' + str(len(dirs))
            return {'folder': {'id': dirs[folder]}}
        if path == '/api/v4/secrets':
            rows = []
            for (p, e, folder, _), row in self.db.items():
                if p == project and e == env and (folder == where or
                        query['recursive'] == 'true' and folder.startswith(where.rstrip('/') + '/')):
                    rows.append({k: copy.deepcopy(val) for k, val in row.items() if k != 'secretValue'})
            return {'secrets': rows, **self.listings.get('secrets', {})}
        key = urllib.parse.unquote(path.removeprefix('/api/v4/secrets/'))
        identity = (project, env, where, key)
        row = self.db.get(identity)
        if method == 'GET':
            self.read_hook()
            if row is None:
                raise s.VaultStatus(404)
            return {'secret': copy.deepcopy(row)}
        self.before_write(); self.write_count += 1
        if method == 'POST' and row is not None:
            raise s.VaultStatus(409)
        if method != 'POST' and row is None:
            raise s.VaultStatus(404)
        if method == 'DELETE':
            if not self.delete_stays:
                self.db.pop(identity)
            return {'secret': copy.deepcopy(row)}
        stored = body['secretValue'].strip().replace('${LITERAL}', 'expanded-by-fixture')
        if self.mismatch:
            stored = OTHER
        if row is None:
            self.put(project, env, where, key, stored)
            row = self.db[identity]
            for name in v.METADATA:
                row[name] = copy.deepcopy(body.get(name))
            if 'tagIds' in body:
                row['tags'] = [{'id': tag_id, 'name': META} for tag_id in body['tagIds']]
        else:
            row['secretValue'] = stored
            row['version'] += 2 if self.jump else 1
            if self.metadata_change:
                row['secretComment'] = 'changed-fixture-metadata'
        return {'secret': copy.deepcopy(row)}


class VaultCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = pathlib.Path(self.tmp.name)
        self.patch = patch.object(pm, 'STATE', self.state); self.patch.start(); self.addCleanup(self.patch.stop)
        self.c = granted(); self.client = FakeClient()
        self.project = self.c['domains'][MAIN_DOMAIN]
        self.context = {'principal': principal.OWNER, 'mode': principal.MODE_LOGIN, 'unit': 'session-fixture.scope',
                        'socket': 'broker'}
        self.factory = Mock(return_value=self.client)
        self.check = Mock()

    def call(self, operation, **fields):
        return v.serve({'operation': 'vault.' + operation, **fields}, self.c, self.context, self.check, self.factory)

    def error(self, code, operation, **fields):
        with self.assertRaises(s.Coded) as caught:
            self.call(operation, **fields)
        self.assertEqual(caught.exception.code, code)
        self.assertNotIn(VALUE, str(caught.exception)); self.assertNotIn(META, str(caught.exception))
        return caught.exception

    def set_value(self, **fields):
        return self.call('set', target=TARGET, value_b64=api.to_b64(OTHER), **fields)

    def journal(self):
        return json.loads((self.state / v.JOURNAL).read_text())['entries']


class VaultTests(VaultCase):
    def test_target_forms_and_exact_alias_no_fallback(self):
        for fields in ({'target': TARGET}, {'target_ref': api.target_ref(TARGET)}, {'alias': 'fixture', 'name': 'FIXTURE'}):
            with self.subTest(fields=fields):
                result = self.call('plan', op='create', **fields)
                self.assertEqual(result['target'], TARGET)
                self.assertEqual(result['target_ref'], api.target_ref(TARGET))
                self.assertIsNone(result['version']); self.assertIsNone(result['code'])
        self.assertFalse((self.state / v.JOURNAL).exists())
        self.assertEqual(self.client.write_count, 0)

    def test_all_target_and_request_refusals_before_authentication(self):
        cases = [('excluded', {'target': 'owner-recovery:dev:/FIXTURE'}),
                 ('excluded', {'target': MAIN_DOMAIN + ':dev:/INFISICAL_TOKEN'}),
                 ('excluded', {'target': MAIN_DOMAIN + ':dev:/clientSecret'}),
                 ('excluded', {'alias': 'password-manager', 'name': 'FIXTURE'}),
                 ('unknown_target', {'target': 'unregistered:dev:/FIXTURE'}),
                 ('unknown_target', {'target': MAIN_DOMAIN + ':missing:/FIXTURE'}),
                 ('unknown_target', {'target': MAIN_DOMAIN + ':dev://FIXTURE'}),
                 ('unknown_target', {'target_ref': 'ce1.bad'}),
                 ('unknown_target', {'alias': 'fixture', 'name': 'NO_SUCH_BINDING'}),
                 ('unknown_target', {}), ('unknown_target', {'alias': 'fixture'}),
                 ('ambiguous', {'target': TARGET, 'alias': 'fixture', 'name': 'FIXTURE'}),
                 ('refused', {'target': TARGET, 'project_id': self.project}),
                 ('refused', {'target': TARGET, 'expected_version': True}),
                 ('refused', {'target': TARGET, 'acknowledge_unknown': 'yes'}),
                 ('refused', {'target': TARGET, 'value_b64': 'not-base64'}),
                 ('refused', {'target': TARGET, 'value_b64': api.to_b64('')}),
                 ('refused', {'target': TARGET, 'value_b64': api.to_b64('synthetic\x00fixture')})]
        for code, fields in cases:
            self.factory.reset_mock()
            fields = {'value_b64': api.to_b64(OTHER), **fields}
            with self.subTest(code=code, fields=set(fields)):
                self.error(code, 'set', **fields)
                self.factory.assert_not_called()
        for writable in (None, False):
            if writable is None:
                self.c.pop('domain_access')
            else:
                self.c = granted(); self.c['domain_access'][MAIN_DOMAIN]['writable'] = False
            self.factory.reset_mock()
            self.error('not_granted', 'create', target=TARGET, value_b64=api.to_b64(VALUE))
            self.factory.assert_not_called()
            result = self.call('plan', op='create', target=TARGET)
            self.assertEqual(result['code'], 'not_granted'); self.assertFalse(result['allowed'])
            self.factory.assert_not_called()

    def test_plan_exact_fields_existence_versions_and_semantic_codes(self):
        self.client.put(self.project)
        result = self.call('plan', op='set', target=TARGET, expected_version=1)
        self.assertEqual(set(result), {'op', 'target', 'target_ref', 'exists', 'version', 'expected_version_ok',
                                      'folders_missing', 'blocking', 'recovery_room', 'allowed', 'code'})
        self.assertTrue(result['expected_version_ok']); self.assertTrue(result['exists'])
        for action, expected, code in [('create', None, 'exists'), ('set', 2, 'conflict'), ('delete', 0, 'conflict')]:
            fields = {} if expected is None else {'expected_version': expected}
            self.assertEqual(self.call('plan', op=action, target=TARGET, **fields)['code'], code)
        self.client.db.clear()
        self.assertEqual(self.call('plan', op='set', target=TARGET)['code'], 'absent')
        self.assertEqual(self.call('plan', op='create', target=MAIN_DOMAIN + ':dev:/missing/FIXTURE')['folders_missing'], ['/missing'])
        self.assertFalse(list(self.state.iterdir()))

    def test_tree_only_metadata_complete_empty_folders_and_alias_ops(self):
        self.client.put(self.project)
        self.client.put(self.project, key='INFISICAL_FIXTURE')
        self.client.put(self.project, key='VAULT_FIXTURE')
        self.client.put(self.project, key='clientId')
        self.client.put(self.project, key='UNMAPPED')
        self.client.dirs[(self.project, 'dev')] = {'/empty': 'empty-id', '/bad name': 'bad-id'}
        before = copy.deepcopy(self.c)
        result = self.call('tree')
        self.assertTrue(result['complete']); self.assertEqual(result['schema'], api.TREE_SCHEMA)
        self.assertEqual(result['source'], 'live'); self.assertEqual(result['caller'], principal.OWNER)
        leaf = result['domains'][0]['environments'][0]
        self.assertEqual(leaf['reserved_hidden'], 3)
        self.assertEqual({k['key'] for k in leaf['keys']}, {'FIXTURE', 'UNMAPPED'})
        bound = next(k for k in leaf['keys'] if k['key'] == 'FIXTURE')
        self.assertEqual(bound['ops'], ['get', 'set', 'delete'])
        self.assertEqual(bound['aliases'][0]['runtime'], ['APP_VALUE'])
        empty = next(f for f in leaf['folders'] if f['path'] == '/empty')
        self.assertEqual(empty['keys'], 0); self.assertEqual(empty['ops'], ['create'])
        self.assertFalse(next(f for f in leaf['folders'] if f['path'] == '/bad name')['addressable'])
        self.assertEqual(before, self.c)
        for value in (VALUE, META, 'secretComment', 'secretMetadata', 'secretValue'):
            self.assertNotIn(value, json.dumps(result))
        self.assertFalse(any(path.startswith('/api/v4/secrets/') for _, path, _, _ in self.client.calls))
        self.context['principal'] = principal.ORCA_AGENT
        result = self.call('tree', domain=MAIN_DOMAIN, environment='dev')
        self.assertIn('get', result['domains'][0]['environments'][0]['keys'][0]['ops'])

    def test_tree_every_partial_reason_and_other_domains_continue(self):
        for status, reason in ((429, 'rate_limited'), (403, 'denied'), (400, 'missing_environment'),
                               (404, 'missing_environment'), (503, 'unavailable')):
            with self.subTest(status=status):
                self.client.failures[('GET', '/api/v2/folders')] = lambda q, b: s.VaultStatus(status) if q['projectId'] == self.project else None
                result = self.call('tree')
                self.assertFalse(result['complete']); self.assertIn(reason, {p['reason'] for p in result['partial']})
                self.assertTrue(result['domains'][1]['environments'][0]['complete'])
        self.client.failures.clear()
        for listing in ({'hasMore': True}, {'pagination': {'totalCount': 3}}, {'totalPages': 2}):
            self.client.listings['secrets'] = listing
            self.assertIn('paginated', {p['reason'] for p in self.call('tree')['partial']})
        self.client.listings.clear()
        folder = ''
        for i in range(api.MAX_DEPTH):
            folder += '/level' + str(i)
            self.client.dirs.setdefault((self.project, 'dev'), {})[folder] = 'id' + str(i)
        self.assertIn('depth_limit', {p['reason'] for p in self.call('tree')['partial']})
        self.c.pop('domain_access')
        result = self.call('tree')
        self.assertIn('environments_unrecorded', {p['reason'] for p in result['partial']})
        self.assertEqual(result['domains'][1]['environments'], [])

    def test_write_create_set_delete_and_exact_call_allowlist(self):
        before = copy.deepcopy(self.c)
        result = self.call('create', target=MAIN_DOMAIN + ':dev:/fixtures/nested/FIXTURE',
                           value_b64=api.to_b64(VALUE), create_folders=True, expected_version=0)
        self.assertEqual(result['version_after'], 1)
        target = MAIN_DOMAIN + ':dev:/fixtures/nested/FIXTURE'
        self.call('set', target=target, value_b64=api.to_b64(OTHER), expected_version=1)
        self.call('delete', target=target, expected_version=2)
        self.assertEqual(self.c, before)
        self.assertEqual({(m, p) for m, p, _, _ in self.client.calls}, {
            ('POST', '/api/v1/auth/universal-auth/login'), ('GET', '/api/v2/folders'),
            ('POST', '/api/v2/folders'), ('GET', '/api/v4/secrets/FIXTURE'),
            ('POST', '/api/v4/secrets/FIXTURE'), ('PATCH', '/api/v4/secrets/FIXTURE'),
            ('DELETE', '/api/v4/secrets/FIXTURE'), ('GET', '/api/v4/secrets')})
        for method, path, query, body in self.client.calls:
            if path.startswith('/api/v4/secrets'):
                self.assertEqual((body or query)['type'], 'shared')
                if method == 'GET':
                    self.assertEqual(query['expandSecretReferences'], 'false')
                    self.assertEqual(query['includeImports'], 'false')
                    if path == '/api/v4/secrets':
                        self.assertEqual(query['viewSecretValue'], 'false')
                if method == 'PATCH':
                    self.assertEqual(set(body), {'projectId', 'environment', 'secretPath', 'secretValue', 'type'})

    def test_exists_absent_conflict_folder_and_value_limits(self):
        self.client.put(self.project)
        self.error('exists', 'create', target=TARGET, value_b64=api.to_b64(OTHER))
        self.error('conflict', 'create', target=TARGET, value_b64=api.to_b64(OTHER), expected_version=1)
        self.error('conflict', 'set', target=TARGET, value_b64=api.to_b64(OTHER), expected_version=0)
        self.error('folder_missing', 'create', target=MAIN_DOMAIN + ':dev:/missing/FIXTURE', value_b64=api.to_b64(OTHER))
        self.client.db.clear()
        self.error('absent', 'set', target=TARGET, value_b64=api.to_b64(OTHER))
        self.error('absent', 'delete', target=TARGET)
        self.factory.reset_mock()
        self.error('too_large', 'create', target=TARGET, value_b64=api.to_b64('x' * (api.MAX_VALUE + 1)))
        self.factory.assert_not_called(); self.assertEqual(self.client.write_count, 0)

    def test_roundtrip_through_trimming_expanding_vault_and_legacy_fetch(self):
        for value in (' P@ss-1\n', 'synthetic-${LITERAL}', 'om-enc:literal', 'synthetic-plain', 'synthetic-ñ\n'):
            self.client.db.clear()
            self.call('create', target=TARGET, value_b64=api.to_b64(value))
            stored = self.client.db[(self.project, 'dev', '/', 'FIXTURE')]['secretValue']
            self.assertEqual(pm.decode(stored), value)
            client = s.Client(self.c['endpoint']); client.token = 'synthetic'
            row = self.client.db[(self.project, 'dev', '/', 'FIXTURE')]
            with patch.object(client, 'request', return_value={'secret': row}):
                self.assertEqual(client.fetch(self.c['aliases']['fixture']['secrets']['FIXTURE']), value)
        self.assertNotIn(VALUE, json.dumps(self.journal()))

    def test_malformed_stored_form_refused_before_replacing(self):
        self.client.put(self.project, stored='om-enc:broken')
        self.error('malformed', 'set', target=TARGET, value_b64=api.to_b64(OTHER))
        self.assertEqual(self.client.write_count, 0)
        client = s.Client(self.c['endpoint']); client.token = 'synthetic'
        with patch.object(client, 'request', return_value={'secret': self.client.db[(self.project, 'dev', '/', 'FIXTURE')]}):
            with self.assertRaises(s.Coded) as caught:
                client.fetch(self.c['aliases']['fixture']['secrets']['FIXTURE'])
            self.assertEqual(caught.exception.code, 'malformed')

    def test_recovery_is_durable_before_write_and_no_value_in_answers_or_journal(self):
        self.client.put(self.project)
        def before():
            items = v.Recovery().items
            self.assertEqual(items[0]['stored'], VALUE)
            self.assertEqual(self.journal()[-1]['status'], 'pending')
            self.assertEqual(os.stat(self.state / v.RECOVERY).st_mode & 0o777, 0o600)
        self.client.before_write = before
        result = self.set_value()
        self.assertTrue(result['metadata_preserved'])
        answers = [result, self.call('recovery'), self.call('tree')]
        for value in (VALUE, OTHER, META):
            self.assertNotIn(value, json.dumps(answers)); self.assertNotIn(value, json.dumps(self.journal()))
        self.assertEqual(v.Recovery().items[0]['outcome'], 'applied')

    def test_unknown_blocks_then_explicit_acknowledgement_and_create_retry(self):
        for op, method in (('set', 'PATCH'), ('create', 'POST'), ('delete', 'DELETE')):
            with self.subTest(op=op):
                for file in self.state.iterdir():
                    file.unlink()
                self.client.db.clear(); self.client.failures.clear()
                if op != 'create':
                    self.client.put(self.project)
                fields = {'target': TARGET, **({'value_b64': api.to_b64(OTHER)} if op != 'delete' else {})}
                self.client.failures[(method, '/api/v4/secrets/FIXTURE')] = s.VaultLost()
                self.error('unknown_outcome', op, **fields)
                self.assertEqual(self.journal()[-1]['status'], 'unknown')
                self.assertEqual(len(v.Recovery().items), 0 if op == 'create' else 1)
                self.error('unresolved_unknown', op, **fields)
                planned = self.call('plan', op=op, target=TARGET)
                self.assertEqual(planned['code'], 'unresolved_unknown'); self.assertEqual(len(planned['blocking']), 1)
                self.client.failures.clear()
                self.call(op, **fields, acknowledge_unknown=True)
                self.assertTrue(self.journal()[0]['acknowledged'])
                self.assertEqual(self.journal()[-1]['status'], 'applied')

    def test_definite_failures_drop_recovery_unknown_5xx_keeps_it(self):
        for status, code in ((400, 'refused'), (403, 'refused'), (404, 'absent'), (409, 'conflict'),
                             (429, 'rate_limited'), (503, 'unknown_outcome')):
            with self.subTest(status=status):
                for file in self.state.iterdir():
                    file.unlink()
                self.client.put(self.project)
                self.client.failures[('PATCH', '/api/v4/secrets/FIXTURE')] = s.VaultStatus(status)
                self.error(code, 'set', target=TARGET, value_b64=api.to_b64(OTHER))
                self.assertEqual(len(v.Recovery().items), 1 if status == 503 else 0)
                self.assertEqual(self.journal()[-1]['status'], 'unknown' if status == 503 else 'failed')

    def test_readback_mismatch_version_jump_and_metadata_equality(self):
        self.client.put(self.project)
        self.client.jump = True
        result = self.set_value()
        self.assertTrue(result['concurrent_change']); self.assertTrue(result['metadata_preserved'])
        self.client.jump = False; self.client.metadata_change = True
        self.error('readback_mismatch', 'set', target=TARGET, value_b64=api.to_b64(OTHER))
        self.assertEqual(self.journal()[-1]['status'], 'unknown')
        self.client.metadata_change = False; self.client.mismatch = True
        self.error('readback_mismatch', 'set', target=TARGET, value_b64=api.to_b64(VALUE), acknowledge_unknown=True)
        self.client.mismatch = False; self.client.delete_stays = True
        self.error('readback_mismatch', 'delete', target=TARGET, acknowledge_unknown=True)

    def test_version_recheck_before_write_keeps_concurrent_value(self):
        self.client.put(self.project)
        reads = 0
        def change():
            nonlocal reads
            reads += 1
            if reads == 2:
                self.client.db[(self.project, 'dev', '/', 'FIXTURE')]['version'] += 1
        self.client.read_hook = change
        self.error('conflict', 'set', target=TARGET, value_b64=api.to_b64(OTHER))
        self.assertEqual(self.client.write_count, 0); self.assertEqual(v.Recovery().items, [])

    def test_restore_exact_deleted_stored_form_and_metadata_and_restore_overwrite(self):
        stored = pm.encode(' P@ss-1\n${LITERAL}')
        self.client.put(self.project, stored=stored)
        deleted = self.call('delete', target=TARGET)
        item = deleted['recovery_item']
        planned = self.call('plan', op='restore', item=item)
        self.assertEqual(planned['item'], item); self.assertIsNone(planned['code'])
        restored = self.call('restore', item=item, expected_version=0)
        self.assertEqual(restored['op'], 'restore')
        row = self.client.db[(self.project, 'dev', '/', 'FIXTURE')]
        self.assertEqual(row['secretValue'], stored); self.assertEqual(row['secretComment'], META)
        self.client.db[(self.project, 'dev', '/', 'FIXTURE')]['secretValue'] = OTHER
        self.call('restore', item=item, expected_version=1)
        self.assertEqual(self.client.db[(self.project, 'dev', '/', 'FIXTURE')]['secretValue'], stored)
        self.assertTrue(v.Recovery().get(item)['restored'])
        self.assertEqual(len(v.Recovery().items), 2)

    def test_recovery_window_injected_clock_full_and_owner_purge_all_or_nothing(self):
        with patch.object(v, 'clock', return_value=1800000000):
            self.client.put(self.project)
            first = self.set_value()['recovery_item']
            with patch.object(api, 'MAX_RECOVERY_ITEMS', 1):
                self.error('recovery_full', 'delete', target=TARGET)
                self.assertFalse(self.call('plan', op='delete', target=TARGET)['recovery_room'])
            self.error('not_found', 'purge', items=[first, 'v0000000000000000'])
            self.assertEqual(len(v.Recovery().items), 1)
            self.context['principal'] = principal.ADMIN_AGENT
            self.error('refused', 'purge', items=[first])
            self.context['principal'] = principal.OWNER
            self.assertEqual(self.call('purge', items=[first]), {'purged': [first]})
            second = self.set_value()['recovery_item']
        with patch.object(v, 'clock', return_value=1800000000 + 30 * 86400 - 1):
            self.assertEqual(self.call('recovery')['items'][0]['id'], second)
        with patch.object(v, 'clock', return_value=1800000000 + 30 * 86400 + 1):
            self.set_value()
            self.assertEqual(len(v.Recovery().items), 1)
            self.assertNotEqual(v.Recovery().items[0]['id'], second)

    def test_corrupt_state_fails_closed_and_open_journal_entries_are_kept(self):
        (self.state / v.JOURNAL).write_text('{"schema_version":1,"entries":[{"status":"unknown"}]}')
        (self.state / v.JOURNAL).chmod(0o600)
        self.error('unavailable', 'create', target=TARGET, value_b64=api.to_b64(OTHER))
        (self.state / v.JOURNAL).unlink()
        journal = v.Journal()
        with patch.object(api, 'MAX_JOURNAL_SETTLED', 2):
            for i in range(5):
                entry = journal.start(self.context, 'set', TARGET, 1, {})
                if i != 0:
                    journal.update(entry, status='applied')
        self.assertEqual(len(v.Journal().entries), 3)
        self.assertEqual(v.Journal().entries[0]['status'], 'pending')

    def test_broker_every_operation_by_every_principal_before_catalog(self):
        contexts = [(principal.MODE_LOGIN, '0::/user.slice/user-1000.slice/session-1.scope', principal.OWNER),
            (principal.MODE_ADMIN_AGENT, '0::/om.slice/om-workloads.slice/om-admin-0123456789ab.service', principal.ADMIN_AGENT),
            (principal.MODE_ORCA, '0::/om.slice/om-workloads.slice/orca-serve.service', principal.ORCA_AGENT),
            (principal.MODE_CODING, '0::/om.slice/om-workloads.slice/om-agent-0123456789ab.service', principal.CODING_WORKER),
            (principal.MODE_ROOT_STEP, '0::/om.slice/om-gov.slice/om-govr-0123456789ab-1.service', principal.HERMES),
            (principal.MODE_CONTROLLER, '0::/om.slice/om-browser.slice/om-browser-controller.service', principal.CONTROLLER),
            (principal.MODE_RELAY, '0::/system.slice/om-telegram-relay.service', principal.RELAY),
            ('OM Hermes SERVICE', '0::/system.slice/om-hermes.service', None),
            ('CE BROWSER', '0::/om.slice/om-browser.slice/om-browser.service', None),
            ('UNCLASSIFIED SESSION', '0::/unknown', None)]
        for operation, (required, _, allowed) in api.OPERATIONS.items():
            for mode, group, who in contexts:
                for kind in (broker.BROKER, broker.RELAY):
                    peer = Mock(initial={'mode': mode, 'cgroup': group}, kind=kind)
                    request = {'operation': operation, **{k: 'synthetic' for k in required}}
                    with self.subTest(op=operation, who=who, kind=kind), patch.object(s, 'protected_json', return_value=self.c) as read, patch.object(v, 'serve', return_value={}) as serve:
                        if who in allowed and kind == broker.BROKER:
                            self.assertEqual(broker.handle(request, peer), {'ok': True, 'result': {}})
                            self.assertEqual(serve.call_args.args[2]['principal'], who)
                        else:
                            with self.assertRaises(s.Coded):
                                broker.handle(request, peer)
                            read.assert_not_called(); serve.assert_not_called()
            peer = Mock(initial={'mode': principal.MODE_LOGIN, 'cgroup': contexts[0][1]}, kind=broker.BROKER)
            with patch.object(s, 'protected_json') as read, self.assertRaises(s.Coded):
                broker.handle({'operation': operation, **{k: 'synthetic' for k in required}, 'project_id': self.project}, peer)
            read.assert_not_called()

    def test_interruption_keeps_pending_journal_and_recovery_and_blocks_before_auth(self):
        self.client.put(self.project)
        self.client.before_write = Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.set_value()
        self.assertEqual(self.journal()[-1]['status'], 'pending')
        self.assertEqual(v.Recovery().items[0]['stored'], VALUE)
        self.factory.reset_mock()
        self.error('unresolved_unknown', 'set', target=TARGET, value_b64=api.to_b64(OTHER))
        self.factory.assert_not_called()
        self.assertEqual(self.call('tree')['unresolved'][0]['target'], TARGET)

    def test_recovery_byte_bound_no_write_and_no_purge_before_window(self):
        with patch.object(v, 'clock', return_value=1800000000):
            self.client.put(self.project)
            item = self.set_value()['recovery_item']
            size = (self.state / v.RECOVERY).stat().st_size
            calls = self.client.write_count
            with patch.object(api, 'MAX_RECOVERY_BYTES', size + 30):
                self.error('recovery_full', 'delete', target=TARGET)
            self.assertEqual(self.client.write_count, calls)
        with patch.object(v, 'clock', return_value=1800000000 + api.RECOVERY_DAYS * 86400 - 1):
            self.set_value()
            self.assertIn(item, {i['id'] for i in v.Recovery().items})

    def test_unknown_reply_definite_unsent_and_readback_outage_are_recorded(self):
        self.client.put(self.project)
        original = self.client.send
        def broken(method, url, body=None):
            if method == 'PATCH':
                return {'unexpected': {}}
            return original(method, url, body)
        with patch.object(self.client, 'send', side_effect=broken):
            self.error('unknown_outcome', 'set', target=TARGET, value_b64=api.to_b64(OTHER))
        self.client.failures[('PATCH', '/api/v4/secrets/FIXTURE')] = s.Refusal('synthetic-unsent')
        self.error('refused', 'set', target=TARGET, value_b64=api.to_b64(OTHER), acknowledge_unknown=True)
        self.assertEqual(len(v.Recovery().items), 1)  # Only the earlier unknown outcome is kept.
        self.client.failures.clear()
        reads = 0
        def read_failure():
            nonlocal reads
            reads += 1
            if reads == 3:
                raise s.VaultLost()
        self.client.read_hook = read_failure
        self.error('readback_mismatch', 'set', target=TARGET, value_b64=api.to_b64(OTHER), acknowledge_unknown=True)
        self.assertEqual(self.journal()[-1]['status'], 'unknown')
        for value in (VALUE, OTHER, META):
            self.assertNotIn(value, json.dumps(self.journal()))

    def test_service_matrix_excluded_principals_and_restore_plan_authority(self):
        for who in (principal.OWNER_UI, principal.CONTROLLER, principal.RELAY, None):
            self.context['principal'] = who
            for operation, (required, _, _) in api.OPERATIONS.items():
                with self.subTest(who=who, op=operation):
                    self.factory.reset_mock()
                    with self.assertRaises(s.Coded):
                        v.serve({'operation': operation, **{k: 'synthetic' for k in required}},
                                self.c, self.context, self.check, self.factory)
                    self.factory.assert_not_called()
        self.context['principal'] = principal.OWNER
        self.client.put(self.project)
        item = self.set_value()['recovery_item']
        for who in (principal.ORCA_AGENT, principal.CODING_WORKER):
            self.context['principal'] = who
            self.factory.reset_mock()
            result = self.call('plan', op='restore', item=item)
            self.assertIsNone(result['code']); self.assertTrue(result['allowed'])
            self.assertEqual(self.call('restore', item=item)['op'], 'restore')
            self.assertEqual(len(self.call('recovery')['items']), 2 if who == principal.ORCA_AGENT else 3)

    def test_tree_unavailable_and_unaddressable_keys_are_honest(self):
        self.client.put(self.project, key='bad key')
        self.client.put(self.project, key='PERSONAL')
        self.client.db[(self.project, 'dev', '/', 'PERSONAL')]['type'] = 'personal'
        result = self.call('tree', domain=MAIN_DOMAIN, environment='dev')
        rows = result['domains'][0]['environments'][0]['keys']
        self.assertEqual(len(rows), 1); self.assertFalse(rows[0]['addressable'])
        self.assertIsNone(rows[0]['target_ref']); self.assertEqual(rows[0]['ops'], [])
        self.client.failures[('GET', '/api/v2/folders')] = s.VaultLost()
        result = self.call('tree')
        self.assertEqual((result['partial'][0]['reason'], 'sign_in' in result), ('unavailable', False))
        with patch.object(self.client, 'authenticate', side_effect=s.SignInFailed(403)):
            result = self.call('tree')
        self.assertEqual((result['sign_in'], {p['reason'] for p in result['partial']}), ('failed (403)', {'unavailable'}))
        self.factory.reset_mock()
        self.error('excluded', 'tree', domain='owner-recovery')
        self.error('unknown_target', 'tree', domain=MAIN_DOMAIN, environment='missing')
        self.factory.assert_not_called()

    def test_journal_full_and_unsafe_recovery_target_fail_before_write(self):
        self.client.put(self.project)
        with patch.object(v, 'JOURNAL_LIMIT', 1):
            self.error('too_large', 'set', target=TARGET, value_b64=api.to_b64(OTHER))
        self.assertEqual(self.client.write_count, 0)
        recovery = v.Recovery()
        recovery.items[0]['target'] = MAIN_DOMAIN + ':dev:/VAULT_FIXTURE'
        recovery.save()
        self.factory.reset_mock()
        self.error('unavailable', 'restore', item=recovery.items[0]['id'])
        self.factory.assert_not_called()

    def test_request_answer_bounds_codes_and_client_response_limit(self):
        for op in api.OPERATIONS:
            self.assertEqual(broker.request_limit(op), api.MAX_REQUEST_BY_OP.get(op, api.MAX_REQUEST))
            request = {'operation': op}
            self.assertEqual(s.response_limit(json.dumps(request).encode()), api.MAX_RESPONSE)
            self.assertEqual(json.loads(broker.failure(request, s.Coded('not_granted'))), {'ok': False, 'code': 'not_granted'})
            self.assertEqual(json.loads(broker.failure(request, OSError(VALUE))), {'ok': False, 'code': 'unavailable'})
        with patch.object(broker, 'MAX_VAULT_RESPONSE', 10), self.assertRaises(s.Coded):
            broker.answer({'operation': 'vault.tree'}, {'ok': True, 'result': {'large': 'fixture' * 20}})
        self.assertTrue(api.CODES <= s.CODES)


class DispatchTests(unittest.TestCase):
    def request(self, op):
        return {'operation': 'vault.' + op, **({'item': 'v0123456789abcdef'} if op == 'restore' else {'target': TARGET}),
                **({'value_b64': api.to_b64(VALUE)} if op in ('create', 'set') else {})}

    def test_real_exchange_boundary_connect_peer_check_send_and_receive(self):
        for op in ('create', 'set', 'delete', 'restore'):
            for stage, error, expected in (('connect', ConnectionRefusedError(), 'unavailable'),
                    ('connect', TimeoutError(), 'unavailable'), ('getsockopt', PermissionError(), 'unavailable'),
                    ('sendall', PermissionError(), 'unknown_outcome'),
                    ('sendall', ConnectionResetError(), 'unknown_outcome'),
                    ('recv', TimeoutError(), 'unknown_outcome'), ('recv', OSError(), 'unknown_outcome')):
                conn = Mock()
                conn.__enter__ = Mock(return_value=conn); conn.__exit__ = Mock(return_value=False)
                conn.getsockopt.return_value = struct.pack('3i', 1, 0, 0)
                getattr(conn, stage).side_effect = error
                with self.subTest(op=op, stage=stage, error=type(error).__name__), \
                        patch.object(s.socket, 'socket', return_value=conn), self.assertRaises(s.Coded) as caught:
                    api.call(self.request(op))
                self.assertEqual(caught.exception.code, expected)
                self.assertIsNone(caught.exception.__context__)
                if expected == 'unavailable':
                    conn.sendall.assert_not_called()

    def transport(self, answer=None, error=None):
        def exchange(payload, *, on_dispatch=None):
            if on_dispatch:
                on_dispatch()
            if error:
                raise error
            return answer
        return exchange

    def test_cli_and_hermes_share_unknown_answers_for_all_four_writes(self):
        faults = [b'', b'{', b'[]', b'{"ok":true}', b'{"ok":false}',
                  b'{"ok":false,"code":"unrecognized"}', b'{"ok":true,"result":null}', b'{"ok":true,"result":{}}']
        for op in ('create', 'set', 'delete', 'restore'):
            argv = (['recover', 'v0123456789abcdef', 'apply'] if op == 'restore' else
                    [op, TARGET, *(['--stdin'] if op in ('create', 'set') else []), 'apply'])
            for fault in [*faults, ConnectionResetError(), TimeoutError(), OSError()]:
                transport = self.transport(error=fault) if isinstance(fault, Exception) else self.transport(answer=fault)
                out, err = io.StringIO(), io.StringIO()
                with self.subTest(op=op, fault=type(fault).__name__), patch.object(s, 'exchange', side_effect=transport), \
                        patch.object(s, 'require_host'), patch.object(vault_cli, 'input_value', return_value=api.to_b64(VALUE)), \
                        patch('sys.stdout', out), patch('sys.stderr', err):
                    self.assertEqual(s.main(argv), 4)
                    self.assertEqual(err.getvalue().strip(), api.MESSAGES['unknown_outcome'])
                    with self.assertRaises(StepError) as caught:
                        fam._vault({'op': 'op-fixture'}, 'vault.' + op, write=True,
                                   **{k: val for k, val in self.request(op).items() if k != 'operation'})
                self.assertFalse(caught.exception.definite)
                for private in (VALUE, api.to_b64(VALUE), META):
                    self.assertFalse(private in out.getvalue() + err.getvalue() + str(caught.exception))

    def test_success_requires_a_complete_write_receipt(self):
        for op in ('create', 'set', 'delete', 'restore'):
            receipt = {'target': TARGET, 'op': op, 'version_before': 0 if op == 'create' else 1,
                       'version_after': None if op == 'delete' else 2, 'concurrent_change': False,
                       'journal_id': 'fixture-journal'}
            transport = self.transport(answer=json.dumps({'ok': True, 'result': receipt}).encode())
            self.assertEqual(api.call(self.request(op), exchange=transport), receipt)
            for key in receipt:
                incomplete = {k: val for k, val in receipt.items() if k != key}
                transport = self.transport(answer=json.dumps({'ok': True, 'result': incomplete}).encode())
                with self.subTest(op=op, missing=key), self.assertRaises(s.Coded) as caught:
                    api.call(self.request(op), exchange=transport)
                self.assertEqual(caught.exception.code, 'unknown_outcome')

    def test_valid_definite_answers_and_pre_dispatch_errors_stay_definite(self):
        for op in ('create', 'set', 'delete', 'restore'):
            for code in ('refused', 'rate_limited', 'conflict', 'absent', 'exists', 'unavailable'):
                transport = self.transport(answer=json.dumps({'ok': False, 'code': code}).encode())
                with patch.object(s, 'exchange', side_effect=transport), self.assertRaises(s.Coded) as caught:
                    api.call(self.request(op))
                self.assertEqual(caught.exception.code, code)
                with patch.object(s, 'exchange', side_effect=transport), self.assertRaises(StepError) as caught:
                    fam._vault({'op': 'op-fixture'}, 'vault.' + op, write=True)
                self.assertTrue(caught.exception.definite)
        for operation in ('vault.plan', 'vault.tree', 'vault.recovery'):
            with patch.object(s, 'exchange', side_effect=self.transport(answer=b'')), self.assertRaises(s.Coded) as caught:
                api.call({'operation': operation})
            self.assertEqual(caught.exception.code, 'unavailable')



class LateWriteTests(VaultCase):
    """Reuse the in-memory vault and private temporary-state harness."""
    def prepare(self, op, existing_restore=False):
        self.client.put(self.project)
        if op == 'create':
            self.client.db.clear()
        if op == 'restore':
            result = self.set_value() if existing_restore else self.call('delete', target=TARGET)
            return {'item': result['recovery_item']}
        return {'target': TARGET, **({'value_b64': api.to_b64(OTHER)} if op in ('create', 'set') else {})}

    def assert_blocked(self, op, fields):
        self.assertIn(self.journal()[-1]['status'], api.OPEN)
        self.factory.reset_mock()
        self.error('unresolved_unknown', op, **fields)
        self.factory.assert_not_called()
        for private in (VALUE, OTHER, META, api.to_b64(VALUE), api.to_b64(OTHER)):
            self.assertFalse(private in json.dumps(self.journal()))

    def reset_state(self):
        for file in self.state.iterdir():
            file.unlink()
        self.client.db.clear(); self.client.failures.clear()

    def test_late_journal_and_recovery_failure_keep_blocking_intent_and_original_copy(self):
        for scenario in ('create', 'set', 'delete', 'restore', 'restore-existing'):
            op = 'restore' if scenario == 'restore-existing' else scenario
            for failed in ('applied', 'recovery', 'all-updates'):
                self.reset_state()
                fields = self.prepare(op, existing_restore=scenario == 'restore-existing')
                before = self.client.write_count
                original_update, original_save = v.Journal.update, v.Recovery.save
                def update(journal, entry, **facts):
                    if failed == 'all-updates' or (failed == 'applied' and facts.get('status') == 'applied'):
                        raise OSError('synthetic bookkeeping fault')
                    return original_update(journal, entry, **facts)
                def save(recovery):
                    if failed == 'recovery' and self.client.write_count > before:
                        raise OSError('synthetic recovery fault')
                    return original_save(recovery)
                if op == 'create' and failed == 'recovery':
                    continue  # A create has no recovery bookkeeping.
                with self.subTest(op=op, failed=failed), patch.object(v.Journal, 'update', update), \
                        patch.object(v.Recovery, 'save', save):
                    error = self.error('unknown_outcome', op, **fields)
                self.assertIsNone(error.__context__)
                self.assertEqual(self.client.write_count, before + 1)
                self.assert_blocked(op, fields)
                if op != 'create':
                    self.assertTrue(any(item['stored'] == VALUE for item in v.Recovery().items))
                if op == 'restore':
                    self.assertFalse(v.Recovery().get(fields['item'])['restored'])

    def test_both_recovery_and_unknown_persistence_fail_leave_durable_pending(self):
        for scenario in ('set', 'delete', 'restore', 'restore-existing'):
            self.reset_state()
            op = 'restore' if scenario == 'restore-existing' else scenario
            fields = self.prepare(op, existing_restore=scenario == 'restore-existing')
            before = self.client.write_count
            original = pm.write_private
            def failed_save(*args):
                if self.client.write_count > before:
                    raise OSError('synthetic post-effect storage outage')
                return original(*args)
            with self.subTest(scenario=scenario), patch.object(pm, 'write_private', side_effect=failed_save):
                error = self.error('unknown_outcome', op, **fields)
            self.assertIsNone(error.__context__)
            self.assertEqual(self.journal()[-1]['status'], 'pending')
            self.assertTrue(any(item['stored'] == VALUE for item in v.Recovery().items))
            self.assert_blocked(op, fields)
            if op == 'restore':
                self.assertFalse(v.Recovery().get(fields['item'])['restored'])

    def test_unexpected_post_effect_exception_unknown_for_create_set_delete_and_restore(self):
        for op, method in (('create', 'POST'), ('set', 'PATCH'), ('delete', 'DELETE'), ('restore', 'POST')):
            self.reset_state()
            fields = self.prepare(op)
            original = self.client.send
            def send(verb, url, body=None):
                result = original(verb, url, body)
                if verb == method and url.startswith('/api/v4/secrets/'):
                    raise RuntimeError('synthetic post-effect fault')
                return result
            with self.subTest(op=op), patch.object(self.client, 'send', side_effect=send):
                self.error('unknown_outcome', op, **fields)
            self.assert_blocked(op, fields)

    def test_folder_success_then_later_failure_is_unknown_but_first_refusal_is_definite(self):
        target = MAIN_DOMAIN + ':dev:/one/two/FIXTURE'
        fields = {'target': target, 'create_folders': True, 'value_b64': api.to_b64(OTHER)}
        for fault in (s.VaultStatus(429), OSError(), RuntimeError()):
            self.reset_state(); self.client.dirs.clear()
            def folders(query, body):
                return fault if body['path'] == '/one' else None
            self.client.failures[('POST', '/api/v2/folders')] = folders
            self.error('unknown_outcome', 'create', **fields)
            self.assertIn('/one', self.client.dirs[(self.project, 'dev')])
            self.assert_blocked('create', fields)
        self.reset_state(); self.client.dirs.clear()
        self.client.failures[('POST', '/api/v2/folders')] = s.VaultStatus(429)
        self.error('rate_limited', 'create', **fields)
        self.assertEqual(self.journal()[-1]['status'], 'failed')

    def test_broker_peer_recheck_after_commit_records_unknown_for_every_write(self):
        for op in ('create', 'set', 'delete', 'restore'):
            self.reset_state()
            fields = self.prepare(op)
            peer = Mock(initial=self.context, kind=broker.BROKER)
            peer.initial = {'mode': self.context['mode'], 'cgroup': '0::/user.slice/user-1000.slice/session-1.scope'}
            def check():
                if ((self.state / v.JOURNAL).exists() and len(self.journal()) > baseline
                        and self.journal()[-1]['status'] == 'applied'):
                    raise s.Refusal('synthetic peer change')
            baseline = len(self.journal()) if (self.state / v.JOURNAL).exists() else 0
            peer.check.side_effect = check
            with self.subTest(op=op), patch.object(s, 'protected_json', return_value=self.c), \
                    patch.object(s, 'Client', return_value=self.client), self.assertRaises(s.Coded) as caught:
                broker.handle_vault({'operation': 'vault.' + op, **fields}, peer)
            self.assertEqual(caught.exception.code, 'unknown_outcome')
            self.assert_blocked(op, fields)

    def test_broker_answer_encoding_peer_check_and_send_failure_preserve_unknown(self):
        for op in ('create', 'set', 'delete', 'restore'):
            for stage in ('answer', 'peer', 'send'):
                self.reset_state()
                fields = self.prepare(op)
                result = self.call(op, **fields)
                conn, peer = Mock(), Mock()
                if stage == 'peer':
                    peer.check.side_effect = s.Refusal('synthetic peer change')
                if stage == 'send':
                    conn.sendall.side_effect = [OSError('synthetic send fault'), None]
                process_os = Mock(wraps=broker.os)
                process_os.geteuid.return_value = 0; process_os.dup.return_value = 99
                with self.subTest(op=op, stage=stage), patch.object(broker, 'os', process_os), \
                        patch.object(broker.resource, 'setrlimit'), patch.object(broker.socket, 'socket', return_value=conn), \
                        patch.object(broker, 'Peer', return_value=peer), \
                        patch.object(broker, 'receive', return_value={'operation': 'vault.' + op, **fields}), \
                        patch.object(broker, 'handle', return_value={'ok': True, 'result': result}), \
                        patch.object(broker, 'answer', side_effect=OSError() if stage == 'answer' else None,
                                     return_value=b'{}'):
                    self.assertEqual(broker.serve(), 0)
                self.assertEqual(json.loads(conn.sendall.call_args.args[0]), {'ok': False, 'code': 'unknown_outcome'})
                self.assert_blocked(op, fields)

    def test_recheck_outage_and_malformed_restore_metadata_before_send_stay_definite(self):
        fields = self.prepare('set')
        reads = 0
        def outage():
            nonlocal reads
            reads += 1
            if reads == 2:
                raise OSError('synthetic pre-send read fault')
        self.client.read_hook = outage
        self.error('unavailable', 'set', **fields)
        self.assertEqual(self.client.write_count, 0)
        self.assertEqual(v.Recovery().items, [])
        self.client.read_hook = lambda: None
        fields = self.prepare('restore')
        recovery = v.Recovery()
        recovery.get(fields['item'])['metadata']['tags'] = [None]
        recovery.save()
        before = self.client.write_count
        self.error('malformed', 'restore', **fields)
        self.assertEqual(self.client.write_count, before)
        self.assertEqual(self.journal()[-1]['status'], 'failed')


class PublicVaultPlannerTests(unittest.TestCase):
    def invoke(self, args):
        with patch.object(public_cli, 'detect_role', return_value=registry.DEV), \
                patch.object(s, 'require_host'), \
                patch('sys.stdout', new_callable=io.StringIO) as out, \
                patch('sys.stderr', new_callable=io.StringIO) as err:
            code = public_cli.run(['secrets', *args])
        return code, out.getvalue(), err.getvalue()

    def test_public_write_plans_reach_broker_without_input_or_write(self):
        for verb in ('create', 'set', 'delete'):
            args = [verb, PUBLIC_TARGET, '--expect-version', '0' if verb == 'create' else '2']
            if verb != 'delete':
                args += ['--stdin']
            with self.subTest(verb=verb), \
                    patch.object(vault_cli, 'input_value', side_effect=AssertionError('plan consumed a value')), \
                    patch.object(api, 'call', return_value={'op': verb, 'target': PUBLIC_TARGET, 'code': None}) as call:
                code, out, err = self.invoke(args)
                self.assertEqual(code, 0, err)
                self.assertEqual(call.call_args.args[0], {'operation': 'vault.plan', 'op': verb,
                    'target': PUBLIC_TARGET, 'expected_version': 0 if verb == 'create' else 2})
                self.assertIn(PUBLIC_TARGET, out)

    def test_public_plan_propagates_refusal_instead_of_success_banner(self):
        for verb in ('create', 'delete'):
            with self.subTest(verb=verb), patch.object(api, 'call', side_effect=s.Coded('excluded')) as call:
                code, _, err = self.invoke([verb, 'owner-recovery:dev:/FIXTURE'])
                self.assertEqual(code, 3)
                call.assert_called_once()
                self.assertIn(api.MESSAGES['excluded'], err)

    def test_recovery_listing_is_json_and_never_restores_or_purges(self):
        for args, fields in [(['recover', '--json'], {}),
                             (['recover', 'example', '--json'], {'domain': 'example'}),
                             (['recover', '--label', 'purge', '--json', 'example'],
                              {'domain': 'example', 'label': 'purge'})]:
            result = {'items': [{'id': ITEM, 'target': PUBLIC_TARGET}]}
            with self.subTest(args=args), patch.object(api, 'call', return_value=result) as call:
                code, out, err = self.invoke(args)
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out), result)
                call.assert_called_once_with({'operation': 'vault.recovery', **fields})

    def test_recovery_restore_and_purge_plans_do_not_apply(self):
        with patch.object(api, 'call', return_value={'op': 'restore', 'code': None}) as call:
            code, _, err = self.invoke(['recover', ITEM, '--json'])
            self.assertEqual(code, 0, err)
            call.assert_called_once_with({'operation': 'vault.plan', 'op': 'restore', 'item': ITEM})
        with patch.object(api, 'call', return_value={'items': [{'id': ITEM}]}) as call:
            code, out, err = self.invoke(['recover', 'purge', ITEM, '--json'])
            self.assertEqual(code, 0, err)
            call.assert_called_once_with({'operation': 'vault.recovery'})
            self.assertIn('"mode": "plan"', out)

    def test_advertised_set_json_is_one_object_for_plan_and_apply(self):
        for apply in (False, True):
            response = {'target': PUBLIC_TARGET, 'version_after': 2} if apply else {'op': 'set', 'code': None}
            args = ['set', PUBLIC_TARGET, '--stdin', '--json'] + (['apply'] if apply else [])
            with self.subTest(apply=apply), patch.object(vault_cli, 'input_value',
                    return_value=api.to_b64('synthetic')) as read, \
                    patch.object(api, 'call', return_value=response) as call:
                code, out, err = self.invoke(args)
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out), response)
                self.assertEqual(call.call_args.args[0]['operation'], 'vault.set' if apply else 'vault.plan')
                self.assertEqual(read.call_count, int(apply))

    def test_recovery_json_is_one_object_for_plans_and_effects(self):
        for action in ('restore', 'purge'):
            for apply in (False, True):
                args = ['recover', *(['purge'] if action == 'purge' else []), ITEM, '--json']
                if apply:
                    args.append('apply')
                response = {'items': [{'id': ITEM}]} if action == 'purge' and not apply else {'op': action}
                with self.subTest(action=action, apply=apply), \
                        patch.object(api, 'call', return_value=response) as call:
                    code, out, err = self.invoke(args)
                    self.assertEqual(code, 0, err)
                    parsed = json.loads(out)
                    self.assertEqual(parsed['op'], action)
                    if not apply:
                        self.assertNotIn(call.call_args.args[0]['operation'], ('vault.restore', 'vault.purge'))

    def test_domain_plan_reaches_configure_transaction_without_apply(self):
        current = catalog()
        auth = {'clientId': 'synthetic', 'clientSecret': 'synthetic'}
        with patch.object(setup, 'require_host'), \
                patch.object(setup.os, 'getuid', return_value=0), \
                patch.object(setup.os, 'geteuid', return_value=0), \
                patch.object(s, 'protected_json', side_effect=[current, auth]), \
                patch.object(setup, 'transact', return_value={'catalog_changes': True}) as transact:
            code, out, err = self.invoke(['domain', MAIN_DOMAIN, '--environments', 'dev,staging,prod',
                                         '--writable', 'yes', '--reference', 'owner readback'])
            self.assertEqual(code, 0, err)
            data, apply = transact.call_args.args
            self.assertFalse(apply)
            self.assertEqual(data['bootstrap'], auth)
            self.assertEqual(data['catalog']['domain_access'][MAIN_DOMAIN],
                {'environments': ['dev', 'staging', 'prod'], 'writable': True, 'reference': 'owner readback'})
            self.assertIn('"mode": "plan"', out)
            self.assertIn('"bootstrap_changed": false', out)

    def test_explicit_apply_still_reaches_write_once(self):
        with patch.object(vault_cli, 'input_value', return_value=api.to_b64('synthetic')) as read, \
                patch.object(api, 'call', return_value={'target': PUBLIC_TARGET, 'version_after': 1}) as call:
            code, _, err = self.invoke(['create', PUBLIC_TARGET, '--stdin', 'apply'])
            self.assertEqual(code, 0, err)
            read.assert_called_once_with(True)
            call.assert_called_once_with({'operation': 'vault.create', 'target': PUBLIC_TARGET,
                                          'value_b64': api.to_b64('synthetic')})


if __name__ == '__main__':
    unittest.main()
