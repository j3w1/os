"""The Password Manager's sync engine (om_pm_sync): one account reconciled with Infisical, by outcome.

Mocked: the in-memory Infisical of test_password_manager (FakeInfisical), which trims values like the server, keeps
versions and ids, answers only the calls the Password Manager may make and fails the test on any other. The store is
the test's own account dict; persist_history appends to its history the way the store does. Every value is synthetic.
"""
import support  # noqa: F401  (first: guards pwd and the network)
import base64
import contextlib
import copy
import io
import itertools
import json
import re
import unittest
from unittest.mock import patch

import om_password_manager as pm
import om_pm_api as api
import om_pm_store as pm_store
import om_pm_sync as engine
import om_secrets as s
from test_password_manager import PROJECT, FakeClient, FakeInfisical

NOW = '2026-10-16T05:00:00Z'
ENDPOINT = 'https://vault.example.test'
ACCOUNT_ID = '11111111-1111-4111-8111-111111111111'
OTHER_ID = '22222222-2222-4222-8222-222222222222'
HERE, FOLDER = '/web/example-test/user1/', '/web/example-test/user1'
NEW, NEW_FOLDER = '/web/example-test/user1-renamed/', '/web/example-test/user1-renamed'
#: Values that may reach Infisical only as the Default, and never any output.
DEFAULT = 'P@ss-1 #+>":) default-Zq1'
SECOND = 'P@ss-2 second-Zq2'
EDITED = ' P@ss-3 edited ${HOME} Zq3 '
CONCURRENT = 'P@ss-4 concurrent-Zq4'
#: Never in Infisical, never in any output.
NOTE = 'note-sentinel-Zq5'
SEED = 'SYNTHETICSEEDAAA'
HISTORY = 'P@ss-5 history-only-Zq6'
SECRETS = (DEFAULT, SECOND, EDITED, CONCURRENT, NOTE, SEED, HISTORY)
SPECIAL = ['"P@ss-1 #+>"":)"', 'P@ss-1 #+>":)', ' leading', 'trailing ', '  both  ', '${HOME}', 'a${b}c',
           'back\\slash,comma:)', 'Ünïcödé', '😀 emoji', 'שלום עולם', 'om-enc:b64:QQ==', 'om-enc:plain',
           'line\nbreak', 'ends with newline\n', '\tTab', 'nbsp ', '﻿bom']
WRITES = ('POST', 'PATCH', 'DELETE')
#: The broker's Infisical allowlist for the Password Manager (docs/secure/SECRETS.md).
ALLOWED = {('GET', '/api/v2/folders'), ('GET', '/api/v4/secrets'), ('GET', 'secret'), ('POST', 'secret'),
           ('PATCH', 'secret'), ('DELETE', 'secret'), ('POST', '/api/v2/folders'), ('DELETE', 'folder')}


def entry(n, value, source='owner'):
    return {'id': 'e%016x' % n, 'value': value, 'added_at': NOW, 'added_by': {'source': source, 'principal': 'owner'},
            'last_login': None}


def make_account(path=HERE, values=(DEFAULT, HISTORY), default=0, marked=True, **fields):
    history = [entry(i + 1, v) for i, v in enumerate(values)]
    account = {'id': ACCOUNT_ID, 'path': path, 'label': 'Example', 'service': 'example.test', 'username': 'user1',
               'site': 'https://example.test/', 'origins': ['https://example.test'],
               'login_url': 'https://example.test/login', 'auth': 'password', 'idp_account': None,
               'totp': {'seed': SEED, 'auto': True}, 'note': '', 'history': history,
               'default': history[default]['id'] if history and default is not None else None,
               'default_confirmed': True, 'sync': {'marked': marked, 'state': 'pending', 'last': None, 'remote': None},
               'cert_exceptions': [], 'created_at': NOW, 'updated_at': NOW, 'revision': 3, 'last_use': None}
    account.update(fields)
    return account


def on(method, route, path=None):
    """A fault matcher: `method` on `route` ('folders', 'secrets', 'folder' for one folder id, or a key name), at
    the secretPath (or folder path) `path` when given."""
    def match(m, r, q, body):
        if m != method:
            return False
        if route == 'folders':
            ok = r == '/api/v2/folders'
        elif route == 'secrets':
            ok = r == '/api/v4/secrets'
        elif route == 'folder':
            ok = r.startswith('/api/v2/folders/')
        else:
            ok = r == '/api/v4/secrets/' + route
        where = (body.get('secretPath', body.get('path')) if body else q.get('secretPath', q.get('path')))
        return ok and (path is None or where == path)
    return match


class Harness(unittest.TestCase):
    def setUp(self):
        self.fresh()
        self.addCleanup(self.assert_allowlisted)

    def fresh(self, account=None):
        self.server = FakeInfisical()
        self.vault = pm.Vault(FakeClient(self.server), ENDPOINT, PROJECT, 'prod')
        self.vault.open()
        self.account = account or make_account()
        self.remote = None
        self.persisted = []              # (number of vault calls made before, values)
        self.checks = 0
        self.results = []

    def persist(self, values):
        self.persisted.append((len(self.server.calls), list(values)))
        ids = []
        for value in values:
            item = entry(100 + len(self.account['history']), value, source='infisical')
            self.account['history'].append(item)
            ids.append(item['id'])
        return ids

    def check(self):
        self.checks += 1

    def sync(self, target='present', remote='recorded', persist=None, check=None):
        result = engine.reconcile(self.vault, self.account, target=target,
                                  remote=self.remote if remote == 'recorded' else remote,
                                  persist_history=persist or self.persist, check=check or self.check)
        self.assertEqual(set(result), {'outcome', 'changed', 'versions', 'history_added', 'foreign_keys', 'remote',
                                       'wrote'})
        self.assertIn(result['outcome'], api.SYNC_OUTCOMES)
        self.assertEqual(set(result['changed']), {'password', 'fields'})
        self.assertEqual(set(result['versions']), {'before', 'after'})
        for side in result['versions'].values():
            self.assertEqual(set(side), {'PASSWORD', 'ACCOUNT'})
        self.remote = result['remote']
        self.results.append(result)
        return result

    def mark(self):
        self.calls = len(self.server.calls)
        return self.calls

    def writes(self, since=None):
        start = self.calls if since is None else since
        return [(m, r, (b or {}).get('secretPath', (b or {}).get('path'))) for m, r, q, b in self.server.calls[start:]
                if m in WRITES]

    def stored(self, key, folder=FOLDER):
        value = self.server.stored(folder, key)
        return None if value is None else pm.decode(value)

    def record(self, folder=FOLDER):
        return json.loads(self.stored('ACCOUNT', folder))

    def edit(self, key, value, folder=FOLDER, encoded=True):
        """A change made in Infisical's web UI: a new version of the same secret."""
        item = self.server.envs['prod']['secrets'][(folder, key)]
        item.update(value=pm.encode(value) if encoded else value, version=item['version'] + 1)

    def folders(self):
        return set(self.server.envs['prod']['folders'])

    def assert_allowlisted(self):
        for method, route, query, body in self.server.calls:
            kind = ('secret' if re.fullmatch(r'/api/v4/secrets/[^/]+', route)
                    else 'folder' if re.fullmatch(r'/api/v2/folders/[^/]+', route) else route)
            self.assertIn((method, kind), ALLOWED)
            fields = body if body else query
            self.assertEqual((fields['projectId'], fields['environment']), (PROJECT, 'prod'))
            self.assertNotIn('forceDelete', json.dumps([query, body]))
            if kind in ('secret', '/api/v4/secrets'):
                self.assertEqual(fields['type'], 'shared')
            if method == 'GET' and kind in ('secret', '/api/v4/secrets'):
                self.assertEqual((query['expandSecretReferences'], query['includeImports']), ('false', 'false'))

    def assert_clean(self, *results):
        text = json.dumps(results or self.results, ensure_ascii=False)
        for value in SECRETS:
            for form in (value, base64.b64encode(value.encode()).decode(), pm.encode(value), json.dumps(value)[1:-1]):
                self.assertNotIn(form, text)


