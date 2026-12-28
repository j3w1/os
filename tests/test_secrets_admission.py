"""Catalog schema 3, executor admission and the audience boundary; synthetic fixtures only.

Mocked: no live catalog, no vault, no network, no account lookups. Native placement
paths below are catalog strings; nothing here opens them.
"""
import support  # noqa: F401  (first: guards pwd and the network)
import builtins
import copy
import io
import json
import os
import unittest
from unittest.mock import Mock, patch

import om_secrets as s
import om_secrets_broker as b
import om_context
import om_browser_instances as instances
import om_pm_api as api
import om_vault_api as vault_api

FIXED_DOMAINS = ('j3w1', 'providers', 'infrastructure-runtime', 'historical-exposure-review')
MAIN_DOMAIN = vault_api.DOMAINS[0]
DOMAIN_NAMES = [MAIN_DOMAIN, *FIXED_DOMAINS]
DOMAINS = {name: '00000000-0000-0000-0000-%012d' % (i + 1) for i, name in enumerate(DOMAIN_NAMES)}
RECOVERY = '00000000-0000-0000-0000-000000000006'
SENTINEL = 'synthetic-sentinel-not-a-value'
FINGERPRINT = 'SHA256:' + 'Fixture0' * 5 + 'abc'      # clearly fake, 43 characters
OWNER_HOME = str(support.c.HOME)
EDGE_PATH = OWNER_HOME + '/.ssh/id_ed25519_example_gateway'
GH_PATH = OWNER_HOME + '/.config/gh/hosts.yml'


def binding(key, domain=None, klass='VAULTABLE_STATIC', **extra):
    domain = MAIN_DOMAIN if domain is None else domain
    item = {'domain': domain, 'project_id': DOMAINS[domain], 'environment': 'dev', 'path': '/fixture/' + key.lower(),
            'key': key, 'class': klass, 'admitted': True, 'purpose': 'Synthetic test', 'owner': support.c.OWNER,
            'logical_id': 'fixture-' + key.lower(), 'recovery': 'fixture only'}
    item.update(extra)
    return item


def live_shaped():
    """Schema 2 shaped like the live catalog: identity metadata, 21 aliases, 35 admitted
    bindings (33 vaultable with consumer/placement/source metadata, 2 synthetic without),
    three domains, two environments, two one-entry runtime maps, a shared exact binding and
    a repeated consumer (schema 2 never enforced either)."""
    aliases = {}
    count = 0
    for a in range(21):
        secrets = {}
        for n in range(2 if a < 14 else 1):
            count += 1
            domain = [MAIN_DOMAIN, 'j3w1', 'providers'][count % 3]
            key = 'KEY_%02d' % count
            secrets[key] = binding(key, domain, environment=['dev', 'prod'][count % 2],
                                   consumers=['consumer-%d' % a, 'consumer-%d' % a],
                                   placements=['placement/%d' % count, 'workflow/%d' % a],
                                   source_reference='ledger-%d' % count,
                                   source_observed_utc='2026-01-01T00:00:00Z')
        aliases['alias-%02d' % a] = {'secrets': secrets, 'runtime': {}}
    fixture = aliases['alias-00']['secrets']
    fixture.clear()
    fixture['FIXTURE_A'] = binding('FIXTURE_A', klass='SYNTHETIC_FIXTURE')
    fixture['FIXTURE_B'] = binding('FIXTURE_B', klass='SYNTHETIC_FIXTURE')
    aliases['alias-00']['runtime'] = {'APP_VALUE': 'FIXTURE_A'}
    aliases['alias-20']['secrets'] = copy.deepcopy(aliases['alias-19']['secrets'])   # shared exact binding
    aliases['alias-20']['runtime'] = {'SHARED_VALUE': next(iter(aliases['alias-20']['secrets']))}
    return {'schema_version': 2, 'endpoint': 'https://app.infisical.com',
            'organization_id': '00000000-0000-0000-0000-0000000000a1',
            'machine_identity_id': '00000000-0000-0000-0000-0000000000a2',
            'domains': dict(DOMAINS), 'owner_recovery_project_id': RECOVERY, 'aliases': aliases}


def v3():
    c = {'schema_version': 3, 'endpoint': 'https://app.infisical.com', 'domains': dict(DOMAINS),
         'owner_recovery_project_id': RECOVERY,
         'aliases': {
             'fixture': {'secrets': {'FIXTURE': binding('FIXTURE', klass='SYNTHETIC_FIXTURE')},
                         'runtime': {'APP_VALUE': 'FIXTURE'}},
             'explicit': {'audience': 'coding', 'secrets': {'OTHER': binding('OTHER')}, 'runtime': {}},
             'ops-admin': {'audience': 'admin',
                           'secrets': {'CLOUD_TOKEN': binding('CLOUD_TOKEN', 'infrastructure-runtime',
                                                              consumers=['admin-executor']),
                                       'HELD_TOKEN': binding('HELD_TOKEN', 'infrastructure-runtime',
                                                             admitted=False, consumers=['admin-executor'])},
                           'runtime': {}}},
         'native_placements': {
             'github-native': {'kind': 'gh-hosts', 'path': GH_PATH, 'owner': support.c.OWNER, 'class': 'NATIVE_NONEXPORTABLE',
                               'purpose': 'gh CLI login', 'logical_id': 'github-' + support.c.OWNER,
                               'consumers': ['admin-executor', 'owner-shell'],
                               'source_reference': 'fixture-ledger', 'source_observed_utc': '2026-01-01T00:00:00Z'},
             'gateway-key': {'kind': 'ssh-key', 'path': EDGE_PATH, 'owner': support.c.OWNER, 'fingerprint': FINGERPRINT,
                          'class': 'NATIVE_NONEXPORTABLE', 'purpose': 'dev to edge', 'logical_id': 'edge-ssh',
                          'consumers': ['admin-executor']}}}
    return c


def refused(test, catalog, pattern=None):
    with test.assertRaises(s.Refusal) as caught:
        s.checked_catalog(catalog)
    if pattern:
        test.assertRegex(str(caught.exception), pattern)


