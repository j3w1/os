"""Issue #289: synthetic private reads and destructive access; never a live vault or browser."""
import support
import base64
import copy
import io
import json
import unittest
from unittest.mock import Mock, patch

import om_admin_fam_owner as fam
import om_pm_api as api
import om_secrets as secrets
import om_secrets_broker as broker
import om_vault_api as vault_api
import test_pm_store as pm_tests
import test_vault as vault_tests
import test_telegram_relay as telegram_tests
import test_pm_cli as cli_tests


def synthetic_keys():
    """Recognizable private formats, assembled at runtime; no key material is stored in source."""
    armour = '-----' + 'BEGIN OPENSSH ' + 'PRIVATE ' + 'KEY-----\nsynthetic\n'
    putty = 'PuTTY-' + 'User-Key-File-3: ssh-ed25519\nsynthetic'
    binary = b'openssh-' + b'key-v1\x00synthetic'
    age = 'AGE-' + 'SECRET-' + 'KEY-1SYNTHETIC'
    age_file = '# created: synthetic-time\n# public key: synthetic-public\n' + age + '\n'
    encoded_age = base64.b64encode(age_file.encode()).decode()
    ssh2 = '---- ' + 'BEGIN SSH2 ENCRYPTED ' + 'PRIVATE ' + 'KEY ----\nsynthetic'
    return [armour, age, putty, base64.b64encode(armour.encode()).decode(),
            'synthetic preface ' * 100 + armour,
            base64.b64encode(binary).decode(), base64.b64encode(putty.encode()).decode(),
            age_file, encoded_age, '"' + encoded_age + '"', "'" + encoded_age + "'",
            base64.b64encode(('# synthetic header\n' * 100 + age_file).encode()).decode(),
            'label: ' + encoded_age, 'KEY=' + encoded_age, '\ufeff' + encoded_age,
            '\ufeff "label: \ufeff' + encoded_age + '"', ssh2, base64.b64encode(ssh2.encode()).decode(),
            'synthetic preface ' + age.swapcase(), 'synthetic preface ' + 'private ' + 'key']


def nested_synthetic_keys():
    """Only fragment-built markers; exercise all base64/hex combinations through three layers."""
    values = synthetic_keys()[:3] + ['openssh-' + 'key-v1\x00synthetic']
    result = []
    for _ in range(3):
        values = [encoded for value in values for encoded in (
            base64.b64encode(value.encode()).decode(), value.encode().hex())]
        result.extend(values)
    return result


class PrivateKeyEncodings(unittest.TestCase):
    def test_three_nested_layers_refuse_all_existing_containment_markers(self):
        for index, value in enumerate(nested_synthetic_keys()):
            with self.subTest(form=index):
                self.assertTrue(secrets.private_key_value(value))

    def test_hex_accepts_prefix_spaces_case_and_existing_wrappers(self):
        value = ('header ' * 200 + 'private ' + 'key trailer').encode().hex()
        for encoded in (value, value.upper(), '0x' + value, '0X' + value.upper(),
                        ' '.join(value[i:i + 2] for i in range(0, len(value), 2))):
            for wrapper in ('{}', '\ufeff "{}" ', "'KEY= {}'", 'label: {}'):
                with self.subTest(form=(encoded[:2], wrapper)):
                    self.assertTrue(secrets.private_key_value(wrapper.format(encoded)))

    def test_each_decoded_layer_normalizes_labels_quotes_bom_and_urlsafe_base64(self):
        value = 'prefix ' + 'AGE-' + 'SECRET-' + 'KEY-1SYNTHETIC'
        for _ in range(3):
            value = '\ufeff "KEY= ' + base64.urlsafe_b64encode(value.encode()).decode().rstrip('=') + '" '
            self.assertTrue(secrets.private_key_value(value))

    def test_decode_work_is_bounded_and_ordinary_or_malformed_text_stays_ordinary(self):
        for value in ('', 'ordinary text', 'hello'.encode().hex(), '0x123', '0xzz', '12345',
                      'c3ludGhldGlj', 'not@base64', 'label: ordinary text'):
            with self.subTest(value=value):
                self.assertFalse(secrets.private_key_value(value))
        value = 'private ' + 'key'
        for _ in range(20):
            value = base64.b64encode(value.encode()).decode().rstrip('=')
        with patch.object(secrets.base64, 'b64decode', wraps=base64.b64decode) as decode:
            secrets.private_key_value(value)
        self.assertLessEqual(decode.call_count, 84)  # At most four branches per pass, three passes.
        self.assertEqual(decode.call_count, 3)  # This unlabelled chain takes exactly one decode per layer.