class Present(Harness):
    def test_marking_adds_then_a_second_mark_is_unchanged(self):
        result = self.sync()
        self.assertEqual(result['outcome'], 'added')
        self.assertEqual(result['changed'], {'password': True, 'fields': ['record']})
        self.assertEqual(result['versions'], {'before': {'PASSWORD': None, 'ACCOUNT': None},
                                              'after': {'PASSWORD': 1, 'ACCOUNT': 1}})
        self.assertEqual((result['history_added'], result['foreign_keys']), ([], []))
        remote = result['remote']
        self.assertEqual(set(remote), {'path', 'password', 'account', 'folder_id'})
        self.assertEqual(remote['path'], HERE)
        self.assertEqual((remote['password']['version'], remote['account']['version']), (1, 1))
        self.assertEqual(remote['folder_id'], self.server.envs['prod']['folders'][FOLDER])
        self.assertEqual(self.stored('PASSWORD'), DEFAULT)
        self.mark()
        again = self.sync()
        self.assertEqual(again['outcome'], 'unchanged')
        self.assertEqual(again['changed'], {'password': False, 'fields': []})
        self.assertEqual(again['versions'], {'before': {'PASSWORD': 1, 'ACCOUNT': 1}, 'after': {'PASSWORD': 1, 'ACCOUNT': 1}})
        self.assertEqual((self.writes(), again['remote']), ([], remote))
        self.assert_clean()

    def test_the_payload_is_the_default_and_the_schema_2_record_only(self):
        self.fresh(make_account(values=(HISTORY, DEFAULT, SECOND), default=1, username='', login_url=None))
        self.sync()
        self.assertEqual(self.stored('PASSWORD'), DEFAULT)
        record = self.record()
        self.assertEqual(tuple(sorted(record)), tuple(sorted(api.SYNCED_ACCOUNT_FIELDS)))
        self.assertEqual(record, {'schema_version': 2, 'id': ACCOUNT_ID, 'label': 'Example', 'service': 'example.test',
                                  'username': '', 'origins': ['https://example.test'], 'login_url': None,
                                  'auth': 'password'})
        self.assertEqual(engine.synced_record(self.account), record)
        self.assertEqual(sorted(k for _, k in self.server.envs['prod']['secrets']), ['ACCOUNT', 'PASSWORD'])
        sent = json.dumps([b for _, _, _, b in self.server.calls], ensure_ascii=False)
        for value in (HISTORY, SECOND, NOTE, SEED):
            self.assertNotIn(value, sent)
            self.assertNotIn(base64.b64encode(value.encode()).decode(), sent)

    def test_every_special_character_default_is_stored_and_compared_exactly(self):
        for value in SPECIAL:
            with self.subTest(value=value):
                self.fresh(make_account(values=(value,)))
                self.assertEqual(self.sync()['outcome'], 'added')
                self.assertEqual(self.stored('PASSWORD'), value)
                self.mark()
                self.assertEqual(self.sync()['outcome'], 'unchanged')
                self.assertEqual(self.writes(), [])

    def test_a_default_switch_updates_the_password_and_gives_both_versions(self):
        self.sync()
        self.account['default'] = self.account['history'][1]['id']
        self.mark()
        result = self.sync()
        self.assertEqual(result['outcome'], 'updated')
        self.assertEqual(result['changed'], {'password': True, 'fields': []})
        self.assertEqual(result['versions'], {'before': {'PASSWORD': 1, 'ACCOUNT': 1}, 'after': {'PASSWORD': 2, 'ACCOUNT': 1}})
        self.assertEqual(self.writes(), [('PATCH', '/api/v4/secrets/PASSWORD', FOLDER)])
        self.assertEqual((self.stored('PASSWORD'), result['history_added']), (HISTORY, []))
        self.assert_clean()

    def test_a_synced_field_change_names_the_fields(self):
        self.sync()
        self.account.update(label='Example renamed', origins=['https://example.test', 'https://login.example.test'],
                            login_url='https://login.example.test/')
        self.mark()
        result = self.sync()
        self.assertEqual(result['outcome'], 'updated')
        self.assertEqual(result['changed'], {'password': False, 'fields': ['label', 'origins', 'login_url']})
        self.assertEqual(result['versions']['after'], {'PASSWORD': 1, 'ACCOUNT': 2})
        self.assertEqual(self.writes(), [('PATCH', '/api/v4/secrets/ACCOUNT', FOLDER)])
        self.assertEqual(self.record()['label'], 'Example renamed')

    def test_unsynced_changes_write_nothing(self):
        self.sync()
        self.account.update(totp={'seed': None, 'auto': False}, site='https://other.test/',
                            cert_exceptions=[{'host': '192.168.99.1'}], revision=9, last_use={'at': NOW})
        self.account['history'].append(entry(50, SECOND))
        self.mark()
        self.assertEqual(self.sync()['outcome'], 'unchanged')
        self.assertEqual(self.writes(), [])

    def test_a_password_and_fields_change_together(self):
        self.sync()
        self.account.update(default=self.account['history'][1]['id'], auth='other', username='user1-new')
        result = self.sync()
        self.assertEqual(result['changed'], {'password': True, 'fields': ['username', 'auth']})
        self.assertEqual(result['versions']['after'], {'PASSWORD': 2, 'ACCOUNT': 2})

    def test_an_infisical_edit_goes_to_the_history_before_it_is_overwritten(self):
        self.sync()
        self.edit('PASSWORD', EDITED)
        self.mark()
        result = self.sync()
        self.assertEqual(result['outcome'], 'updated')
        self.assertEqual(result['changed'], {'password': True, 'fields': []})
        (before_calls, values), = self.persisted
        self.assertEqual(values, [EDITED])
        patch_at = next(i for i, (m, r, q, b) in enumerate(self.server.calls) if m == 'PATCH')
        self.assertLessEqual(before_calls, patch_at)                             # kept first, then replaced
        added = self.account['history'][-1]
        self.assertEqual(result['history_added'], [added['id']])
        self.assertEqual((added['value'], added['added_by']['source']), (EDITED, 'infisical'))
        self.assertEqual(self.account['default'], self.account['history'][0]['id'])   # never the Default
        self.assertEqual(result['versions'], {'before': {'PASSWORD': 2, 'ACCOUNT': 1}, 'after': {'PASSWORD': 3, 'ACCOUNT': 1}})
        self.assertEqual(self.stored('PASSWORD'), DEFAULT)
        self.assert_clean()

    def test_an_edit_to_a_value_the_history_holds_is_not_added_again(self):
        self.sync()
        self.edit('PASSWORD', HISTORY)
        result = self.sync()
        self.assertEqual((result['outcome'], result['history_added'], self.persisted), ('updated', [], []))
        self.assertEqual(self.stored('PASSWORD'), DEFAULT)

    def test_an_edit_stored_verbatim_or_encoded_is_read_exactly(self):
        for value, encoded in (('P@ss-6 typed in the web UI', False), (' spaced ${x} ', True)):
            with self.subTest(value=value):
                self.fresh()
                self.sync()
                self.edit('PASSWORD', value, encoded=encoded)
                self.sync()
                self.assertEqual(self.persisted[0][1], [value])

    def test_a_removed_default_is_not_brought_back(self):
        self.fresh(make_account(values=(DEFAULT, SECOND)))
        self.sync()
        # The owner switches to SECOND and removes DEFAULT (it moves to the removed list, out of the history).
        self.account['history'] = [self.account['history'][1]]
        self.account['default'] = self.account['history'][0]['id']
        result = self.sync()
        self.assertEqual((result['outcome'], result['history_added'], self.persisted), ('updated', [], []))
        self.assertEqual(self.stored('PASSWORD'), SECOND)

    def test_without_a_recorded_identity_an_unknown_value_is_kept(self):
        self.fresh(make_account(values=(DEFAULT, SECOND)))
        self.sync()
        self.account['history'] = [self.account['history'][1]]
        self.account['default'] = self.account['history'][0]['id']
        self.sync(remote=None)            # CE cannot tell its own write from an edit: nothing is lost
        self.assertEqual(self.persisted[0][1], [DEFAULT])

    def test_an_account_without_a_default(self):
        self.fresh(make_account(values=(), auth='sso'))
        result = self.sync()
        self.assertEqual((result['outcome'], result['changed']), ('added', {'password': False, 'fields': ['record']}))
        self.assertEqual((self.stored('PASSWORD'), result['versions']['after']), (None, {'PASSWORD': None, 'ACCOUNT': 1}))
        self.assertIsNone(result['remote']['password'])
        # Infisical gains a PASSWORD nobody can account for: CE has no Default to replace it with, so it stays.
        self.server.put('prod', FOLDER, 'PASSWORD', pm.encode(EDITED))
        self.mark()
        result = self.sync()
        self.assertEqual((result['outcome'], self.writes(), self.persisted), ('conflict', [], []))
        self.assertEqual(self.stored('PASSWORD'), EDITED)

    def test_removing_the_last_password_deletes_syncs_own_password(self):
        self.fresh(make_account(values=(DEFAULT,)))
        self.sync()
        self.account.update(history=[], default=None)
        self.mark()
        result = self.sync()
        self.assertEqual((result['outcome'], result['changed']), ('updated', {'password': True, 'fields': []}))
        self.assertEqual(self.writes(), [('DELETE', '/api/v4/secrets/PASSWORD', FOLDER)])
        self.assertEqual((result['versions']['after'], result['remote']['password']), ({'PASSWORD': None, 'ACCOUNT': 1}, None))
        self.assertEqual(self.persisted, [])

    def test_an_unmarked_account_is_never_written(self):
        for marked in (False, None, 'yes'):
            with self.subTest(marked=marked):
                self.fresh(make_account(marked=marked))
                result = self.sync()
                self.assertEqual((result['outcome'], result['remote'], self.server.calls), ('refused', None, []))
        self.fresh(make_account(sync=None))
        self.assertEqual(self.sync()['outcome'], 'refused')

    def test_foreign_keys_are_reported_and_never_touched(self):
        self.server.put('prod', FOLDER, 'TOTP_SEED', SEED)
        self.server.put('prod', FOLDER, 'OTHER_KEY', 'foreign-value')
        self.server.put('prod', FOLDER, 'NOTES', 'personal-value', kind='personal')
        self.server.mkdir('prod', FOLDER + '/sub')
        result = self.sync()
        self.assertEqual(result['outcome'], 'added')
        self.assertEqual(result['foreign_keys'], ['NOTES', 'OTHER_KEY', 'TOTP_SEED', 'sub/'])
        self.assertEqual((self.server.stored(FOLDER, 'TOTP_SEED'), self.server.stored(FOLDER, 'OTHER_KEY')),
                         (SEED, 'foreign-value'))

    def test_an_adopted_schema_1_record_is_rewritten_as_schema_2(self):
        old = self.server.account(('web', 'example-test', 'user1'), password=DEFAULT, totp=SEED, id=ACCOUNT_ID,
                                  label='Example', service='example.test', username='user1',
                                  origins=['https://example.test'], note='old note')
        listed = {i['key']: i for i in self.vault.keys(FOLDER, False)}
        self.remote = {'path': HERE, 'password': {'id': listed['PASSWORD']['id'], 'version': 1},
                       'account': {'id': listed['ACCOUNT']['id'], 'version': 1},
                       'folder_id': self.server.envs['prod']['folders'][FOLDER]}
        self.assertEqual(old['schema_version'], 1)
        self.mark()
        result = self.sync()
        self.assertEqual(result['outcome'], 'updated')
        self.assertEqual(result['changed'], {'password': False, 'fields': ['schema_version', 'login_url', 'record']})
        self.assertEqual(self.writes(), [('PATCH', '/api/v4/secrets/ACCOUNT', FOLDER)])
        self.assertEqual(self.record()['schema_version'], 2)
        self.assertNotIn('note', self.record())
        self.assertEqual(result['foreign_keys'], ['TOTP_SEED'])

    def test_another_accounts_record_at_the_path_is_a_conflict(self):
        self.server.account(('web', 'example-test', 'user1'), password=EDITED, id=OTHER_ID)
        self.mark()
        result = self.sync()
        self.assertEqual((result['outcome'], self.writes(), self.persisted, result['remote']), ('conflict', [], [], None))