class SchemaTwoUnchanged(unittest.TestCase):
    def test_live_shaped_catalog_validates_and_is_returned_untouched(self):
        c = live_shaped()
        before = json.dumps(c, sort_keys=True)
        self.assertIs(s.checked_catalog(c), c)
        self.assertEqual(json.dumps(c, sort_keys=True), before)
        bindings = [i for p in c['aliases'].values() for i in p['secrets'].values()]
        self.assertEqual((len(c['aliases']), len(bindings), sum(i['admitted'] for i in bindings),
                          sum(len(p['runtime']) for p in c['aliases'].values())), (21, 35, 35, 2))

    def test_schema_3_fields_are_refused_in_schema_2(self):
        # The retired 3.x 'capabilities' list reads as absent in any schema (SchemaThree.test_retired_lists_...).
        for change in ('audience', 'native_placements', 'version-3.0'):
            c = live_shaped()
            if change == 'native_placements':
                c['native_placements'] = {}
            elif change == 'version-3.0':
                c['schema_version'] = 3.0
            else:
                c['aliases']['alias-01'][change] = 'admin' if change == 'audience' else ['edge.health']
            with self.subTest(change=change):
                refused(self, c)

    def test_schema_2_metadata_output_shape_is_unchanged(self):
        c = live_shaped()
        item = c['aliases']['alias-01']['secrets']['KEY_03']
        for verb, args, check in [
                ('list', ('alias-01',), lambda out: self.assertEqual({k for r in out for k in r}, {'name', 'class', 'admitted'})),
                ('info', ('alias-01', 'KEY_03'), lambda out: self.assertEqual({k:v for k,v in out.items() if k not in ('target','target_ref')}, item)),
                ('status', (), lambda out: self.assertEqual((out['admin_aliases'], out['native_placements']), ([], 0)))]:
            with self.subTest(verb=verb), patch.object(s, 'protected_json', return_value=c), \
                    patch.object(s, 'Client') as client, patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(s.execute(verb, *args), 0)
                check(json.loads(out.getvalue()))
                client.assert_not_called()

    def test_admit_refuses_every_schema_2_credential(self):
        c = live_shaped()
        for alias, profile in c['aliases'].items():
            for name in profile['secrets']:
                with self.subTest(credential=alias + '/' + name), self.assertRaises(s.Refusal):
                    s.admit(c, 'edge.health', alias + '/' + name)