class NestedOrdinaryAccess(vault_tests.VaultCase):
    def test_nested_values_notes_and_tags_never_leave_any_ordinary_field(self):
        for who in sorted(api.AGENTS):
            self.context['principal'] = who
            for index, value in enumerate(nested_synthetic_keys()):
                self.client.put(self.project)
                row = self.client.db[(self.project, 'dev', '/', 'FIXTURE')]
                for field, slot in (('VALUE', 'secretValue'), ('NOTE', 'secretComment'), ('TAGS', 'tags')):
                    old = row[slot]
                    row[slot] = [{'id': 'fixture-tag', 'name': value}] if field == 'TAGS' else value
                    with self.subTest(principal=who, form=index, field=field):
                        self.error('excluded', 'get', target=vault_tests.TARGET, field=field)
                    row[slot] = old
        self.assertFalse(list(self.state.iterdir()))

    def test_github_pat_names_refuse_before_auth_on_exact_reference_and_alias_reads(self):
        from dataclasses import replace
        from om_auth_registry import PROVIDERS
        providers = tuple(replace(p, credential_env=(*p.credential_env, 'SYNTHETIC_GITHUB_CREDENTIAL'))
                          if p.id == 'github' else p for p in PROVIDERS)
        names = ('PAT', 'pat', 'GITHUB_TOKEN', 'GH_TOKEN', 'GITHUB_PAT', 'github.pat',
                 'GITHUB_DEPLOY_PAT', 'SYNTHETIC_GITHUB_CREDENTIAL')
        with patch('om_auth_registry.PROVIDERS', providers):
            for who in sorted(api.AGENTS):
                self.context['principal'] = who
                for key in names:
                    self.c['aliases']['fixture']['secrets']['FIXTURE']['key'] = key
                    target = vault_api.DOMAINS[0] + ':dev:/' + key
                    for form in ({'target': target}, {'target_ref': vault_api.target_ref(target)},
                                 {'alias': 'fixture', 'name': 'FIXTURE'}):
                        for field in ('VALUE', 'NOTE', 'TAGS'):
                            with self.subTest(principal=who, key=key, form=list(form), field=field):
                                self.error('excluded', 'get', field=field, **form)
                            self.factory.assert_not_called()


class NestedAliasAccess(pm_tests.StoreCase):
    def test_nested_alias_values_refuse_for_coding_readers_and_keep_owner_authority(self):
        c = vault_tests.catalog()
        request = {'operation': 'get', 'alias': 'fixture', 'name': 'FIXTURE'}
        for who in ('orca_agent', 'coding_worker'):
            for index, value in enumerate(nested_synthetic_keys()):
                with self.subTest(principal=who, form=index), \
                        patch.object(secrets, 'protected_json', return_value=c), patch.object(secrets, 'Client') as client:
                    client.return_value.fetch.return_value = value
                    with self.assertRaises(secrets.Refusal):
                        broker.handle(request, pm_tests.peer(who))
                    self.assertEqual(broker.handle(request, pm_tests.peer('owner'))['values']['value'], value)

    def test_pat_alias_names_refuse_before_fetch_and_keep_owner_authority(self):
        for key in ('PAT', 'GITHUB_PAT', 'GH_TOKEN', 'GITHUB_TOKEN'):
            c = vault_tests.catalog()
            c['aliases']['fixture']['secrets']['FIXTURE']['key'] = key
            for who in ('orca_agent', 'coding_worker'):
                with self.subTest(principal=who, key=key), \
                        patch.object(secrets, 'protected_json', return_value=c), patch.object(secrets, 'Client') as client:
                    request = {'operation': 'get', 'alias': 'fixture', 'name': 'FIXTURE'}
                    with self.assertRaises(secrets.Refusal):
                        broker.handle(request, pm_tests.peer(who))
                    client.assert_not_called()
                    client.return_value.fetch.return_value = vault_tests.VALUE
                    self.assertEqual(broker.handle(request, pm_tests.peer('owner'))['values']['value'], vault_tests.VALUE)