class Moves(Harness):
    def test_a_moved_account_is_written_at_its_new_path_then_removed_from_the_old(self):
        self.sync()
        self.account['path'] = NEW
        self.mark()
        result = self.sync()
        self.assertEqual(result['outcome'], 'updated')
        self.assertEqual(result['changed'], {'password': False, 'fields': ['path']})
        self.assertEqual(result['versions'], {'before': {'PASSWORD': 1, 'ACCOUNT': 1}, 'after': {'PASSWORD': 1, 'ACCOUNT': 1}})
        writes = self.writes()
        self.assertEqual(writes, [('POST', '/api/v2/folders', '/web/example-test'),
                                  ('POST', '/api/v4/secrets/ACCOUNT', NEW_FOLDER),
                                  ('POST', '/api/v4/secrets/PASSWORD', NEW_FOLDER),
                                  ('DELETE', '/api/v4/secrets/PASSWORD', FOLDER),
                                  ('DELETE', '/api/v4/secrets/ACCOUNT', FOLDER),
                                  ('DELETE', writes[-1][1], '/web/example-test')])
        self.assertEqual((self.stored('PASSWORD', NEW_FOLDER), self.record(NEW_FOLDER)['id']), (DEFAULT, ACCOUNT_ID))
        self.assertNotIn(FOLDER, self.folders())
        self.assertEqual(result['remote']['path'], NEW)
        self.assertEqual(result['remote']['folder_id'], self.server.envs['prod']['folders'][NEW_FOLDER])

    def test_a_move_leaves_and_reports_foreign_keys_at_the_old_path(self):
        self.sync()
        self.server.put('prod', FOLDER, 'OTHER_KEY', 'foreign-value')
        self.account.update(path=NEW, label='Renamed')
        result = self.sync()
        self.assertEqual(result['changed'], {'password': False, 'fields': ['label', 'path']})
        self.assertEqual(result['foreign_keys'], ['OTHER_KEY'])
        self.assertIn(FOLDER, self.folders())
        self.assertEqual([k for p, k in self.server.envs['prod']['secrets'] if p == FOLDER], ['OTHER_KEY'])

    def test_a_move_that_fails_keeps_the_old_path_recorded_and_the_next_call_finishes_it(self):
        for kind in ('lost', 'lost_after', 'status:429'):
            with self.subTest(kind=kind):
                self.fresh()
                first = self.sync()
                self.account['path'] = NEW
                self.server.fault(on('DELETE', 'PASSWORD', FOLDER), kind)
                result = self.sync()
                self.assertEqual(result['outcome'], 'rate_limited' if kind == 'status:429' else 'unknown')
                self.assertEqual(result['remote'], first['remote'])
                self.assertEqual(result['changed'], {'password': False, 'fields': []})
                self.mark()
                done = self.sync()
                self.assertEqual((done['outcome'], done['changed']), ('updated', {'password': False, 'fields': ['path']}))
                self.assertFalse([w for w in self.writes() if w[2] == NEW_FOLDER])      # never written twice
                self.assertNotIn(FOLDER, self.folders())
                self.assertEqual(done['remote']['path'], NEW)

    def test_a_moved_key_that_changed_meanwhile_stops_the_move(self):
        self.sync()
        self.account['path'] = NEW
        self.server.fault(on('POST', 'PASSWORD', NEW_FOLDER), 'then',
                          then=lambda server: self.edit('PASSWORD', HISTORY))
        result = self.sync()
        self.assertEqual(result['outcome'], 'conflict')
        self.assertEqual(self.stored('PASSWORD'), HISTORY)                      # left where it was
        self.assertEqual(result['remote']['path'], HERE)

    def test_unmarking_after_an_unfinished_move_cleans_both_paths(self):
        self.sync()
        self.account['path'] = NEW
        self.server.fault(on('POST', 'PASSWORD', NEW_FOLDER), 'lost_after')
        self.assertEqual(self.sync()['outcome'], 'unknown')
        self.assertEqual(self.remote['path'], HERE)
        result = self.sync('absent')
        self.assertEqual(result['outcome'], 'removed')
        self.assertEqual((result['remote'], self.server.envs['prod']['secrets']), (None, {}))
        self.assertEqual(self.folders(), {'/', '/web', '/web/example-test'})

    def test_unmarking_leaves_a_new_path_that_holds_another_accounts_record(self):
        self.sync()
        self.server.account(('web', 'example-test', 'user1-renamed'), password=EDITED, id=OTHER_ID)
        self.account['path'] = NEW
        result = self.sync('absent')
        self.assertEqual(result['outcome'], 'removed')
        self.assertEqual(self.stored('PASSWORD', NEW_FOLDER), EDITED)
        self.assertEqual(self.persisted, [])