class SchemaThree(unittest.TestCase):
    def test_valid_catalog_is_returned_untouched(self):
        c = v3()
        before = json.dumps(c, sort_keys=True)
        self.assertIs(s.checked_catalog(c), c)
        self.assertEqual(json.dumps(c, sort_keys=True), before)
        single = v3()
        del single['native_placements']['github-native']
        s.checked_catalog(single)
        bare = v3()
        del bare['native_placements']
        s.checked_catalog(bare)

    def test_alias_audience_refusals(self):
        cases = {
            'unknown audience': ('Unknown alias audience', lambda c: c['aliases']['explicit'].update(audience='owner')),
            # A typo of the retired list is an unknown key: refused, never ignored (test_retired_lists_read_as_absent).
            'unknown alias key': ('Invalid alias binding', lambda c: c['aliases']['ops-admin'].update(capability=['edge.health'])),
            'admin runtime map': ('no runtime allowlist', lambda c: c['aliases']['ops-admin'].update(runtime={'CLOUD_TOKEN': 'CLOUD_TOKEN'})),
            'admin binding without executor': ('must name the admin-executor', lambda c: c['aliases']['ops-admin']['secrets']['CLOUD_TOKEN'].pop('consumers')),
            'admin binding other consumer': ('must name the admin-executor', lambda c: c['aliases']['ops-admin']['secrets']['CLOUD_TOKEN'].update(consumers=['orca'])),
            'coding binding names executor': ('only admin-audience', lambda c: c['aliases']['explicit']['secrets']['OTHER'].update(consumers=['admin-executor'])),
            'reserved alias native': ('reserved', lambda c: c['aliases'].update(native={'secrets': {}, 'runtime': {}})),
            'admin target also coding': ('also be bound to a coding alias', lambda c: c['aliases']['explicit']['secrets'].update(
                CLOUD_TOKEN=copy.deepcopy(c['aliases']['ops-admin']['secrets']['CLOUD_TOKEN']) | {'consumers': []})),
        }
        for name, (pattern, change) in cases.items():
            c = v3()
            change(c)
            with self.subTest(name):
                refused(self, c, pattern)

    def test_retired_lists_are_refused(self):
        # 4.0.0 retired the per-capability credential lists; 4.1.0 deleted the reader that took them as absent.
        # The release migration removes them before it installs (om_release.retired_preflight).
        retired = {
            'admin alias list': lambda c: c['aliases']['ops-admin'].update(capabilities=['edge.health']),
            'empty admin alias list': lambda c: c['aliases']['ops-admin'].update(capabilities=[]),
            'coding alias list': lambda c: c['aliases']['explicit'].update(capabilities=['edge.health']),
            'placement list': lambda c: c['native_placements']['gateway-key'].update(admitted_capabilities=['edge.health']),
            'empty placement list': lambda c: c['native_placements']['github-native'].update(admitted_capabilities=[]),
        }
        for name, change in retired.items():
            c = v3()
            change(c)
            with self.subTest(name), self.assertRaises(s.Refusal):
                s.checked_catalog(c)

    def test_owner_recovery_id_anywhere_in_an_admin_binding_is_refused(self):
        compact = RECOVERY.replace('-', '')
        for field, value in [('purpose', 'see ' + RECOVERY), ('recovery', RECOVERY.upper()),
                             ('source_reference', 'project ' + compact), ('logical_id', RECOVERY)]:
            c = v3()
            c['aliases']['ops-admin']['secrets']['CLOUD_TOKEN'][field] = value
            with self.subTest(field=field):
                refused(self, c, 'Owner-recovery')
        c = v3()
        c['aliases']['ops-admin']['secrets']['CLOUD_TOKEN']['consumers'].append(RECOVERY)
        refused(self, c, 'Owner-recovery')
        c = v3()
        c['aliases'][RECOVERY] = c['aliases'].pop('ops-admin')
        refused(self, c, 'Owner-recovery')
        c = v3()
        c['aliases']['ops-admin']['secrets']['CLOUD_TOKEN']['project_id'] = RECOVERY
        refused(self, c)
        c = v3()
        c['native_placements']['gateway-key']['purpose'] = 'recovery project ' + RECOVERY
        refused(self, c, 'Owner-recovery')

    def test_registered_workstation_key_paths_stay_owner_recovery_only(self):
        with patch.object(s, 'WORKSTATIONS', ('laptop-1', 'laptop-2', 'DESK2')):
            for name in ('LAPTOP-1', 'laptop-1', 'LAPTOP-2', 'laptop-2', 'DESK2', 'desk2'):
                with self.subTest(name=name), self.assertRaises(s.Refusal):
                    s.checked_placement_path('ssh-key', OWNER_HOME + '/.ssh/id_ed25519_' + name)
        with patch.object(s, 'WORKSTATIONS', ('DESK2',)), self.assertRaises(s.Refusal):
            s.checked_placement_path('ssh-key', OWNER_HOME + '/.ssh/id_ed25519_dev_laptop-1')

    def test_workstation_names_do_not_match_fixed_placement_directories(self):
        with patch.object(s, 'WORKSTATIONS', ('home', 'gh')):
            doc = v3()
            self.assertIs(s.checked_catalog(doc), doc)
            doc['native_placements']['gateway-key']['path'] = OWNER_HOME + '/.ssh/id_ed25519_home'
            refused(self, doc, 'Workstation key material')

    def test_placement_path_refusals(self):
        cases = [
            ('ssh-key', OWNER_HOME + '/.ssh/id_ed25519_dev_laptop-1', 'laptop-1'),
            ('ssh-key', OWNER_HOME + '/.ssh/id_ed25519_LAPTOP-1', 'laptop-1'),
            ('ssh-key', OWNER_HOME + '/.ssh/laptop-1/id_ed25519', 'laptop-1'),
            ('ssh-key', OWNER_HOME + '/.config/age/keys.txt', 'Age'),
            ('ssh-key', OWNER_HOME + '/.config/sops/age/keys.txt', 'Age'),
            ('ssh-key', OWNER_HOME + '/.ssh/id_ed25519.age', 'Age'),
            ('ssh-key', OWNER_HOME + '/.ssh/id_age_identity', 'Age'),
            ('ssh-key', OWNER_HOME + '/.ssh/owner-age-identity.txt', 'Age'),
            ('gh-hosts', '/etc/om/secrets/bootstrap.json', 'OS-managed'),
            ('gh-hosts', '/etc/om/secrets/catalog.json', 'OS-managed'),
            ('ssh-key', '/etc/om/hermes/deploy_key', 'OS-managed'),
            ('gh-hosts', '/etc/om/hermes/telegram.env', 'OS-managed'),
            ('gh-hosts', '/etc/om/telegram/bot-token', 'OS-managed'),
            ('gh-hosts', '/etc/om/telegram/client-token', 'OS-managed'),
            ('ssh-key', OWNER_HOME + '/.orca', 'Orca'),
            ('ssh-key', OWNER_HOME + '/.orca/server-key', 'Orca'),
            ('ssh-key', OWNER_HOME + '/.ssh/../.ssh/id_ed25519', 'Unsafe'),
            ('ssh-key', OWNER_HOME + '/./.ssh/id_ed25519', 'Unsafe'),
            ('ssh-key', OWNER_HOME + '//.ssh/id_ed25519', 'Unsafe'),
            ('ssh-key', OWNER_HOME + '/.ssh/id_ed25519/', 'Unsafe'),
            ('ssh-key', OWNER_HOME + '/.ssh/id ed25519', 'Unsafe'),
            ('ssh-key', OWNER_HOME + '/.ssh/id_ed25519\x00', 'Unsafe'),
            ('ssh-key', OWNER_HOME + '/.ssh/id_ed25519\n', 'Unsafe'),
            ('ssh-key', OWNER_HOME.lstrip('/') + '/.ssh/id_ed25519', 'absolute'),
            ('ssh-key', '~/.ssh/id_ed25519', 'absolute'),
            ('ssh-key', '/root/.ssh/id_ed25519', 'owner home'),
            ('ssh-key', '/home/om-hermes/.ssh/id_ed25519', 'owner home'),
            ('ssh-key', OWNER_HOME + 'x/.ssh/id_ed25519', 'owner home'),
            ('ssh-key', EDGE_PATH + '.pub', 'reviewed location'),
            ('ssh-key', OWNER_HOME + '/.ssh/authorized_keys', 'reviewed location'),
            ('ssh-key', OWNER_HOME + '/.ssh/sub/id_ed25519', 'reviewed location'),
            ('ssh-key', GH_PATH, 'reviewed location'),
            ('gh-hosts', EDGE_PATH, 'reviewed location'),
            ('gh-hosts', OWNER_HOME + '/.config/gh/config.yml', 'reviewed location'),
            ('gh-hosts', OWNER_HOME + '/.config/gh/hosts.yaml', 'reviewed location'),
        ]
        with patch.object(s, 'WORKSTATIONS', ('laptop-1', 'laptop-2')):
            for kind, path, message in cases:
                c = v3()
                entry = c['native_placements']['gateway-key' if kind == 'ssh-key' else 'github-native']
                entry['path'] = path
                with self.subTest(path=path):
                    refused(self, c, message)
        c = v3()
        c['native_placements']['gateway-key']['path'] = 7
        refused(self, c, 'absolute')

    def test_placement_field_refusals(self):
        cases = {
            'native_placements list': ('Invalid native placement catalog', lambda c: c.update(native_placements=[])),
            'unknown kind': ('Unknown native placement kind', lambda c: c['native_placements']['gateway-key'].update(kind='gpg-key')),
            'unknown key': ('Invalid native placement\\.', lambda c: c['native_placements']['gateway-key'].update(value='x')),
            'missing purpose': ('Invalid native placement\\.', lambda c: c['native_placements']['gateway-key'].pop('purpose')),
            'missing consumers': ('Invalid native placement\\.', lambda c: c['native_placements']['gateway-key'].pop('consumers')),
            'owner root': (f'{support.c.OWNER}-owned and NATIVE_NONEXPORTABLE', lambda c: c['native_placements']['gateway-key'].update(owner='root')),
            'class vaultable': (f'{support.c.OWNER}-owned and NATIVE_NONEXPORTABLE', lambda c: c['native_placements']['gateway-key'].update({'class': 'VAULTABLE_STATIC'})),
            'missing fingerprint': ('SHA256 fingerprint', lambda c: c['native_placements']['gateway-key'].pop('fingerprint')),
            'short fingerprint': ('SHA256 fingerprint', lambda c: c['native_placements']['gateway-key'].update(fingerprint='SHA256:short')),
            'md5 fingerprint': ('SHA256 fingerprint', lambda c: c['native_placements']['gateway-key'].update(fingerprint='MD5:' + 'ab:' * 15 + 'ab')),
            'fingerprint on gh-hosts': ('Only an ssh-key', lambda c: c['native_placements']['github-native'].update(fingerprint=FINGERPRINT)),
            'no executor consumer': ('must name the admin-executor', lambda c: c['native_placements']['gateway-key'].update(consumers=['owner-shell'])),
            'empty consumers': ('must name the admin-executor', lambda c: c['native_placements']['gateway-key'].update(consumers=[])),
            'duplicate consumers': ('Invalid native placement consumers', lambda c: c['native_placements']['gateway-key'].update(consumers=['admin-executor'] * 2)),
            # A misspelt retired list is an unknown key: refused (the retired one reads as absent, below).
            'unknown admitted_capability': ('Invalid native placement\\.', lambda c: c['native_placements']['gateway-key'].update(admitted_capability=['edge.health'])),
            'nul in purpose': ('Invalid native placement metadata', lambda c: c['native_placements']['gateway-key'].update(purpose='a\x00b')),
            'uppercase id': ('Invalid native placement\\.', lambda c: c['native_placements'].update(Edge=c['native_placements'].pop('gateway-key'))),
            'digit-first id': ('Invalid native placement\\.', lambda c: c['native_placements'].update({'1edge': c['native_placements'].pop('gateway-key')})),
            'long id': ('Invalid native placement\\.', lambda c: c['native_placements'].update({'e' * 49: c['native_placements'].pop('gateway-key')})),
            'slash id': ('Invalid native placement\\.', lambda c: c['native_placements'].update({'edge/key': c['native_placements'].pop('gateway-key')})),
            'id reuses alias': ('cannot reuse an alias name', lambda c: c['native_placements'].update(fixture=c['native_placements'].pop('gateway-key'))),
            'same file twice': ('same file', lambda c: c['native_placements'].update(
                other=dict(c['native_placements']['gateway-key'], fingerprint='SHA256:' + 'Other000' * 5 + 'xyz'))),
            'same key twice': ('same key', lambda c: c['native_placements'].update(
                other=dict(c['native_placements']['gateway-key'], path=EDGE_PATH + '_copy'))),
        }
        for name, (pattern, change) in cases.items():
            c = v3()
            change(c)
            with self.subTest(name):
                refused(self, c, pattern)