class OrdinaryAccess(vault_tests.VaultCase):
    def test_public_cli_consumes_exact_targets_references_and_alias_metadata_privately(self):
        self.client.put(self.project)
        def request(fields):
            with patch.object(secrets, 'protected_json', return_value=self.c), \
                    patch.object(secrets, 'Client', return_value=self.client):
                return broker.handle(fields, pm_tests.peer('coding_worker'))['result']
        for args, wanted in (([vault_tests.TARGET], vault_tests.VALUE),
                             (['--target', vault_api.target_ref(vault_tests.TARGET), '--field', 'NOTE'], vault_tests.META),
                             (['fixture', 'FIXTURE', '--field', 'TAGS'], json.dumps([{'id': 'fixture-tag', 'name': vault_tests.META}]))):
            with self.subTest(args=args), \
                    io.TextIOWrapper(io.BytesIO(), encoding='utf-8', write_through=True) as out, \
                    patch.object(secrets, 'require_host'), \
                    patch.object(vault_api, 'call', side_effect=request), patch('sys.stdout', out), \
                    patch('sys.stderr', new_callable=io.StringIO) as err:
                self.assertEqual(secrets.main(['get', *args]), 0)
                self.assertEqual(out.buffer.getvalue(), wanted.encode())
                self.assertEqual(err.getvalue(), '')
        self.assertFalse(list(self.state.iterdir()))

    def test_each_agent_reads_exact_unmapped_values_notes_and_tags_without_a_write(self):
        value = ' edge \r\n${LITERAL} Straße 😀 '
        self.client.put(self.project, key='UNMAPPED', stored=vault_tests.pm.encode(value))
        target = vault_api.DOMAINS[0] + ':dev:/UNMAPPED'
        expected = {'VALUE': value, 'NOTE': vault_tests.META,
                    'TAGS': [{'id': 'fixture-tag', 'name': vault_tests.META}]}
        for who in sorted(api.AGENTS):
            self.context['principal'] = who
            for field, wanted in expected.items():
                for form in ({'target': target}, {'target_ref': vault_api.target_ref(target)}):
                    with self.subTest(principal=who, field=field, form=list(form)):
                        result = self.call('get', field=field, **form)
                        self.assertEqual(result['value'], wanted)
                        self.assertEqual(result['field'], field)
        self.assertEqual(self.client.write_count, 0)
        self.assertFalse(list(self.state.iterdir()), 'reads create no journal/recovery/evidence')

    def test_protected_targets_fail_before_auth_even_when_unmapped_or_reached_by_alias(self):
        self.context['principal'] = api.ORCA_AGENT
        main_domain = vault_api.DOMAINS[0]
        targets = ['owner-recovery:dev:/KEY', 'providers:dev:/TOKEN',
                   main_domain + ':dev:/INFISICAL_TOKEN', main_domain + ':dev:/clientSecret',
                   main_domain + ':dev:/SSH_PRIVATE_KEY', main_domain + ':dev:/GITHUB_TOKEN',
                   main_domain + ':dev:/ci/DEPLOY_KEY_B64', main_domain + ':dev:/ID_ECDSA',
                   main_domain + ':dev:/ID_DSA', main_domain + ':dev:/PRIVKEY',
                   main_domain + ':dev:/NEON_API_KEY', main_domain + ':dev:/NEON_ORG_TOKEN',
                   main_domain + ':dev:/DIGITALOCEAN_TOKEN', main_domain + ':dev:/ANTHROPIC_API_KEY',
                   main_domain + ':dev:/OPENAI_API_KEY',
                   'historical-exposure-review:dev:/UNMAPPED',
                   main_domain + ':missing:/KEY']
        for target in targets:
            with self.subTest(target=target), self.assertRaises(secrets.Coded):
                self.call('get', target=target)
            self.factory.assert_not_called()
        for mutation in ({'admitted': False}, {'class': 'NATIVE_NONEXPORTABLE'},
                         {'class': 'HISTORICAL_EXPOSURE'}, {'class': 'RETIRED'}):
            c = copy.deepcopy(self.c)
            c['aliases']['fixture']['secrets']['FIXTURE'].update(mutation)
            with patch.object(self, 'c', c):
                for fields in ({'target': vault_tests.TARGET}, {'alias': 'fixture', 'name': 'FIXTURE'}):
                    with self.subTest(mutation=mutation, fields=fields), self.assertRaises(secrets.Coded):
                        self.call('get', **fields)
                    self.factory.assert_not_called()

    def test_private_key_payloads_and_malformed_or_oversized_notes_never_leave_a_private_read(self):
        self.context['principal'] = api.CODING_WORKER
        for value in synthetic_keys():
            self.client.put(self.project, stored=value)
            self.error('excluded', 'get', target=vault_tests.TARGET)
        self.client.put(self.project)
        row = self.client.db[(self.project, 'dev', '/', 'FIXTURE')]
        for note, code in (({}, 'malformed'), ('a\x00b', 'malformed'), ('x' * (vault_api.MAX_VALUE + 1), 'too_large')):
            row['secretComment'] = note
            self.error(code, 'get', target=vault_tests.TARGET, field='NOTE')
        self.assertFalse(list(self.state.iterdir()))

    def test_optional_null_tag_fields_round_trip_privately(self):
        self.client.put(self.project)
        tags = [{'id': 'fixture-tag', 'name': 'fixture', 'slug': None, 'color': None}]
        self.client.db[(self.project, 'dev', '/', 'FIXTURE')]['tags'] = tags
        self.assertEqual(self.call('get', target=vault_tests.TARGET, field='TAGS')['value'], tags)

    def test_notes_and_tags_cannot_return_private_key_material_under_an_ordinary_name(self):
        self.client.put(self.project)
        row = self.client.db[(self.project, 'dev', '/', 'FIXTURE')]
        for value in synthetic_keys():
            row['secretComment'] = value
            self.error('excluded', 'get', target=vault_tests.TARGET, field='NOTE')
            row['tags'] = [{'id': 'fixture-tag', 'name': value}]
            self.error('excluded', 'get', target=vault_tests.TARGET, field='TAGS')

    def test_coding_restore_deleted_and_overwritten_values_keeps_the_version_contract(self):
        self.client.put(self.project)
        overwritten = self.set_value()['recovery_item']
        self.context['principal'] = api.ORCA_AGENT
        plan = self.call('plan', op='restore', item=overwritten)
        self.assertTrue(plan['allowed'])
        self.call('restore', item=overwritten, expected_version=2)
        self.assertEqual(self.call('get', target=vault_tests.TARGET)['value'], vault_tests.VALUE)
        deleted = self.call('delete', target=vault_tests.TARGET)['recovery_item']
        self.context['principal'] = api.CODING_WORKER
        self.call('restore', item=deleted, expected_version=0)
        self.assertEqual(self.call('get', target=vault_tests.TARGET)['value'], vault_tests.VALUE)
        self.error('conflict', 'restore', item=deleted, expected_version=0)
        for value in (vault_tests.VALUE, vault_tests.OTHER, vault_tests.META):
            self.assertNotIn(value, json.dumps(self.journal()))