class Removal(Harness):
    def test_unmarking_removes_password_then_account_then_the_empty_folder(self):
        self.sync()
        self.mark()
        result = self.sync('absent')
        self.assertEqual(result['outcome'], 'removed')
        self.assertEqual(result['changed'], {'password': True, 'fields': ['record']})
        self.assertEqual(result['versions'], {'before': {'PASSWORD': 1, 'ACCOUNT': 1}, 'after': {'PASSWORD': None, 'ACCOUNT': None}})
        self.assertIsNone(result['remote'])
        writes = self.writes()
        self.assertEqual(writes[:2], [('DELETE', '/api/v4/secrets/PASSWORD', FOLDER),
                                      ('DELETE', '/api/v4/secrets/ACCOUNT', FOLDER)])
        self.assertTrue(writes[2][1].startswith('/api/v2/folders/') and len(writes) == 3)
        self.assertEqual(self.folders(), {'/', '/web', '/web/example-test'})     # parents stay
        self.assert_clean()

    def test_unmarking_leaves_and_reports_foreign_keys(self):
        self.sync()
        self.server.put('prod', FOLDER, 'TOTP_SEED', SEED)
        self.server.put('prod', FOLDER, 'OTHER_KEY', 'foreign-value')
        result = self.sync('absent')
        self.assertEqual((result['outcome'], result['foreign_keys']), ('removed', ['OTHER_KEY', 'TOTP_SEED']))
        self.assertIn(FOLDER, self.folders())
        self.assertEqual(sorted(k for _, k in self.server.envs['prod']['secrets']), ['OTHER_KEY', 'TOTP_SEED'])
        self.assertEqual(self.server.stored(FOLDER, 'TOTP_SEED'), SEED)
        self.assertIsNone(result['remote'])

    def test_unmarking_without_a_recorded_identity_calls_nothing(self):
        self.server.account(('web', 'example-test', 'user1'), password=DEFAULT, id=ACCOUNT_ID)
        self.mark()
        result = self.sync('absent', remote=None)
        self.assertEqual((result['outcome'], result['remote'], self.server.calls[self.calls:]), ('unchanged', None, []))

    def test_unmarking_keeps_an_infisical_edit_first(self):
        self.sync()
        self.edit('PASSWORD', EDITED)
        result = self.sync('absent')
        self.assertEqual(result['outcome'], 'removed')
        (before_calls, values), = self.persisted
        delete_at = next(i for i, (m, r, q, b) in enumerate(self.server.calls) if m == 'DELETE')
        self.assertEqual(values, [EDITED])
        self.assertLessEqual(before_calls, delete_at)
        self.assertEqual(result['history_added'], [self.account['history'][-1]['id']])

    def test_an_object_sync_did_not_write_is_never_deleted(self):
        self.sync()
        # Replaced in the web UI: the same name, another object.
        del self.server.envs['prod']['secrets'][(FOLDER, 'PASSWORD')]
        self.server.put('prod', FOLDER, 'PASSWORD', pm.encode(EDITED))
        self.mark()
        result = self.sync('absent')
        self.assertEqual((result['outcome'], self.writes(), self.persisted), ('conflict', [], []))
        # Added in the web UI under a name sync holds nothing for: left and reported.
        self.fresh(make_account(values=(), auth='sso'))
        self.sync()
        self.server.put('prod', FOLDER, 'PASSWORD', pm.encode(EDITED))
        result = self.sync('absent')
        self.assertEqual((result['outcome'], result['foreign_keys']), ('removed', ['PASSWORD']))
        self.assertEqual(self.stored('PASSWORD'), EDITED)
        self.assertIn(FOLDER, self.folders())

    def test_a_password_replaced_while_it_is_read_is_not_deleted(self):
        self.sync()

        def replace(server):
            del server.envs['prod']['secrets'][(FOLDER, 'PASSWORD')]
            server.put('prod', FOLDER, 'PASSWORD', pm.encode(EDITED))
        self.server.fault(on('GET', 'secrets', FOLDER), 'then', then=replace)
        self.mark()
        result = self.sync('absent')
        self.assertEqual((result['outcome'], self.writes(), self.persisted), ('conflict', [], []))
        self.assertEqual(self.stored('PASSWORD'), EDITED)

    def test_unmarking_what_is_already_gone_is_unchanged(self):
        self.sync()
        self.server.envs['prod']['secrets'].clear()
        del self.server.envs['prod']['folders'][FOLDER]
        result = self.sync('absent')
        self.assertEqual((result['outcome'], result['remote']), ('unchanged', None))
        self.assertEqual(self.sync('absent')['outcome'], 'unchanged')

    def test_a_folder_recreated_by_someone_else_is_left(self):
        self.sync()
        self.server.envs['prod']['folders'][FOLDER] = 'folder-someone-else'
        result = self.sync('absent')
        self.assertEqual(result['outcome'], 'removed')
        self.assertIn(FOLDER, self.folders())