class Admission(unittest.TestCase):
    def test_admitted_credentials_are_returned_as_copies(self):
        c = v3()
        before = json.dumps(c, sort_keys=True)
        placement = s.admit(c, 'edge.health', 'gateway-key')
        self.assertEqual(placement, c['native_placements']['gateway-key'])
        placement['path'] = '/tmp/elsewhere'
        self.assertEqual(s.admit(c, 'github.pr.read', 'github-native')['path'], GH_PATH)
        secret = s.admit(c, 'cloud.dns.read', 'ops-admin/CLOUD_TOKEN')
        self.assertEqual(secret, c['aliases']['ops-admin']['secrets']['CLOUD_TOKEN'])
        self.assertEqual(json.dumps(c, sort_keys=True), before)

    def test_any_capability_is_admitted_to_a_credential_that_names_the_executor(self):
        # 4.0.0: which capability uses which credential is the capability table's audience,
        # not a per-credential list; admit checks owner, class, consumer and audience only.
        c = v3()
        for capability in ('edge.health', 'github.issue.write', 'github.pr.merge', 'dev.reboot', 'a'):
            for credential in ('gateway-key', 'github-native', 'ops-admin/CLOUD_TOKEN'):
                with self.subTest(capability=capability, credential=credential):
                    admitted = s.admit(c, capability, credential)
                    self.assertIn(s.ADMIN_CONSUMER, admitted['consumers'])

    def test_refusal_matrix(self):
        c = v3()
        for capability, credential in [
                ('edge.health', 'ops-admin/HELD_TOKEN'),      # unadmitted admin secret
                ('edge.health', 'fixture/FIXTURE'),           # coding alias
                ('edge.health', 'explicit/OTHER'),            # explicit coding alias
                ('edge.health', 'unknown'),
                ('edge.health', 'ops-admin'),
                ('edge.health', 'ops-admin/'),
                ('edge.health', 'ops-admin/UNKNOWN'),
                ('edge.health', 'unknown/CLOUD_TOKEN'),
                ('edge.health', 'gateway-key/x'),
                ('edge.health', 'native/gateway-key'),
                ('edge.health', ''),
                ('edge.health', None),
                ('Edge.Health', 'gateway-key'),                  # invalid capability id
                ('e' * 65, 'gateway-key'),
                ('edge health', 'ops-admin/CLOUD_TOKEN'),
                ('', 'gateway-key'),
                (None, 'gateway-key')]:
            with self.subTest(capability=capability, credential=credential), self.assertRaises(s.Refusal):
                s.admit(c, capability, credential)

    def test_held_classes_and_invalid_catalogs_refuse(self):
        for klass in ('HISTORICAL_EXPOSURE', 'RETIRED', 'NATIVE_NONEXPORTABLE'):
            c = v3()
            c['aliases']['ops-admin']['secrets']['CLOUD_TOKEN']['class'] = klass
            with self.subTest(klass=klass), self.assertRaises(s.Refusal):
                s.admit(c, 'edge.health', 'ops-admin/CLOUD_TOKEN')
        for catalog in (None, [], {'schema_version': 3}, dict(v3(), aliases=[])):
            with self.subTest(catalog=type(catalog).__name__), self.assertRaises(s.Refusal):
                s.admit(catalog, 'edge.health', 'gateway-key')
        broken = v3()
        broken['aliases']['fixture']['secrets']['FIXTURE']['domain'] = ['unhashable']
        with self.assertRaises(s.Refusal):
            s.admit(broken, 'edge.health', 'gateway-key')

    def test_admit_rechecks_placements_even_past_validation(self):
        # Defence in depth: with validation bypassed, admit's own checks still refuse.
        for field, value in [('class', 'VAULTABLE_STATIC'), ('owner', 'root'), ('consumers', ['owner-shell'])]:
            c = v3()
            c['native_placements']['gateway-key'][field] = value
            with self.subTest(field=field), patch.object(s, 'checked_catalog', side_effect=lambda raw: raw), \
                    self.assertRaises(s.Refusal):
                s.admit(c, 'edge.health', 'gateway-key')
        c = v3()
        c['aliases']['ops-admin']['secrets']['CLOUD_TOKEN']['consumers'] = ['orca']
        with patch.object(s, 'checked_catalog', side_effect=lambda raw: raw), self.assertRaises(s.Refusal):
            s.admit(c, 'edge.health', 'ops-admin/CLOUD_TOKEN')

    def test_admit_is_pure(self):
        trap = Mock(side_effect=AssertionError('admit performed IO'))
        with patch.object(builtins, 'open', trap), patch.object(s.os, 'open', trap), \
                patch.object(s, 'protected_json', trap), patch.object(s, 'Client', trap), \
                patch.object(s, 'broker_values', trap), patch.object(s.socket, 'socket', trap):
            self.assertEqual(s.admit(v3(), 'edge.health', 'gateway-key')['kind'], 'ssh-key')
            self.assertEqual(s.admit(v3(), 'edge.health', 'ops-admin/CLOUD_TOKEN')['key'], 'CLOUD_TOKEN')
        trap.assert_not_called()

    def test_native_placements_are_never_eligible_values(self):
        for entry in v3()['native_placements'].values():
            with self.assertRaises(s.Refusal):
                s.eligible(entry)