class PasswordManagerAccess(pm_tests.Fixtures):
    def test_a_search_says_that_a_note_exists_and_returns_it_to_nobody(self):
        for who in sorted(api.READERS):
            with self.subTest(principal=who):
                result = self.call(who, {'operation': 'pm.search', 'alias': pm_tests.PROD, 'query': 'STRASSE'})
                self.assertEqual([(a['id'], a['has_note']) for a in result['accounts']], [(self.ids['account'], True)])
                self.assertEqual(result['matched'], {self.ids['account']: ['note']})
                self.assertEqual(set(result), {'accounts', 'matched'})
                pm_tests.assert_clean(self, result)
        pm_tests.assert_clean(self, self.audit())
        pm_tests.assert_clean(self, self.state_files())

    def test_each_agent_can_purge_an_account_and_an_entry_and_cannot_confirm_a_default(self):
        for who in sorted(api.AGENTS):
            with self.subTest(principal=who):
                account = pm_tests.new_account('/web/site-' + who.replace('_', '-') + '/user1/',
                                               origins=('https://' + who.replace('_', '-') + '.example.test',),
                                               passwords=(pm_tests.PW1, pm_tests.PW2))
                self.seed(account)
                self.write(who, 'remove_entry', account=account['id'], entry=account['history'][1]['id'])
                self.write(who, 'remove_account', account=account['id'])
                removed = self.call(who, {'operation': 'pm.removed', 'alias': pm_tests.PROD})['items']
                items = [i['item'] for i in removed if i['account']['id'] == account['id']]
                self.assertEqual(len(items), 2)
                self.assertCountEqual(self.call(who, {'operation': 'pm.purge', 'alias': pm_tests.PROD,
                                                'items': items})['purged'], items)
                self.refused(who, {'operation': 'pm.confirm', 'alias': pm_tests.PROD,
                                   'proposal': 'p' + '0' * 16, 'decision': 'yes', 'binding': {},
                                   'channel': 'ui'}, 'refused')
        pm_tests.assert_clean(self, self.audit())

    def test_removed_slot_is_reusable_but_the_live_default_and_occupied_restore_stay_protected(self):
        self.write('orca_agent', 'remove_account')
        item = self.call('orca_agent', {'operation': 'pm.removed', 'alias': pm_tests.PROD})['items'][0]['item']
        made = self.write('orca_agent', 'add_account', record={'label': 'Replacement', 'username': 'user1',
                          'site': 'https://example.test', 'origins': ['https://example.test']},
                          value_b64=api.to_b64(pm_tests.PW3))
        self.assertTrue(made['changed'])
        self.refused('orca_agent', {'operation': 'pm.write', 'alias': pm_tests.PROD, 'action': 'restore',
                                   'account': self.ids['account'], 'item': item}, 'exists')
        self.refused('orca_agent', {'operation': 'pm.write', 'alias': pm_tests.PROD, 'action': 'set',
                                   'account': made['account_id'], 'field': 'PASSWORD',
                                   'value_b64': api.to_b64(pm_tests.PW2)}, 'confirmation_required')

    def test_hermes_search_returns_no_note(self):
        step = {'args': {'alias': pm_tests.PROD, 'query': 'STRASSE'}, 'op': 'op-fixture'}
        result = fam.pm_search(step, call=lambda request: self.call('hermes', request))
        self.assertTrue(result['data']['accounts'][0]['has_note'])
        self.assertEqual(set(result), {'verdict', 'data', 'native'})
        pm_tests.assert_clean(self, result)