class Outcomes(Harness):
    def test_a_lost_write_answer_is_reconciled_without_a_duplicate_write(self):
        self.server.fault(on('POST', 'PASSWORD'), 'lost_after')                 # applied, the answer lost
        result = self.sync()
        self.assertEqual(result['outcome'], 'unknown')
        self.assertEqual(result['remote']['password'], {'id': None, 'version': None})
        self.assertEqual(result['remote']['account']['version'], 1)
        self.assertEqual(result['changed'], {'password': False, 'fields': ['record']})
        self.mark()
        again = self.sync()
        self.assertEqual((again['outcome'], self.writes()), ('unchanged', []))
        self.assertEqual(sum(1 for m, r, q, b in self.server.calls if (m, r) == ('POST', '/api/v4/secrets/PASSWORD')), 1)
        self.assertEqual(again['remote']['password']['version'], 1)

    def test_an_update_that_never_arrived_is_written_once_next_time(self):
        self.sync()
        self.account['default'] = self.account['history'][1]['id']
        for kind in ('lost', 'status:503', 'status:500'):
            with self.subTest(kind=kind):
                self.server.fault(on('PATCH', 'PASSWORD'), kind)
                result = self.sync()
                self.assertEqual(result['outcome'], 'unknown')                  # a 5xx write is an unknown outcome
                self.assertEqual(result['remote']['password'], {'id': None, 'version': None})
                self.assertEqual(result['versions']['after'], {'PASSWORD': None, 'ACCOUNT': 1})
        self.mark()
        result = self.sync()
        self.assertEqual((result['outcome'], self.writes()), ('updated', [('PATCH', '/api/v4/secrets/PASSWORD', FOLDER)]))
        self.assertEqual((self.persisted, self.stored('PASSWORD')), ([], HISTORY))

    def test_a_write_that_cannot_be_verified_is_unknown(self):
        self.sync()
        self.account['default'] = self.account['history'][1]['id']
        reads = iter([False, True])
        self.server.fault(lambda m, r, q, b: m == 'GET' and r == '/api/v4/secrets/PASSWORD' and next(reads), 'lost',
                          times=1)
        result = self.sync()
        self.assertEqual(result['outcome'], 'unknown')
        self.mark()
        self.assertEqual((self.sync()['outcome'], self.writes()), ('unchanged', []))

    def test_rate_limited(self):
        self.server.fault(on('GET', 'folders'), 'status:429')
        result = self.sync()
        self.assertEqual((result['outcome'], result['remote'], self.writes(0)), ('rate_limited', None, []))
        first = self.sync()
        self.account['default'] = self.account['history'][1]['id']
        self.server.fault(on('PATCH', 'PASSWORD'), 'status:429')
        result = self.sync()
        self.assertEqual(result['outcome'], 'rate_limited')
        self.assertEqual(result['remote'], first['remote'])                    # definitely not applied
        self.assertEqual(result['versions']['after'], {'PASSWORD': 1, 'ACCOUNT': 1})
        self.server.fault(on('GET', 'PASSWORD'), 'status:429')
        self.assertEqual(self.sync()['outcome'], 'rate_limited')
        self.mark()
        self.assertEqual(self.sync()['outcome'], 'updated')
        self.assertEqual(len(self.writes()), 1)

    def test_a_failure_before_any_write_is_unavailable(self):
        for match, kind in ((on('GET', 'secrets'), 'status:500'), (on('GET', 'folders'), 'lost'),
                            (on('GET', 'PASSWORD'), 'status:503'), (on('GET', 'ACCOUNT'), 'lost')):
            with self.subTest(kind=kind):
                self.fresh()
                self.server.put('prod', FOLDER, 'PASSWORD', pm.encode(DEFAULT))
                self.server.put('prod', FOLDER, 'ACCOUNT', pm.encode(pm.canonical(engine.synced_record(self.account))))
                self.server.fault(match, kind)
                result = self.sync()
                self.assertEqual((result['outcome'], self.writes(0), result['remote']), ('unavailable', [], None))
        self.fresh()
        with patch.object(self.vault, 'folders', side_effect=s.Refusal('Vault unreachable; nothing was sent.')):
            self.assertEqual((self.sync()['outcome'], self.remote), ('unavailable', None))
        with patch.object(self.vault, 'create', side_effect=s.Refusal('Vault unreachable; nothing was sent.')):
            result = self.sync()
        # The folder was made before the write that was never sent: sync records where it may hold something.
        self.assertEqual(result['outcome'], 'unavailable')
        self.assertEqual(result['remote'], {'path': HERE, 'password': None, 'account': None,
                                            'folder_id': self.server.envs['prod']['folders'][FOLDER]})

    def test_a_4xx_is_refused(self):
        self.sync()
        self.account['default'] = self.account['history'][1]['id']
        for match, kind in ((on('PATCH', 'PASSWORD'), 'status:403'), (on('PATCH', 'PASSWORD'), 'approval'),
                            (on('GET', 'secrets'), 'status:401')):
            with self.subTest(kind=kind):
                before = self.remote
                self.server.fault(match, kind)
                result = self.sync()
                self.assertEqual((result['outcome'], result['remote']), ('refused', before))
        self.assertEqual(self.stored('PASSWORD'), DEFAULT)

    def test_conflicts(self):
        self.sync()
        self.account['default'] = self.account['history'][1]['id']
        # Someone writes right after CE: the readback is not what CE sent.
        self.server.fault(on('PATCH', 'PASSWORD'), 'then', then=lambda server: self.edit('PASSWORD', CONCURRENT))
        result = self.sync()
        self.assertEqual(result['outcome'], 'conflict')
        self.assertEqual(result['remote']['password'], {'id': None, 'version': None})
        result = self.sync()                       # the next call keeps the concurrent value, then writes
        self.assertEqual((result['outcome'], self.persisted[-1][1]), ('updated', [CONCURRENT]))
        self.assertEqual(self.stored('PASSWORD'), HISTORY)
        # The version moved by more than CE's own write.
        self.account['default'] = self.account['history'][0]['id']
        self.server.fault(on('PATCH', 'PASSWORD'), 'then', then=lambda server: self.edit('PASSWORD', DEFAULT))
        self.assertEqual(self.sync()['outcome'], 'conflict')
        self.assertEqual(self.sync()['outcome'], 'unchanged')
        # A key that appeared, or vanished, since it was listed.
        self.fresh()
        self.server.fault(on('POST', 'PASSWORD'), 'status:400')
        result = self.sync()
        self.assertEqual(result['outcome'], 'conflict')
        self.assertIsNone(result['remote']['password'])                          # definitely not applied
        self.assertEqual(self.sync()['outcome'], 'updated')
        self.account['default'] = self.account['history'][1]['id']
        self.server.fault(on('PATCH', 'PASSWORD'), 'status:404')
        self.assertEqual(self.sync()['outcome'], 'conflict')
        self.assertEqual(self.server.faults, [])

    def test_a_value_om_cannot_read_exactly_is_left_as_a_conflict(self):
        for stored in ('om-enc:b64:not base64!', 'om-enc:rot13:abc', ''):
            with self.subTest(stored=stored):
                self.fresh()
                self.sync()
                self.server.envs['prod']['secrets'][(FOLDER, 'PASSWORD')].update(value=stored, version=2)
                self.mark()
                result = self.sync()
                self.assertEqual((result['outcome'], self.writes(), self.persisted), ('conflict', [], []))
                self.assertEqual(self.server.stored(FOLDER, 'PASSWORD'), stored)

    def test_a_store_that_refuses_persist_history_gets_nothing_written(self):
        self.sync()
        self.edit('PASSWORD', EDITED)
        for persist in (lambda values: (_ for _ in ()).throw(s.Coded('refused')), lambda values: None,
                        lambda values: ['e1', 'e2'], lambda values: (_ for _ in ()).throw(OSError('disk full'))):
            self.mark()
            result = self.sync(persist=persist)
            self.assertEqual((result['outcome'], self.writes(), result['history_added']), ('refused', [], []))
        self.assertEqual(self.stored('PASSWORD'), EDITED)

    def test_check_runs_before_every_write_and_what_it_raises_stops_the_call_as_unavailable(self):
        """4.5.0 review F2: whatever check() raises (the client went away, the deferred deadline) stops the call
        before that write, as unavailable, and the result records every object already written, so a later unmark
        removes it. It used to propagate and lose that record."""
        self.sync()
        self.assertEqual(self.checks, 3)                                        # folder, ACCOUNT, PASSWORD
        self.fresh()
        calls = iter([None, s.Refusal('Peer exited or changed context.')])

        def check():
            failure = next(calls)
            if failure:
                raise failure
        result = self.sync(check=check)
        self.assertEqual(result['outcome'], 'unavailable')
        self.assertEqual(sorted(k for _, k in self.server.envs['prod']['secrets']), [])
        self.assertTrue(result['remote']['folder_id'], 'the folder it made is recorded')
        result = self.sync()                                                   # reconciled from what is there
        self.assertEqual((result['outcome'], self.stored('PASSWORD')), ('added', DEFAULT))

    def test_an_interruption_at_any_write_then_an_unmark_leaves_infisical_empty(self):
        """4.5.0 review F2: check() failing before the second, third or later write of a first sync, then an unmark
        by the recorded identity: nothing of the account stays in Infisical."""
        for fail_at in range(2, 9):
            with self.subTest(fail_at=fail_at):
                self.fresh()
                count = [0]

                def check():
                    count[0] += 1
                    if count[0] == fail_at:
                        raise s.Coded('unavailable', 'Out of time.')
                first = self.sync(check=check)
                self.remote = first['remote']
                gone = self.sync(target='absent')
                self.assertIn(gone['outcome'], ('removed', 'unchanged'))
                self.assertEqual(sorted(k for _, k in self.server.envs['prod']['secrets']), [], fail_at)
                self.assertNotIn(FOLDER, self.folders(), fail_at)

    def test_one_outcome_per_account_and_one_failure_leaves_the_others(self):
        """R7: bulk sync is one reconcile per account; a failure on one neither stops nor undoes the others."""
        names = ('github', 'vercel', 'neon', 'unifi', 'google')
        accounts = [make_account(path='/dev/%s-example-test/user1/' % n, id='%08d-0000-4000-8000-%012d' % (i, i),
                                 origins=['https://%s.example.test' % n]) for i, n in enumerate(names)]
        self.server.fault(on('POST', 'ACCOUNT', '/dev/neon-example-test/user1'), 'status:429')
        outcomes, remotes = [], []
        for account in accounts:
            self.account, self.remote = account, None
            outcomes.append(self.sync()['outcome'])
            remotes.append(self.remote)
        self.assertEqual(outcomes, ['added', 'added', 'rate_limited', 'added', 'added'])
        self.account, self.remote = accounts[2], remotes[2]
        self.assertEqual(self.sync()['outcome'], 'added')
        self.assertEqual(len([k for p, k in self.server.envs['prod']['secrets'] if k == 'PASSWORD']), 5)