CODING_MODES = ('ORCA TRUSTED OWNER','ORCA CONFINED — ACTIVATION PENDING', 'CE CODING SANDBOX')


class BrokerAudience(unittest.TestCase):
    def config_only(self, catalog):
        def read(path, private=False):
            self.assertEqual((path, private), (s.CONFIG, False), 'only the metadata catalog may be read')
            return catalog
        return read

    def test_admin_aliases_are_refused_to_coding_contexts_before_authentication(self):
        for mode in CODING_MODES:
            for request in [{'operation': 'runtime', 'alias': 'ops-admin'},
                            {'operation': 'get', 'alias': 'ops-admin', 'name': 'CLOUD_TOKEN'}]:
                with self.subTest(mode=mode, op=request['operation']), \
                        patch.object(s, 'protected_json', side_effect=self.config_only(v3())), \
                        patch.object(s, 'Client') as client:
                    with self.assertRaises(s.Refusal):
                        b.handle(request, Mock(initial={'mode': mode}))
                    client.assert_not_called()

    def test_owner_and_owner_agent_reach_both_audiences(self):
        # The owner's login shell and OM Hermes's owner executor (NNP 0) are served alike.
        for mode in (b.OWNER_MODE, b.OWNER_AGENT_MODE):
            for request, values in [
                    ({'operation': 'get', 'alias': 'ops-admin', 'name': 'CLOUD_TOKEN'}, {'value': 'synthetic-admin'}),
                    ({'operation': 'get', 'alias': 'fixture', 'name': 'FIXTURE'}, {'value': 'synthetic-admin'}),
                    ({'operation': 'runtime', 'alias': 'fixture'}, {'APP_VALUE': 'synthetic-admin'})]:
                with self.subTest(mode=mode, request=request), \
                        patch.object(s, 'protected_json', side_effect=self.config_only(v3())), \
                        patch.object(s, 'Client') as client:
                    client.return_value.fetch.return_value = 'synthetic-admin'
                    self.assertEqual(b.handle(request, Mock(initial={'mode': mode})), {'ok': True, 'values': values})
                    self.assertEqual(client.return_value.fetch.call_count, 1)

    def test_owner_contexts_still_refuse_held_admin_bindings_and_absent_runtime_before_authentication(self):
        for mode in (b.OWNER_MODE, b.OWNER_AGENT_MODE):
            for request in [{'operation': 'get', 'alias': 'ops-admin', 'name': 'HELD_TOKEN'},
                            {'operation': 'get', 'alias': 'ops-admin', 'name': 'UNKNOWN'},
                            {'operation': 'runtime', 'alias': 'ops-admin'}]:   # an admin alias has no runtime map
                with self.subTest(mode=mode, request=request), \
                        patch.object(s, 'protected_json', side_effect=self.config_only(v3())), \
                        patch.object(s, 'Client') as client:
                    with self.assertRaises(s.Refusal):
                        b.handle(request, Mock(initial={'mode': mode}))
                    client.assert_not_called()

    def test_audience_check_itself_refuses_admin_aliases_to_coding_contexts(self):
        # Validation refuses an admin runtime map; resolve must refuse coding contexts on its own as well.
        c = v3()
        c['aliases']['ops-admin']['runtime'] = {'CLOUD_TOKEN': 'CLOUD_TOKEN'}
        for mode in CODING_MODES:
            with self.subTest(mode=mode), self.assertRaisesRegex(s.Refusal, 'Admin-audience'):
                b.resolve({'operation': 'runtime', 'alias': 'ops-admin'}, c, mode)
        for mode in CODING_MODES:
            with self.subTest(mode=mode, op='get'), self.assertRaisesRegex(s.Refusal, 'Admin-audience'):
                b.resolve({'operation': 'get', 'alias': 'ops-admin', 'name': 'CLOUD_TOKEN'}, c, mode)
        for mode in (b.OWNER_MODE, b.OWNER_AGENT_MODE):
            with self.subTest(mode=mode):
                targets = b.resolve({'operation': 'get', 'alias': 'ops-admin', 'name': 'CLOUD_TOKEN'}, c, mode)
                self.assertEqual(targets, {'value': c['aliases']['ops-admin']['secrets']['CLOUD_TOKEN']})

    def test_native_placements_are_not_addressable(self):
        for mode in sorted(b.RUNTIME_MODES):
            for request in [{'operation': 'runtime', 'alias': 'gateway-key'},
                            {'operation': 'runtime', 'alias': 'native'},
                            {'operation': 'get', 'alias': 'native', 'name': 'gateway-key'},
                            {'operation': 'get', 'alias': 'github-native', 'name': 'github-native'},
                            {'operation': 'admit', 'alias': 'ops-admin', 'name': 'gateway-key'}]:
                with self.subTest(mode=mode, request=request), \
                        patch.object(s, 'protected_json', side_effect=self.config_only(v3())), \
                        patch.object(s, 'Client') as client:
                    with self.assertRaises(s.Refusal):
                        b.handle(request, Mock(initial={'mode': mode}))
                    client.assert_not_called()

    def test_coding_runtime_is_unaffected_by_admin_entries(self):
        with patch.object(s, 'protected_json', side_effect=self.config_only(v3())), patch.object(s, 'Client') as client:
            client.return_value.fetch.return_value = 'synthetic-app'
            result = b.handle({'operation': 'runtime', 'alias': 'fixture'}, Mock(initial={'mode': 'CE CODING SANDBOX'}))
            self.assertEqual(result, {'ok': True, 'values': {'APP_VALUE': 'synthetic-app'}})

    def test_operations_modes_and_audiences_are_exactly_reviewed(self):
        # Adding an operation, a served mode or an audience must be a deliberate change here. Since PES #149 the
        # broker's own table holds the catalog aliases only; the pm.* operations are om_pm_api.OPERATIONS, served by
        # principal (tests/test_pm_store.py pins every operation for every principal).
        import om_pm_api as api
        self.assertEqual(set(b.OPERATIONS), {'get', 'runtime'})
        readers = {'owner', 'owner_ui', 'controller', 'hermes', 'admin_agent', 'orca_agent', 'coding_worker'}
        writers = readers - {'controller'}
        self.assertEqual({op: set(spec[2]) for op, spec in api.OPERATIONS.items()}, {
            'pm.tree': readers, 'pm.accounts': readers, 'pm.search': readers, 'pm.status': readers,
            'pm.audit': readers, 'pm.removed': readers, 'pm.proposal': readers, 'pm.resolve': readers,
            'pm.get': writers, 'pm.write': writers, 'pm.import': writers, 'pm.sync': writers,
            'pm.fill': {'controller', 'owner_ui'}, 'pm.totp': {'controller'}, 'pm.login_result': {'controller'},
            'pm.propose': {'hermes', 'admin_agent', 'orca_agent', 'coding_worker'}, 'pm.confirm': {'relay', 'owner_ui'},
            'pm.purge': writers,                                 # #289: every writer may purge
            'pm.cert': writers | {'controller'}, 'pm.cert_check': {'controller', 'owner_ui'},
            'pm.cert_window': {'controller', 'owner_ui'}})
        self.assertEqual(b.SERVED_MODES, {*b.RUNTIME_MODES, 'CE BROWSER CONTROLLER', 'NEIGHBOUR CONTROLLER'})
        self.assertEqual(b.OWNER_AGENT_MODE, om_context.classify('0::/om.slice/om-workloads.slice/om-admin-fixture.service', 0, 1000))
        self.assertEqual(b.OWNER_MODES, {b.OWNER_MODE, b.OWNER_AGENT_MODE})
        self.assertEqual(set(s.OWNER_MODES), set(b.OWNER_MODES))   # the shell guard and the broker agree
        self.assertEqual(b.OPERATIONS['get']['modes'], b.RUNTIME_MODES)
        self.assertEqual(b.OPERATIONS['runtime']['modes'], b.RUNTIME_MODES)
        self.assertEqual(b.RUNTIME_MODES, {b.OWNER_MODE, b.OWNER_AGENT_MODE, *CODING_MODES})
        for mode in b.OWNER_MODES:
            self.assertEqual(b.audiences(mode), {s.CODING, s.ADMIN})
        for mode in CODING_MODES + ('OM Hermes CHAT', 'UNCLASSIFIED SESSION', None):
            self.assertEqual(b.audiences(mode), {s.CODING})

    def test_agents_are_served_password_manager_values_and_writes_but_never_a_direct_default_change(self):
        # OD4 and OD5 replace REL-7: Hermes's root steps, CE ADMIN AGENT contexts (Hermes's owner.exec), Orca and coding
        # workers read values and write; a Default change is only proposed, and the owner confirms it (OD14). The
        # contexts the PES still refuses get nothing: the om-hermes account and its units, the browser and its native
        # host, typed executor steps, other root, isolation mismatches, unclassified contexts, and a served unit name
        # in the wrong cgroup place.
        import tempfile
        import pathlib
        import om_password_manager as pm
        import om_pm_api as api
        from test_pm_store import CONTEXTS, PW1, PW2, REFUSED, Peer, new_account, peer
        account = new_account(passwords=(PW1, PW2))
        other = account['history'][1]['id']
        with tempfile.TemporaryDirectory() as state:
            os.chmod(state, 0o700)
            with patch.object(pm, 'STATE', pathlib.Path(state)):
                store = pm.store()
                with store.writing(create=True) as tx:
                    tx.partition('prod')['accounts'][account['id']] = account
                    tx.commit()
                catalog = v3()
                catalog['schema_version'] = 4
                catalog['password_manager'] = {'project_id': '00000000-0000-0000-0000-0000000000a7',
                                               'environments': ['prod']}

                def call(p, request):
                    with patch.object(s, 'protected_json', return_value=catalog):
                        return b.handle({'alias': 'password-manager', 'account': account['id'], **request}, p, [])
                for principal in ('hermes', 'admin_agent', 'orca_agent', 'coding_worker'):
                    with self.subTest(principal=principal):
                        got = call(peer(principal), {'operation': 'pm.get', 'field': 'PASSWORD'})['result']
                        self.assertEqual(got['value'], PW1)
                        written = call(peer(principal), {'operation': 'pm.write', 'action': 'meta',
                                                         'changes': {'label': principal}})['result']
                        self.assertTrue(written['changed'])
                        for request in ({'operation': 'pm.write', 'action': 'set_default', 'entry': other},
                                        {'operation': 'pm.write', 'action': 'set', 'field': 'PASSWORD',
                                         'value_b64': api.to_b64(PW2)}):
                            with self.assertRaises(s.Coded) as caught:
                                call(peer(principal), request)
                            self.assertEqual(caught.exception.code, 'confirmation_required')
                self.assertEqual(store.body()['partitions']['prod']['accounts'][account['id']]['default'],
                                 account['default'])
                for name, (cgroup, uid, nnp) in REFUSED.items():
                    with self.subTest(context=name):
                        try:
                            p = Peer(cgroup, uid, nnp)
                        except (s.Refusal, KeyError):
                            continue
                        with patch.object(s, 'protected_json') as config, self.assertRaises(s.Coded) as caught:
                            b.handle({'operation': 'pm.get', 'alias': 'password-manager', 'account': account['id'],
                                      'field': 'PASSWORD'}, p, [])
                        self.assertEqual(caught.exception.code, 'refused')
                        config.assert_not_called()
        self.assertEqual(set(CONTEXTS) - set(api.OPERATIONS['pm.get'][2]), {'controller', 'relay'})
        self.assertEqual(b.OPERATIONS['get']['modes'], b.RUNTIME_MODES)   # #289 ordinary reads

    def test_typed_root_steps_reach_the_password_manager_only_through_the_broker(self):
        # PES #149 (contract section 7): Hermes's typed rows are clients of the root secrets broker, which classifies
        # them as principal hermes. None of them opens om_password_manager's vault, lock or journal, or the catalog's
        # Password Manager binding: every request goes through om_pm_api.call, labelled with its operation.
        import contextlib
        import om_admin_fam_owner as fam
        import om_password_manager as pm
        import om_pm_api
        from test_password_manager import DEMO
        boom = AssertionError('the Password Manager was reached without the broker')
        asked = []

        def broker(request, exchange=None):
            asked.append(dict(request))
            if request['operation'] == 'pm.get':
                return {'value': 'synthetic-root-step', 'account_id': '11111111-1111-4111-8111-111111111111',
                        'field': 'PASSWORD', 'entry': 'e1111111111111111', 'default': True}
            if request['operation'] == 'pm.tree':
                return {'accounts': [{'id': '11111111-1111-4111-8111-111111111111', 'path': DEMO}], 'complete': True}
            return {'action': request['action'], 'account': DEMO, 'revision': 2, 'verified': True}
        step = {'op': 'op-0123456789ab', 'n': 1}
        with contextlib.ExitStack() as stack:
            for name in ('Vault', 'Journal', 'write', 'discover', 'read_field'):
                if hasattr(pm, name):
                    stack.enter_context(patch.object(pm, name, side_effect=boom))
            stack.enter_context(patch.object(s, 'Client', side_effect=boom))
            stack.enter_context(patch.object(s, 'protected_json', side_effect=boom))
            stack.enter_context(patch.object(om_pm_api, 'call', side_effect=broker))
            value = fam.pm_value(dict(step, capability='secrets.pm.value',
                                      args={'alias': 'password-manager', 'account': DEMO, 'field': 'PASSWORD'}))
            self.assertEqual(value['ephemeral'], {'value': 'synthetic-root-step'})
            self.assertEqual(fam.pm_tree(dict(step, capability='secrets.pm.tree', args={}))['native']['accounts'], 1)
            edited = fam.pm_account(dict(step, capability='secrets.pm.account.edit',
                                         args={'alias': 'password-manager', 'account': DEMO, 'username': 'user2'}))
            self.assertTrue(edited['native']['verified'])
            fam.reveal(dict(step, capability='secrets.reveal',
                            args={'alias': 'password-manager', 'name': 'EXAMPLE_DEMO_PASSWORD'}),
                       control=lambda req, fds=(): {'ok': True, 'message_id': 7, 'exact': True})
        self.assertEqual([r['operation'] for r in asked], ['pm.get', 'pm.tree', 'pm.write', 'pm.get'])
        self.assertEqual({r['label'] for r in asked}, {'op-0123456789ab'})
        self.assertNotIn('synthetic-root-step', json.dumps(edited) + json.dumps(value['native']))