class AliasAccess(pm_tests.StoreCase):
    def test_legacy_alias_guards_refuse_protected_names_before_fetch_but_keep_owner_authority(self):
        for mutation in ({'domain': 'providers'}, {'key': 'GITHUB_TOKEN'}, {'key': 'SSH_KEY'},
                         {'key': 'ID_ECDSA'}, {'key': 'DEPLOY_KEY_B64'}, {'key': 'clientSecret'},
                         {'key': 'NEON_API_KEY'}, {'domain': 'historical-exposure-review'}):
            c = vault_tests.catalog()
            item = c['aliases']['fixture']['secrets']['FIXTURE']
            item.update(mutation)
            item['project_id'] = c['domains'][item['domain']]
            request = {'operation': 'get', 'alias': 'fixture', 'name': 'FIXTURE'}
            for who in ('orca_agent', 'coding_worker'):
                with self.subTest(mutation=mutation, principal=who), \
                        patch.object(secrets, 'protected_json', return_value=c), patch.object(secrets, 'Client') as client:
                    client.return_value.fetch.return_value = vault_tests.VALUE
                    with self.assertRaises(secrets.Refusal):
                        broker.handle(request, pm_tests.peer(who))
                    client.assert_not_called()
                    client.return_value.fetch.return_value = vault_tests.VALUE
                    self.assertEqual(broker.handle(request, pm_tests.peer('owner'))['values']['value'], vault_tests.VALUE)

    def test_legacy_alias_payload_guard_and_co_bound_admin_guard_are_independent(self):
        c = vault_tests.catalog()
        request = {'operation': 'get', 'alias': 'fixture', 'name': 'FIXTURE'}
        for who in ('orca_agent', 'coding_worker'):
            for value in synthetic_keys():
                with self.subTest(principal=who, form=synthetic_keys().index(value)), \
                        patch.object(secrets, 'protected_json', return_value=c), patch.object(secrets, 'Client') as client:
                    client.return_value.fetch.return_value = value
                    with self.assertRaises(secrets.Refusal):
                        broker.handle(request, pm_tests.peer(who))
                    client.return_value.fetch.assert_called_once()
                    self.assertEqual(broker.handle(request, pm_tests.peer('owner'))['values']['value'], value)
            # Catalog validation also rejects this overlap. Exercise resolve's separate target guard directly.
            co_bound = copy.deepcopy(c)
            co_bound['aliases']['protected'] = dict(copy.deepcopy(c['aliases']['fixture']), audience='admin', runtime={})
            with self.assertRaises(secrets.Refusal):
                broker.resolve(request, co_bound, pm_tests.peer(who).initial['mode'])
            self.assertEqual(broker.resolve(request, co_bound, broker.OWNER_MODE)['value'],
                             c['aliases']['fixture']['secrets']['FIXTURE'])

    def test_coding_alias_get_uses_the_existing_pinned_broker(self):
        for who in ('orca_agent', 'coding_worker'):
            p = pm_tests.peer(who)
            with self.subTest(principal=who), patch.object(secrets, 'protected_json', return_value=vault_tests.catalog()), \
                    patch.object(secrets, 'Client') as client:
                client.return_value.fetch.return_value = vault_tests.VALUE
                result = broker.handle({'operation': 'get', 'alias': 'fixture', 'name': 'FIXTURE'}, p)
                self.assertEqual(result['values']['value'], vault_tests.VALUE)

    def test_raw_alias_shell_guard_accepts_only_the_valid_coding_kernel_facts(self):
        for mode, nnp in ((api.MODE_ORCA, 0), (api.MODE_ORCA_CONFINED, 1), (api.MODE_CODING, 1)):
            with self.subTest(mode=mode), patch.object(secrets.os, 'getuid', return_value=1000), \
                    patch.object(secrets.os, 'geteuid', return_value=1000), \
                    patch.object(secrets.pwd, 'getpwuid', return_value=Mock(pw_name=support.c.OWNER)), \
                    patch.object(secrets, 'inspect', return_value={'mode': mode, 'euid': 1000, 'no_new_privileges': nnp}):
                secrets.owner_shell(coding=True)
                with self.assertRaises(secrets.Refusal):
                    secrets.owner_shell()

    def test_coding_raw_guard_refuses_kernel_mismatches_and_excluded_contexts_before_config(self):
        owner = support.c.OWNER
        cases = [(api.MODE_ORCA, 1, 1000, 1000, 1000, owner, False),
                 (api.MODE_ORCA_CONFINED, 0, 1000, 1000, 1000, owner, False),
                 (api.MODE_CODING, 0, 1000, 1000, 1000, owner, False)]
        cases += [(mode, 1, 1000, 1000, 1000, owner, False) for mode in
                  ('OM Hermes SERVICE', 'OM Hermes CHAT', api.MODE_CONTROLLER, 'UNCLASSIFIED SESSION')]
        cases += [(api.MODE_CODING, 1, uid, euid, observed, name, error) for uid, euid, observed, name, error in
                  ((1000, 1001, 1001, owner, False), (1000, 1000, 0, owner, False),
                   (1000, 1000, 1000, 'om-hermes', False), (1000, 1000, 1000, owner, True))]
        for mode, nnp, uid, euid, observed, name, error in cases:
            facts = dict(mode=mode, euid=observed, no_new_privileges=nnp)
            if error:
                facts['error'] = 'synthetic'
            with self.subTest(mode=mode, nnp=nnp, uid=uid, euid=euid, error=error), \
                    patch.object(secrets.os, 'getuid', return_value=uid), patch.object(secrets.os, 'geteuid', return_value=euid), \
                    patch.object(secrets.pwd, 'getpwuid', return_value=Mock(pw_name=name)), \
                    patch.object(secrets, 'inspect', return_value=facts), patch.object(secrets, 'protected_json') as config, \
                    patch.object(secrets, 'Client') as client:
                with self.assertRaises(secrets.Refusal):
                    secrets.execute('get', 'fixture', 'FIXTURE')
                config.assert_not_called()
                client.assert_not_called()