class Extras(Harness):
    """NOTE, and TOTP_SEED behind the account's own switch (#1252)."""

    def setUp(self):
        super().setUp()
        self.fresh(make_account(note=NOTE))

    def fresh(self, account=None):
        super().fresh(account)
        self.notes = []

    def persist_note(self, text):
        self.notes.append((len(self.server.calls), text))

    def sync(self, target='present', persist_note=None):
        result = engine.reconcile(self.vault, self.account, target=target, remote=self.remote, check=self.check,
                                  persist_history=self.persist, persist_note=persist_note or self.persist_note)
        self.remote = result['remote']
        self.results.append(result)
        self.assert_clean(result)
        return result

    def seed_on(self, on=True):
        self.account['sync'].pop('seed', None)
        if on:
            self.account['sync']['seed'] = True

    def test_a_note_is_added_edited_cleared_and_unmarked(self):
        result = self.sync()
        self.assertEqual((result['outcome'], result['changed']['fields']), ('added', ['record', 'note']))
        self.assertEqual((self.stored('NOTE'), result['versions']['after']['NOTE']), (NOTE, 1))
        self.assertEqual(result['remote']['note']['version'], 1)
        self.assertEqual(self.sync()['outcome'], 'unchanged')
        self.account['note'] = '  two\nlines ${HOME} '
        self.mark()
        result = self.sync()
        self.assertEqual(result['changed'], {'password': False, 'fields': ['note']})
        self.assertEqual(self.writes(), [('PATCH', '/api/v4/secrets/NOTE', FOLDER)])
        self.assertEqual((self.stored('NOTE'), self.notes), ('  two\nlines ${HOME} ', []))
        self.account['note'] = ''
        self.mark()
        result = self.sync()
        self.assertEqual((result['outcome'], self.writes()), ('updated', [('DELETE', '/api/v4/secrets/NOTE', FOLDER)]))
        self.assertNotIn('note', result['remote'])
        self.assertEqual((self.stored('NOTE'), self.stored('PASSWORD'), self.notes), (None, DEFAULT, []))
        self.account['note'] = NOTE
        self.sync()
        self.assertEqual(self.sync('absent')['outcome'], 'removed')
        self.assertEqual((self.server.envs['prod']['secrets'], self.remote, self.notes), ({}, None, []))

    def test_an_infisical_note_edit_is_merged_before_anything_is_written(self):
        for found, local, merged, writes in (
                (NOTE + ' longer', NOTE, NOTE + ' longer', 0),               # extended there: taken over
                ('replaced there', NOTE, NOTE + '\n\nreplaced there', 1),    # rewritten there: both are kept
                ('replaced there', '', 'replaced there', 0),                 # cleared here, edited there: it returns
                (NOTE, NOTE + ' longer here', NOTE + ' longer here', 1)):    # the local one already holds it
            with self.subTest(found=found, local=local):
                self.fresh(make_account(note=NOTE))
                self.sync()
                self.edit('NOTE', found)
                self.account['note'] = local
                self.mark()
                result = self.sync()
                self.assertEqual((self.account['note'], self.stored('NOTE'), len(self.writes())), (merged, merged, writes))
                self.assertEqual((result['outcome'], result['changed']['fields']), ('updated', ['note']))
                self.assertEqual(result.get('merged'), ['note'] if merged != local else None)
                self.assertEqual([text for _, text in self.notes], [merged] if merged != local else [])
                for at, _ in self.notes:
                    self.assertFalse([c for c in self.server.calls[self.calls:at] if c[0] in WRITES], 'kept first')
                self.assertEqual(self.sync()['outcome'], 'unchanged')

    def test_an_edited_note_is_kept_before_unmarking_deletes_it(self):
        self.sync()
        self.edit('NOTE', 'edited there')
        result = self.sync('absent')
        self.assertEqual((result['outcome'], result['merged']), ('removed', ['note']))
        self.assertEqual((self.account['note'], self.stored('NOTE')), (NOTE + '\n\nedited there', None))

    def test_a_note_the_store_refuses_leaves_infisical_alone(self):
        def refuse(_text):
            raise ValueError('too long')
        self.sync()
        self.edit('NOTE', 'edited there')
        for target in ('present', 'absent'):
            self.mark()
            self.assertEqual(self.sync(target, persist_note=refuse)['outcome'], 'refused')
            self.assertEqual((self.writes(), self.stored('NOTE'), self.account['note']), ([], 'edited there', NOTE))

    def test_a_lost_answer_never_brings_the_old_note_or_a_conflict_back(self):
        self.seed_on()
        self.sync()
        for key, kind in (('NOTE', 'lost'), ('NOTE', 'lost_after'), ('TOTP_SEED', 'lost'), ('TOTP_SEED', 'lost_after')):
            with self.subTest(key=key, kind=kind):
                self.account['note'] += ' changed'
                self.account['totp']['seed'] = 'MFRGGZDF' if self.account['totp']['seed'] == SEED else SEED
                self.server.fault(on('PATCH', key), kind)
                self.assertEqual(self.sync()['outcome'], 'unknown')
                self.assertIn(self.sync()['outcome'], ('updated', 'unchanged'))
                self.assertEqual((self.stored('NOTE'), self.stored('TOTP_SEED'), self.notes),
                                 (self.account['note'], self.account['totp']['seed'], []))

    def test_an_unconfirmed_note_is_never_taken_for_an_edit(self):
        """Review a1.2: a write sync could not confirm is its own, so clearing or replacing that note holds."""
        def first():
            self.server.fault(on('POST', 'NOTE'), 'lost_after')
        def update():
            self.sync()
            self.account['note'] = 'second'
            self.server.fault(on('PATCH', 'NOTE'), 'lost_after')
        def moved():
            self.sync()
            self.account['path'] = NEW
            self.server.fault(on('DELETE', 'PASSWORD'), 'status:429')
        for case in (first, update, moved):
            for note in ('', 'third'):
                for target in ('present', 'absent'):
                    with self.subTest(case=case.__name__, note=note, target=target):
                        self.fresh(make_account(note=NOTE))
                        case()
                        self.assertIn(self.sync()['outcome'], ('unknown', 'rate_limited'))
                        self.assertIn('note', self.account['sync']['sent'])
                        self.assertNotIn(NOTE, str(self.account['sync']))
                        self.account['note'] = note
                        result = self.sync(target)
                        self.assertEqual((result['outcome'], 'merged' in result, self.notes, self.account['note']),
                                         ('updated' if target == 'present' else 'removed', False, [], note))
                        if target == 'present':
                            self.assertEqual((self.stored('NOTE', self.account['path'].rstrip('/')), 'sent' in self.account['sync']),
                                             (note or None, False))
                        else:
                            self.assertEqual(self.server.envs['prod']['secrets'], {})

    def test_an_edit_over_an_unconfirmed_note_is_still_merged(self):
        self.server.fault(on('POST', 'NOTE'), 'lost_after')
        self.sync()
        self.edit('NOTE', 'edited there')
        self.account['note'] = 'third'
        self.assertEqual((self.sync()['merged'], self.account['note']), (['note'], 'third\n\nedited there'))

    def test_a_seed_a_move_left_behind_is_replaced_or_deleted(self):
        """Review a1.1: the seed written by a move that did not finish, or before the broker died, stays sync's own."""
        for died in (False, True):
            for then in ('off', 'changed', 'absent'):
                with self.subTest(died=died, then=then):
                    self.fresh(make_account(note=NOTE))
                    self.sync()
                    self.seed_on()
                    recorded = self.remote
                    if not died:
                        self.account['path'] = NEW
                        self.server.fault(on('DELETE', 'PASSWORD'), 'status:429')
                    self.sync()
                    path = self.account['path']
                    self.assertEqual(self.stored('TOTP_SEED', path.rstrip('/')), SEED)
                    if died:                       # the store has the digest, written first, and not the result
                        self.remote = recorded
                        self.account['sync']['sent'] = {'totp_seed': [engine._digest(SEED)]}
                    if then == 'changed':
                        self.account['totp']['seed'] = 'MFRGGZDF'
                    else:
                        self.seed_on(False)
                    result = self.sync('absent' if then == 'absent' else 'present')
                    self.assertNotIn('seed_left', result)
                    self.assertEqual(result['outcome'], 'removed' if then == 'absent' else 'updated')
                    self.assertEqual(self.stored('TOTP_SEED', path.rstrip('/')), 'MFRGGZDF' if then == 'changed' else None)

    def test_sync_off_without_a_recorded_identity_touches_no_folder(self):
        """Review a2.1: a first sync that died recorded nothing, and the account may have moved onto another's folder
        since, so an unconfirmed digest alone never makes what is there sync's own."""
        other = make_account(note='of another account')
        other['id'] = 'f' * len(other['id'])
        engine.reconcile(self.vault, other, target='present', remote=None, check=self.check,
                         persist_history=self.persist, persist_note=self.persist_note)
        before = str(self.server.envs['prod']['secrets'])
        self.account['sync']['sent'] = {'note': [engine._digest(NOTE)]}
        self.mark()
        for target, outcome in (('present', 'conflict'), ('absent', 'unchanged')):
            self.assertEqual((self.sync(target)['outcome'], self.writes(), self.notes, self.account['note']),
                             (outcome, [], [], NOTE))
        self.assertEqual(str(self.server.envs['prod']['secrets']), before)

    def test_the_digest_is_saved_before_the_value_is_sent(self):
        def refuse():
            raise OSError('disk full')
        result = engine.reconcile(self.vault, self.account, target='present', remote=None, check=self.check,
                                  persist_history=self.persist, persist_note=self.persist_note, save=refuse)
        self.assertEqual((result['outcome'], self.stored('NOTE')), ('refused', None))

    def test_the_seed_is_synced_only_while_its_switch_is_on(self):
        self.sync()
        self.assertIsNone(self.stored('TOTP_SEED'))
        self.seed_on()
        result = self.sync()
        self.assertEqual((result['outcome'], result['changed']['fields'], self.stored('TOTP_SEED')),
                         ('updated', ['totp_seed'], SEED))
        self.account['totp']['seed'] = 'MFRGGZDF'
        self.sync()
        self.assertEqual(self.stored('TOTP_SEED'), 'MFRGGZDF')
        self.account['totp']['seed'] = None
        self.sync()
        self.assertIsNone(self.stored('TOTP_SEED'))
        self.account['totp']['seed'] = SEED
        self.sync()
        self.seed_on(False)
        self.mark()
        result = self.sync()
        self.assertEqual((result['outcome'], self.writes()), ('updated', [('DELETE', '/api/v4/secrets/TOTP_SEED', FOLDER)]))
        self.assertNotIn('totp_seed', result['remote'])
        self.assertEqual(self.sync()['outcome'], 'unchanged')

    def test_a_seed_changed_in_infisical_blocks_only_the_seed(self):
        def replaced():                  # deleted and made again there: another object under the same name
            self.server.put('prod', FOLDER, 'TOTP_SEED', 'MFRGGZDF')
        for change in (lambda: self.edit('TOTP_SEED', 'MFRGGZDF'), replaced):
            self.fresh(make_account(note=NOTE))
            self.seed_on()
            self.sync()
            change()
            self.account.update(note='note two', default=self.account['history'][1]['id'])
            for _ in range(2):
                result = self.sync()
                self.assertEqual((result['outcome'], result['seed_left']), ('conflict', True))
                self.assertEqual((self.stored('PASSWORD'), self.stored('NOTE'), self.stored('TOTP_SEED')),
                                 (HISTORY, 'note two', 'MFRGGZDF'))
            self.account['totp']['seed'] = 'MFRGGZDF'          # settled here: both agree
            result = self.sync()
            self.assertEqual((result['outcome'], 'seed_left' in result), ('unchanged', False))

    def test_the_switch_and_sync_turn_off_over_a_changed_seed_and_leave_it(self):
        for target, outcome in (('present', 'unchanged'), ('absent', 'removed')):
            for made in ('edit', 'replaced', 'unreadable'):
                with self.subTest(target=target, made=made):
                    self.fresh(make_account(note=NOTE))
                    self.seed_on()
                    self.sync()
                    if made == 'replaced':
                        self.server.put('prod', FOLDER, 'TOTP_SEED', 'MFRGGZDF')
                    else:
                        self.edit('TOTP_SEED', 'MFRGGZDF' if made == 'edit' else 'om-enc:b64:!!', encoded=made == 'edit')
                    held = self.server.stored(FOLDER, 'TOTP_SEED')
                    self.seed_on(target == 'absent')
                    result = self.sync(target)
                    self.assertEqual((result['outcome'], result['seed_left'], result['foreign_keys']),
                                     (outcome, True, ['TOTP_SEED']))
                    self.assertEqual((self.server.stored(FOLDER, 'TOTP_SEED'), self.account['totp']['seed']), (held, SEED))
                    self.assertNotIn('totp_seed', result['remote'] or {})
                    self.assertEqual(self.stored('PASSWORD'), DEFAULT if target == 'present' else None)

    def test_a_seed_sync_did_not_write_stays_foreign_while_the_switch_is_off(self):
        self.server.put('prod', FOLDER, 'TOTP_SEED', SEED)
        self.assertEqual(self.sync()['foreign_keys'], ['TOTP_SEED'])
        self.assertEqual(self.sync('absent')['foreign_keys'], ['TOTP_SEED'])
        self.assertEqual(self.stored('TOTP_SEED'), SEED)

    def test_a_move_and_an_unfinished_move_take_both_keys_along(self):
        self.seed_on()
        self.sync()
        self.account['path'] = NEW
        self.server.fault(on('DELETE', 'NOTE', FOLDER), 'status:429')
        self.assertEqual((self.sync()['outcome'], self.remote['path']), ('rate_limited', HERE))
        self.assertEqual(self.sync()['outcome'], 'updated')
        self.assertEqual((self.stored('NOTE', NEW_FOLDER), self.stored('TOTP_SEED', NEW_FOLDER)), (NOTE, SEED))
        self.assertEqual({p for p, _ in self.server.envs['prod']['secrets']}, {NEW_FOLDER})
        self.assertEqual(self.notes, [])

    def test_an_interruption_at_any_write_then_an_unmark_leaves_infisical_empty(self):
        for stop in range(1, 8):
            with self.subTest(stop=stop):
                self.fresh(make_account(note=NOTE))
                self.seed_on()
                left = [stop]

                def check():
                    left[0] -= 1
                    if left[0] < 0:
                        raise RuntimeError('the client went away')
                self.check = check
                self.sync()
                self.check = lambda: None
                self.sync('absent')
                self.assertEqual((self.server.envs['prod']['secrets'], self.notes, self.persisted), ({}, [], []))