class ControllerInstanceAdmission(unittest.TestCase):
    """Synthetic /proc and broker calls only: a controller never borrows the other instance's identity."""

    @staticmethod
    def cgroup(instance):
        return '0::/om.slice/' + instance.slice + '/' + instance.unit('-controller')

    def test_each_controller_is_admitted_only_under_its_own_anchored_label(self):
        from test_pm_store import Peer
        for instance in instances.INSTANCES.values():
            cgroup = self.cgroup(instance)
            for suffix in ('', '/fixture-child'):
                with self.subTest(instance=instance.name, suffix=suffix):
                    peer = Peer(cgroup + suffix, 1000, 1)
                    self.assertEqual(peer.initial['mode'], instance.controller_context)
                    for on_behalf, expected in (('orca_agent', api.CONTROLLER), ('owner_ui', api.OWNER_UI)):
                        self.assertEqual(b.admit_pm({'operation': 'pm.fill', 'alias': 'password-manager',
                            'account': 'synthetic-account', 'field': 'PASSWORD', 'origin': 'https://example.test',
                            'on_behalf': on_behalf}, peer), expected)
            for wrong in ('0::/system.slice/' + instance.unit('-controller'),
                          '0::/om.slice/' + instance.slice + '/' + instance.unit(),
                          cgroup.replace('/om.slice/', '/om.slice/fixture.service/')):
                with self.subTest(instance=instance.name, wrong=wrong), self.assertRaises(s.Refusal):
                    Peer(wrong, 1000, 1)
            with self.subTest(instance=instance.name, nnp=0), self.assertRaises(s.Refusal):
                Peer(cgroup, 1000, 0)
            for other in instances.INSTANCES.values():
                if other == instance:
                    continue
                spoofed = Mock(initial={'mode': instance.controller_context, 'cgroup': self.cgroup(other)}, kind=b.BROKER)
                with self.subTest(label=instance.name, anchor=other.name), self.assertRaises(s.Coded) as caught:
                    b.admit_pm({'operation': 'pm.accounts'}, spoofed)
                self.assertEqual(caught.exception.code, 'refused')

    def test_controller_window_states_refuse_before_catalog_store_or_authentication(self):
        from test_pm_store import Peer
        for instance in instances.INSTANCES.values():
            peer = Peer(self.cgroup(instance), 1000, 1)
            for state in ('reset', 'prepare', 'open', 'close'):
                for on_behalf in ('controller', 'owner_ui'):
                    request = {'operation': 'pm.cert_window', 'state': state, 'on_behalf': on_behalf}
                    with self.subTest(instance=instance.name, state=state, on_behalf=on_behalf), \
                            patch.object(s, 'protected_json') as catalog, patch.object(s, 'Client') as client, \
                            patch.object(b.pm, 'serve') as serve, patch.object(b.pm, 'audit_refusal') as audit:
                        if instance.cert_window:
                            self.assertEqual(b.admit_pm(request, peer), on_behalf)
                        else:
                            with self.assertRaises(s.Coded) as caught:
                                b.handle(request, peer)
                            self.assertEqual(caught.exception.code, 'refused')
                            self.assertEqual(audit.call_args.args[1]['instance'], instance.name)
                        catalog.assert_not_called()
                        client.assert_not_called()
                        serve.assert_not_called()

    def test_instance_audit_context_comes_from_kernel_facts_and_cannot_be_selected_by_a_request(self):
        from test_pm_store import Peer
        for instance in instances.INSTANCES.values():
            peer = Peer(self.cgroup(instance), 1000, 1)
            with self.subTest(instance=instance.name), patch.object(s, 'protected_json', return_value=v3()), \
                    patch.object(b.pm, 'serve', return_value={}) as serve, patch.object(b.pm, 'audit_refusal') as audit:
                b.handle({'operation': 'pm.accounts', 'alias': 'password-manager'}, peer)
                context = serve.call_args.args[2]
                self.assertEqual((context['instance'], context['mode'], context['unit']),
                                 (instance.name, instance.controller_context, instance.unit('-controller')))
                with self.assertRaises(s.Coded):
                    b.handle({'operation': 'pm.accounts', 'alias': 'password-manager', 'instance': 'main'}, peer)
                self.assertEqual(audit.call_args.args[1]['instance'], instance.name)
                self.assertEqual(serve.call_count, 1, 'a request field cannot choose a controller instance')
                for op in ('get', 'runtime'):
                    with patch.object(s, 'protected_json') as catalog, self.assertRaises(s.Refusal):
                        b.handle({'operation': op, 'alias': 'fixture'}, peer)
                    catalog.assert_not_called()

    def test_persisted_refusals_identify_each_instance_in_existing_mode_and_unit_fields(self):
        import pathlib
        import tempfile
        from test_pm_store import Peer
        with tempfile.TemporaryDirectory() as state, patch.object(b.pm, 'STATE', pathlib.Path(state)), \
                patch.object(s, 'protected_json') as catalog:
            for instance in instances.INSTANCES.values():
                peer = Peer(self.cgroup(instance), 1000, 1)
                with self.assertRaises(s.Coded):
                    b.handle({'operation': 'pm.accounts', 'alias': 'password-manager', 'instance': 'main'}, peer)
            rows = b.pm.store().audit_entries()
            self.assertEqual({(row['mode'], row['unit']) for row in rows},
                             {(i.controller_context, i.unit('-controller')) for i in instances.INSTANCES.values()})
            self.assertTrue(all(row['outcome'] == 'refused' for row in rows))
            catalog.assert_not_called()