class OptionFirstPasswordManager(cli_tests.Harness):
    def test_option_first_get_reaches_the_existing_password_manager_route(self):
        for args in (['--field', 'NOTE', 'password-manager', cli_tests.DEMO],
                     ['--entry', self.e2, 'password-manager', 'EXAMPLE_DEMO_PASSWORD']):
            with self.subTest(option=args[0]), patch.object(secrets, 'require_host'), \
                    patch.object(cli_tests.cli, 'main', return_value=0) as main, \
                    patch.object(vault_api, 'call', side_effect=AssertionError('ordinary route chosen')) as ordinary:
                self.assertEqual(secrets.main(['get', *args]), 0)
                main.assert_called_once_with('get', args)
                ordinary.assert_not_called()


class HostRules(unittest.TestCase):
    def test_host_rules_remain_mandatory_and_under_the_fixed_cap(self):
        from pathlib import Path
        text = (Path(__file__).resolve().parents[1] / 'kit/templates/AGENTS.md').read_text()
        self.assertIn('Mandatory host rules.', text)
        self.assertLessEqual(len(text.encode()), 6336)


class IntentionalHermesCodes(telegram_tests.AuthCase):
    def test_a_code_addressed_to_hermes_is_visible_to_hermes(self):
        update = self.fake.message(telegram_tests.OWNER, '982641')
        self.relay.poll_once()
        [offered] = self.updates()
        self.assertEqual(offered['message']['text'], '982641')
        self.assertEqual(offered['update_id'], update['update_id'])
        self.assertEqual(self.controller.requests, [])

    def test_owner_choice_sends_a_held_code_to_hermes_but_a_browser_reply_stays_bound(self):
        prompt = self.prompt(self.ask())
        self.fake.message(telegram_tests.OWNER, '982641')
        self.relay.poll_once()
        self.assert_nothing_for_hermes()
        question = self.fake.messages[(telegram_tests.OWNER, max(mid for _, mid in self.fake.messages))]
        self.tap(question, data=question['reply_markup']['inline_keyboard'][-1][0]['callback_data'])
        [offered] = self.updates()
        self.assertEqual(offered['message']['text'], '982641')
        self.assertEqual(self.controller.requests, [])
        self.answer('764289', prompt)
        self.assertEqual(self.controller.requests[-1]['value'], '764289')
        self.assertFalse(any(u['message'].get('text') == '764289' for u in self.updates()))
        self.assert_no_trace('764289')


if __name__ == '__main__':
    unittest.main()