class Died(BaseException):
    """The broker's process ends: the engine catches nothing of it, and only what save() stored is left."""


class DeadFirstSync(Harness):
    """#1330: a first sync whose broker died at any write, before it reached Infisical or after."""

    def fresh(self, account=None):
        super().fresh(account or make_account(note=NOTE))
        self.account['sync']['seed'] = True
        self.saved = copy.deepcopy(self.account['sync'])

    def save(self):
        pm_store.validate_sync(self.account['sync'])
        self.saved = copy.deepcopy(self.account['sync'])

    def sync(self, target='present'):
        """One call as the broker makes it: the recorded identity comes from the account, and the result goes there."""
        result = engine.reconcile(self.vault, self.account, target=target, remote=self.account['sync']['remote'],
                                  check=self.check, persist_history=self.persist, save=self.save)
        self.account['sync']['remote'] = result['remote']
        if target == 'absent' and result['outcome'] not in api.SYNC_FAILURES:
            self.account['sync'] = {'marked': False, 'state': 'unmarked', 'last': None, 'remote': None}
        self.save()
        self.assert_clean(result)
        return result

    def die(self, at, arrived):
        """Run a sync that dies at its write number `at`. Returns whether it got that far."""
        left, send = [at], self.server.send

        def dying(method, path, body=None):
            if method in WRITES:
                left[0] -= 1
                if left[0] == 0:
                    if arrived:
                        send(method, path, body)
                    raise Died()
            return send(method, path, body)
        try:
            with patch.object(self.server, 'send', dying):
                self.sync()
        except Died:
            self.account['sync'] = copy.deepcopy(self.saved)
            return True
        return False

    def dead(self, case, *thens):
        """case(*then) after a first sync that died at each of its writes (the folder, ACCOUNT, PASSWORD, NOTE,
        TOTP_SEED), lost and arrived."""
        for at, arrived, then in itertools.product(range(1, 6), (False, True), thens or ((),)):
            with self.subTest(at=at, arrived=arrived, then=then):
                self.fresh()
                self.assertTrue(self.die(at, arrived))
                case(*then)

    def secrets(self):
        return self.server.envs['prod']['secrets']

    def test_a_first_sync_has_five_writes(self):
        self.assertTrue(self.die(5, True))
        self.fresh()
        self.assertFalse(self.die(6, True))

    def test_sync_off_removes_what_a_dead_first_sync_wrote(self):
        def off():
            self.assertEqual((self.account['sync']['remote'] or {}).get('path'), HERE)
            self.assertIn(self.sync('absent')['outcome'], ('removed', 'unchanged'))
            self.assertEqual((self.secrets(), FOLDER in self.folders(), self.persisted), ({}, False, []))
        self.dead(off)

    def test_sync_off_leaves_what_was_there_before_a_dead_first_sync(self):
        for at, kept in ((1, {'PASSWORD', 'OTHER_KEY'}), (2, {'OTHER_KEY'})):     # ACCOUNT, then PASSWORD over theirs
            with self.subTest(at=at):
                self.fresh()
                self.server.put('prod', FOLDER, 'PASSWORD', pm.encode(EDITED))
                self.server.put('prod', FOLDER, 'OTHER_KEY', 'foreign-value')
                self.assertTrue(self.die(at, True))
                self.assertEqual(self.sync('absent')['outcome'], 'removed')
                self.assertEqual({k for _, k in self.secrets()}, kept)
                self.assertIn(EDITED, [e['value'] for e in self.account['history']])

    def test_the_next_sync_finishes_a_dead_first_sync(self):
        def again():
            self.assertIn(self.sync()['outcome'], ('added', 'updated', 'unchanged'))
            self.assertEqual([self.stored(k) for k in ('PASSWORD', 'NOTE', 'TOTP_SEED')], [DEFAULT, NOTE, SEED])
            self.assertNotIn('sent', self.account['sync'])
            self.sync('absent')
            self.assertEqual((self.secrets(), self.persisted), ({}, []))
        self.dead(again)

    def test_a_move_after_a_dead_first_sync_keeps_the_first_path(self):
        def move(then):
            self.account['path'] = NEW
            if then == 'dies again':
                self.assertTrue(self.die(3, True))
                self.assertEqual(self.account['sync']['remote']['path'], HERE)
            if then == 'present':
                self.assertEqual(self.sync()['outcome'], 'updated')
                self.assertEqual({p for p, _ in self.secrets()}, {NEW_FOLDER})
                self.assertNotIn(FOLDER, self.folders())
            self.sync('absent')
            self.assertEqual((self.secrets(), self.folders() & {FOLDER, NEW_FOLDER}, self.persisted), ({}, set(), []))
        self.dead(move, ('present',), ('absent',), ('dies again',))

    def test_a_dead_sync_that_makes_a_deleted_folder_again_is_cleaned_up_too(self):
        """The identities recorded before name objects that are gone, so they must not stand for the new ones."""
        for at, arrived, path in itertools.product(range(1, 6), (False, True), (HERE, NEW)):
            with self.subTest(at=at, arrived=arrived, path=path):
                self.fresh()
                self.sync()
                self.secrets().clear()
                del self.server.envs['prod']['folders'][FOLDER]
                self.assertTrue(self.die(at, arrived))
                self.account['path'] = path
                self.assertIn(self.sync('absent')['outcome'], ('removed', 'unchanged'))
                self.assertEqual((self.secrets(), FOLDER in self.folders()), ({}, False))

    def other(self, path):
        """Another account, synced at `path`."""
        account = make_account(path=path, values=(CONCURRENT,), note='of another account')
        account['id'] = OTHER_ID
        self.assertEqual(engine.reconcile(self.vault, account, target='present', remote=None, check=self.check,
                                          persist_history=self.persist)['outcome'], 'added')

    def test_another_accounts_folder_is_never_touched_after_a_dead_first_sync(self):
        """#1252 review a2.1, now with a recorded path: another account took the first path, or holds the new one."""
        for taken in (HERE, NEW):
            for at in (1, 2):                              # nothing arrived at the first path
                for target in ('present', 'absent'):
                    with self.subTest(taken=taken, at=at, target=target):
                        self.fresh()
                        self.assertTrue(self.die(at, False))
                        self.account['path'] = NEW
                        self.other(taken)
                        folder = taken.rstrip('/')
                        before = copy.deepcopy({k: v for k, v in self.secrets().items() if k[0] == folder})
                        result = self.sync(target)
                        self.assertEqual({k: v for k, v in self.secrets().items() if k[0] == folder}, before)
                        self.assertIn(folder, self.folders())
                        self.assertEqual((self.account['note'], self.persisted), (NOTE, []))
                        if taken == NEW:
                            self.assertEqual(result['outcome'], 'conflict' if target == 'present' else
                                             'removed' if at == 2 else 'unchanged')
                        elif target == 'present':
                            self.assertEqual((result['outcome'], result['remote']['path']), ('updated', NEW))
                            self.assertEqual(self.stored('PASSWORD', NEW_FOLDER), DEFAULT)
                        else:
                            self.assertEqual(result['outcome'], 'unchanged')

    def test_an_account_object_another_account_took_over_is_not_syncs(self):
        """Review a1.1: the object recorded for ACCOUNT, in a newer version that holds another account's id."""
        for target in ('present', 'absent'):
            with self.subTest(target=target):
                self.fresh()
                self.sync()
                self.account['path'] = NEW
                self.server.fault(on('DELETE', 'PASSWORD', FOLDER), 'status:429')
                self.assertEqual(self.sync()['outcome'], 'rate_limited')
                self.edit('ACCOUNT', '{}')                 # in Infisical: no id, so the account added here adopts it
                other = make_account(values=(CONCURRENT, DEFAULT), note='of another account')
                other['id'] = OTHER_ID
                result = engine.reconcile(self.vault, other, target='present', remote=None, check=self.check,
                                          persist_history=self.persist, persist_note=lambda _text: None)
                self.assertEqual((result['outcome'], self.record()['id']), ('updated', OTHER_ID))
                self.assertEqual(result['remote']['account']['id'], self.account['sync']['remote']['account']['id'])
                before = copy.deepcopy({k: v for k, v in self.secrets().items() if k[0] == FOLDER})
                self.sync(target)
                self.assertEqual({k: v for k, v in self.secrets().items() if k[0] == FOLDER}, before)
                self.assertEqual((self.account['note'], self.persisted), (NOTE, []))

    def test_a_broker_that_dies_in_the_note_pass_leaves_nothing_unrecorded(self):
        """#1252 with #1330: an account synced before notes were, its seed switch off and another seed in its folder.
        The pass dies at its NOTE; the pass run again, a new note, sync off and a move all start from that record."""
        other_seed = 'MFRGGZDF'
        for arrived, then in itertools.product((False, True), ('again', 'edited', 'off', 'move', 'move, off')):
            with self.subTest(arrived=arrived, then=then):
                self.fresh(make_account())
                self.account['sync'].pop('seed')
                self.server.put('prod', FOLDER, 'TOTP_SEED', other_seed)
                self.assertEqual(self.sync()['remote'].get('note'), None)
                self.account['note'] = NOTE
                self.save()
                self.assertTrue(self.die(1, arrived))
                sync = self.account['sync']
                self.assertEqual((sync['remote']['path'], sync['remote']['note'], set(sync['sent'])),
                                 (HERE, engine.MAYBE, {'note'}))
                self.assertNotIn('totp_seed', sync['remote'])
                self.assertEqual(self.stored('NOTE'), NOTE if arrived else None)
                if then == 'edited':
                    self.account['note'] = 'another note'
                if 'move' in then:
                    self.account['path'] = NEW
                if 'off' in then:
                    self.assertEqual(self.sync('absent')['outcome'], 'removed')
                    self.assertEqual({k for k in self.secrets()}, {(FOLDER, 'TOTP_SEED')})
                    self.assertNotIn(NEW_FOLDER, self.folders())
                else:
                    self.assertIn(self.sync()['outcome'], ('updated', 'unchanged'))
                    folder = NEW_FOLDER if then == 'move' else FOLDER
                    self.assertEqual({k for k in self.secrets()}, {(FOLDER, 'TOTP_SEED')} | {
                        (folder, key) for key in ('PASSWORD', 'ACCOUNT', 'NOTE')})
                    self.assertEqual(self.stored('NOTE', folder), self.account['note'])
                    self.assertNotIn('sent', self.account['sync'])
                self.assertEqual(self.server.stored(FOLDER, 'TOTP_SEED'), other_seed)
                self.assertEqual((self.account['note'], self.persisted),
                                 ('another note' if then == 'edited' else NOTE, []), 'nothing is taken for an edit')

    def test_nothing_is_sent_when_the_path_cannot_be_saved(self):
        def refuse():
            raise OSError('disk full')
        self.mark()
        result = engine.reconcile(self.vault, self.account, target='present', remote=None, check=self.check,
                                  persist_history=self.persist, save=refuse)
        self.assertEqual((result['outcome'], result['remote'], self.writes()), ('refused', None, []))

    def test_an_update_of_recorded_objects_saves_nothing_more(self):
        self.sync()
        self.account['default'] = self.account['history'][1]['id']
        saves = []
        engine.reconcile(self.vault, self.account, target='present', remote=self.account['sync']['remote'],
                         check=self.check, persist_history=self.persist, save=lambda: saves.append(1))
        self.assertEqual((self.stored('PASSWORD'), saves), (HISTORY, []))