class MetadataCommands(unittest.TestCase):
    def run_verb(self, verb, *args):
        with patch.object(s, 'protected_json', return_value=v3()), patch.object(s, 'Client') as client, \
                patch.object(s, 'broker_values', return_value={'value': SENTINEL}) as broker, \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            client.return_value.fetch.return_value = SENTINEL
            self.assertEqual(s.execute(verb, *args), 0)
            client.assert_not_called()
            broker.assert_not_called()
        text = out.getvalue()
        self.assertNotIn(SENTINEL, text)
        self.assertNotRegex(text, r'"(?:value|values|secretValue|token)"\s*:')
        return json.loads(text)

    def test_status_counts_admin_aliases_and_placements(self):
        out = self.run_verb('status')
        self.assertEqual(out['schema_version'], 3)
        self.assertEqual(out['admin_aliases'], ['ops-admin'])
        self.assertEqual(out['native_placements'], 2)
        self.assertEqual(out['native_placement_kinds'], {'gh-hosts': 1, 'ssh-key': 1})
        self.assertEqual((out['connection'], out['authentication']), ('NOT_TESTED', 'NOT_TESTED'))
        self.assertNotIn('native', out['aliases'])

    def test_list_and_info_show_admin_metadata(self):
        rows = self.run_verb('list', 'ops-admin')
        self.assertEqual([r['name'] for r in rows], ['CLOUD_TOKEN', 'HELD_TOKEN'])
        for row in rows:
            self.assertEqual((row['audience'], row['consumers']), ('admin', ['admin-executor']))
            self.assertNotIn('capabilities', row)
        info = self.run_verb('info', 'ops-admin', 'CLOUD_TOKEN')
        self.assertEqual((info['audience'], info['key']), ('admin', 'CLOUD_TOKEN'))
        self.assertNotIn('capabilities', info)
        self.assertNotIn('audience', self.run_verb('info', 'fixture', 'FIXTURE'))

    def test_list_and_info_native_show_placement_metadata(self):
        rows = self.run_verb('list', 'native')
        self.assertEqual([r['name'] for r in rows], ['gateway-key', 'github-native'])
        self.assertEqual(rows[0], {'name': 'gateway-key', 'kind': 'ssh-key', 'class': 'NATIVE_NONEXPORTABLE',
                                   'audience': 'admin', 'consumers': ['admin-executor']})
        info = self.run_verb('info', 'native', 'gateway-key')
        self.assertEqual(info, dict(v3()['native_placements']['gateway-key'], audience='admin'))
        with patch.object(s, 'protected_json', return_value=v3()), patch('sys.stdout', new_callable=io.StringIO), \
                self.assertRaises(s.Refusal):
            s.execute('info', 'native', 'unknown')

    def test_get_and_run_refuse_native_placements_held_admin_bindings_and_admin_run(self):
        for verb, args, kwargs in [('get', ('ops-admin', 'HELD_TOKEN'), {}),
                                   ('get', ('ops-admin', 'UNKNOWN'), {}),
                                   ('get', ('native', 'gateway-key'), {}),
                                   ('get', ('native', 'github-native'), {}),
                                   ('run', ('ops-admin',), {'command': ['/usr/bin/true']}),
                                   ('run', ('native',), {'command': ['/usr/bin/true']}),
                                   ('run', ('gateway-key',), {'command': ['/usr/bin/true']})]:
            with self.subTest(verb=verb, args=args), patch.object(s, 'owner_shell'), \
                    patch.object(s, 'protected_json', return_value=v3()), patch.object(s, 'Client') as client, \
                    patch.object(s, 'broker_values') as broker, patch.object(s.os, 'execvpe') as launch, \
                    patch.object(s.resource, 'setrlimit'), patch.dict(os.environ, {}, clear=True), \
                    patch('sys.stdout', new_callable=io.StringIO) as out:
                with self.assertRaises(s.Refusal):
                    s.execute(verb, *args, **kwargs)
                client.assert_not_called(); broker.assert_not_called(); launch.assert_not_called()
                self.assertEqual(out.getvalue(), '')

    def test_owner_get_of_an_admin_binding_goes_through_the_owner_guard_and_the_broker(self):
        # 4.0.0: an owner context may read an admin binding; the broker re-checks the peer's mode.
        out = Mock()
        out.buffer = io.BytesIO()
        with patch.object(s, 'owner_shell') as guard, patch.object(s, 'protected_json', return_value=v3()), \
                patch.object(s, 'Client') as client, patch.object(s.resource, 'setrlimit'), \
                patch.object(s, 'broker_values', return_value={'value': SENTINEL}) as broker, patch('sys.stdout', out):
            self.assertEqual(s.execute('get', 'ops-admin', 'CLOUD_TOKEN'), 0)
            guard.assert_called_once_with(coding=True)
            broker.assert_called_once_with('get', 'ops-admin', {'value'}, 'CLOUD_TOKEN')
            client.assert_not_called()
        self.assertEqual(out.buffer.getvalue(), SENTINEL.encode())
        # Without an owner context nothing is read or requested.
        with patch.object(s, 'owner_shell', side_effect=s.Refusal('restricted')), \
                patch.object(s, 'protected_json') as read, patch.object(s, 'broker_values') as broker:
            with self.assertRaises(s.Refusal):
                s.execute('get', 'ops-admin', 'CLOUD_TOKEN')
            read.assert_not_called(); broker.assert_not_called()

    def test_cli_entry_refuses_without_diagnostics(self):
        with patch.object(s, 'require_host'), patch.object(s, 'owner_shell'), \
                patch.object(s, 'protected_json', return_value=v3()), patch.object(s, 'broker_values') as broker, \
                patch('sys.stderr', new_callable=io.StringIO) as err, patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(s.main(['get', 'native', 'gateway-key']), 3)
            self.assertEqual(s.main(['get', 'ops-admin', 'HELD_TOKEN']), 3)
            self.assertEqual(s.main(['run', 'ops-admin', '--', '/usr/bin/true']), 3)
            broker.assert_not_called()
            self.assertNotIn(OWNER_HOME, err.getvalue())


if __name__ == '__main__':
    unittest.main()