class Contract(Harness):
    def test_the_synced_record_has_exactly_the_contract_fields(self):
        self.assertEqual(set(engine.synced_record(self.account)), set(api.SYNCED_ACCOUNT_FIELDS))
        self.assertEqual(engine.MANAGED, ('PASSWORD', 'NOTE', 'TOTP_SEED', 'ACCOUNT'))

    def test_bad_input_is_a_value_error_with_no_value(self):
        with self.assertRaises(ValueError):
            engine.reconcile(self.vault, self.account, target='sideways', remote=None, persist_history=self.persist,
                             check=self.check)
        self.account['default'] = 'e' + 'f' * 16
        with self.assertRaises(ValueError) as caught:
            self.sync()
        self.assertNotIn(DEFAULT, str(caught.exception))
        self.fresh(make_account(path='/Not A Path/'))
        with self.assertRaises(ValueError):
            self.sync()

    def test_no_value_in_any_result_exception_or_log(self):
        out, err = io.StringIO(), io.StringIO()
        with self.assertNoLogs(level='DEBUG'), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.sync()
            self.edit('PASSWORD', EDITED)
            self.sync()
            self.account['default'] = self.account['history'][1]['id']
            for match, kind in ((on('PATCH', 'PASSWORD'), 'status:429'), (on('PATCH', 'PASSWORD'), 'status:403'),
                                (on('GET', 'PASSWORD'), 'status:503'), (on('PATCH', 'PASSWORD'), 'lost_after')):
                self.server.fault(match, kind)
                self.sync()
            self.assertEqual(self.server.faults, [])
            self.account['default'] = self.account['history'][0]['id']
            self.server.fault(on('PATCH', 'PASSWORD'), 'then', then=lambda server: self.edit('PASSWORD', CONCURRENT))
            self.sync()
            self.sync()
            self.account['path'] = NEW
            self.sync()
            self.server.envs['prod']['secrets'][(NEW_FOLDER, 'PASSWORD')].update(value='om-enc:b64:!!', version=9)
            self.sync()
            self.sync('absent')
        self.assertEqual((out.getvalue(), err.getvalue()), ('', ''))
        self.assertEqual([r['outcome'] for r in self.results], [
            'added', 'updated', 'rate_limited', 'refused', 'unavailable', 'unknown', 'conflict', 'updated', 'updated',
            'conflict', 'conflict'])
        self.assert_clean()


if __name__ == '__main__':
    unittest.main()
