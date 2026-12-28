"""`sudo omctl host admin setup`, mocked: the owner bound from GitHub's own answer for the owner's gh
login, protected gateway configuration and owner SSH files, the policy filled and never overwritten, native placements
written through the secrets transaction without per-capability lists, the bring-up run once when the
store does not record setup, and the owner principal asked before anything is written."""
import support  # noqa: F401
import base64
import errno
import hashlib
import hmac
import json
import os
import pathlib
import tempfile
import unittest
import urllib.request
from unittest.mock import Mock, patch

import om_admin as adm
import om_admin_capabilities as caps
import om_admin_cli as acli
import om_admin_credential as cred
import om_admin_exec as ex
import om_admin_setup as setup
import om_admin_store as st
import om_core as c
import om_secrets as s
import om_secrets_setup
from omctl.model import Refused
from test_admin import FakeResponse
from test_secrets import catalog

KEY = 'ssh-ed25519 ' + base64.b64encode(b'\0\0\0\x0bssh-ed25519\0\0\0\x20' + bytes(range(32))).decode()
OTHER_KEY = 'ssh-ed25519 ' + base64.b64encode(b'\0\0\0\x0bssh-ed25519\0\0\0\x20' + bytes(range(1, 33))).decode()
CLIENT_KEY = 'ssh-ed25519 ' + base64.b64encode(b'\0\0\0\x0bssh-ed25519\0\0\0\x20' + bytes(range(2, 34))).decode()
ADDRESS = '198.51.100.50'
OWNER = {'login': c.GITHUB_USER, 'github_id': 4242}
GATEWAY_USER = 'gateway_client' if c.OWNER != 'gateway_client' else 'gateway_edge'
FAKE_GH = 'gho_' + 'S' * 36
ITEMS = ('owner', 'edge', 'github-native', 'gateway-key')
CONFIG = f"""Host laptop-1
    HostName 192.0.2.58

Host dev gateway
    HostName=198.51.100.50
    User {GATEWAY_USER}
    IdentityFile ~/.ssh/id_ed25519_example_gateway
    HostName 10.0.0.9

Match host gateway
    User root
"""


def fingerprint(key):
    return 'SHA256:' + base64.b64encode(hashlib.sha256(base64.b64decode(key.split()[1])).digest()).decode().rstrip('=')


class ParsingTests(unittest.TestCase):
    def test_the_gateway_block_first_value_wins_and_match_ends_it(self):
        self.assertEqual(setup.ssh_host(CONFIG), {'hostname': ADDRESS, 'user': GATEWAY_USER,
                                                  'identityfile': '~/.ssh/id_ed25519_example_gateway'})
        with self.assertRaises(setup.Skip) as e:
            setup.ssh_host('Host laptop-1\n    HostName 192.0.2.58\n')
        self.assertIn('docs/run/SSH.md', str(e.exception))

    def test_known_hosts_gives_the_one_ed25519_key_plain_bracketed_or_hashed(self):
        salt = os.urandom(20)
        hashed = '|1|' + base64.b64encode(salt).decode() + '|' + base64.b64encode(
            hmac.new(salt, ADDRESS.encode(), 'sha1').digest()).decode()
        for name in (ADDRESS, '[' + ADDRESS + ']:22', 'gateway,' + ADDRESS, hashed):
            with self.subTest(name):
                text = '# comment\n192.0.2.65 ' + OTHER_KEY + '\n' + name + ' ' + KEY + f' {c.OWNER}@edge\n' \
                       + ADDRESS + ' ecdsa-sha2-nistp256 AAAA\n@cert-authority ' + ADDRESS + ' ' + OTHER_KEY + '\n'
                self.assertEqual(setup.known_host_key(text, ADDRESS), KEY)

    def test_no_key_or_two_keys_for_the_address_refuse(self):
        for text, words in (('192.0.2.65 ' + KEY + '\n', 'no ed25519'),
                            (ADDRESS + ' ' + KEY + '\n' + ADDRESS + ' ' + OTHER_KEY + '\n', '2 ed25519')):
            with self.subTest(words), self.assertRaises(setup.Skip) as e:
                setup.known_host_key(text, ADDRESS)
            self.assertIn(words, str(e.exception))

    def test_placements_carry_no_capability_list(self):
        # Which operation uses which credential is the capability table's; a placement says only where
        # the credential is and who may consume it.
        self.assertFalse(hasattr(setup, 'admitted'))
        for credential, kind, path in (('github-native', 'gh-hosts', c.HOME / '.config/gh/hosts.yml'),
                                       ('gateway-key', 'ssh-key', c.HOME / '.ssh/id_ed25519_example_gateway')):
            with self.subTest(credential):
                entry = setup.placement(credential, kind, path)
                self.assertNotIn('admitted_capabilities', entry)
                self.assertEqual((entry['class'], entry['consumers']), ('NATIVE_NONEXPORTABLE', ['admin-executor']))
        users = {cap.id for cap in caps.CAPABILITIES if 'gateway-key' in cap.audience}
        self.assertIn('edge.health', users)

    def test_derived_placements_pass_the_catalog_validator_and_a_3x_list_does_not(self):
        data = dict(catalog(), schema_version=3, native_placements={
            'github-native': setup.placement('github-native', 'gh-hosts', c.HOME / '.config/gh/hosts.yml'),
            'gateway-key': setup.placement('gateway-key', 'ssh-key', c.HOME / '.ssh/id_ed25519_example_gateway', fingerprint(KEY))})
        self.assertIs(s.checked_catalog(data), data)
        data['native_placements']['gateway-key']['admitted_capabilities'] = ['edge.health']
        with self.assertRaises(s.Refusal):            # 4.1.0: a 3.x list is refused; the release migrates it first
            s.checked_catalog(data)


class DeriveOwnerTests(unittest.TestCase):
    """The owner as GitHub knows them, from GitHub's answer for the owner's own gh login (GET /user)."""

    def setUp(self):
        self.seen, self.handlers, self.answer = [], [], (200, {'login': c.GITHUB_USER, 'id': 4242})
        for p in (patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(cred, 'open_owned', side_effect=self.hosts),
                  patch.object(urllib.request, 'build_opener', side_effect=self.opener)):
            p.start()
            self.addCleanup(p.stop)
        self.hosts_error = None

    def hosts(self, path, uid, **k):
        self.assertEqual(path, setup.GH_HOSTS)
        if self.hosts_error:
            raise self.hosts_error
        return (f'github.com:\n    users:\n        {c.GITHUB_USER}:\n            oauth_token: ' + FAKE_GH + '\n    git_protocol: https\n'
                '    oauth_token: ' + FAKE_GH + f'\n    user: {c.GITHUB_USER}\n').encode()

    def opener(self, *handlers):
        self.handlers.append(handlers)

        def open_(req, timeout=None):
            self.seen.append((req.get_method(), req.full_url, req.get_header('Authorization')))
            status, body = self.answer
            return FakeResponse(status, body)
        return Mock(open=open_)

    def test_the_owner_is_githubs_answer_for_the_gh_login_and_only_the_kits_owner(self):
        self.assertEqual(setup.derive_owner(), {'login': c.GITHUB_USER, 'github_id': 4242})
        self.assertEqual(self.seen, [('GET', 'https://api.github.com/user', 'Bearer ' + FAKE_GH)])
        for answer, words in (((200, {'login': f'{c.GITHUB_USER}-bot', 'id': 99}), f'not {c.GITHUB_USER}'),
                              ((200, {'login': c.GITHUB_USER, 'id': '4242'}), 'HTTP 200'),
                              ((200, {'login': c.GITHUB_USER}), 'HTTP 200'),
                              ((401, {'message': 'Bad credentials'}), 'HTTP 401')):
            with self.subTest(answer):
                self.answer = answer
                with self.assertRaises(setup.Skip) as e:
                    setup.derive_owner()
                self.assertIn(words, str(e.exception))
                self.assertNotIn(FAKE_GH, str(e.exception))
        for error in (cred.Refused('placement must be the owner\'s, mode 0600'), FileNotFoundError('hosts.yml')):
            with self.subTest(error):
                self.hosts_error = error
                with self.assertRaises(setup.Skip) as e:
                    setup.derive_owner()
                self.assertIn('gh auth login', str(e.exception))

    def test_the_owners_token_is_never_sent_on_to_a_redirect(self):
        # The executor's own GitHub calls refuse redirects; the one setup makes as root does too.
        setup.derive_owner()
        self.assertTrue(any(isinstance(h, ex.NoRedirect) for hs in self.handlers for h in hs), self.handlers)


class Home(unittest.TestCase):
    """A temporary owner home, policy file, catalog and store; nothing outside the test folder is read."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = pathlib.Path(t.name)
        self.home = self.root / 'home'
        (self.home / '.ssh').mkdir(parents=True)
        (self.home / '.ssh/config').write_text(CONFIG)
        (self.home / '.ssh/known_hosts').write_text(ADDRESS + ' ' + KEY + '\n')
        (self.home / '.ssh/id_ed25519_example_gateway.pub').write_text(CLIENT_KEY + f' {c.OWNER}@dev\n')
        self.policy = self.root / 'etc/admin.json'
        self.policy.parent.mkdir()
        self.catalog = catalog()
        self.written, self.brought_up, self.owner = [], [], dict(OWNER)
        self.store = st.Store(self.root / 'admin', self.root / 'anchor/instance')
        self.store.init()
        self.printed = Mock()
        # What setup apply's migration step reads and writes besides the store and the policy.
        self.settings = self.root / 'etc/hermes.json'
        self.relay_state = self.root / 'om-telegram'
        self.relay_state.mkdir()
        units = self.root / 'units'
        units.mkdir()
        for name in setup.ADMIN_UNITS_NOW + setup.ADMIN_UNITS_AT_BOOT + (setup.MONITOR_TIMER, setup.HERMES_BROKER_SOCKET):
            (units / name).write_text('[Unit]\n')
        import om_hermes_paths as hp
        import om_telegram_relay as relay
        for p in (patch.object(setup, 'HOME', self.home), patch.object(setup, 'SSH_CONFIG', self.home / '.ssh/config'),
                  patch.object(setup, 'ADMIN_UNIT_DIR', units),
                  patch.object(setup, 'admin_systemctl', return_value=(0, '')),
                  patch.object(hp, 'SETTINGS', self.settings), patch.object(relay, 'STATE', self.relay_state),
                  patch.object(setup, 'KNOWN_HOSTS', self.home / '.ssh/known_hosts'),
                  patch.object(setup, 'GH_HOSTS', self.home / '.config/gh/hosts.yml'),
                  patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())),
                  patch.object(adm, 'POLICY', self.policy), patch.object(setup, 'POLICY_OWNER', os.getuid()),
                  patch.object(setup, 'derive_owner', side_effect=self.derive_owner),
                  patch.object(setup, 'current_catalog', side_effect=lambda: self.catalog),
                  patch.object(setup, 'store', return_value=self.store),
                  patch.object(setup, 'bring_up', side_effect=self.bring_up),
                  patch.object(s, 'protected_json', side_effect=self.protected),
                  patch.object(om_secrets_setup, 'transact', side_effect=self.transact),
                  patch('builtins.print', self.printed)):
            p.start()
            self.addCleanup(p.stop)
        self.registered = ['project.example.com', 'os']

    def derive_owner(self):
        if isinstance(self.owner, Exception):
            raise self.owner
        return dict(self.owner)

    def bring_up(self, by):
        """What the phased bring-up leaves when it finishes (om_admin_activate, tested on its own)."""
        self.brought_up.append(by)
        self.store.update_state(lambda st_: st_.update(setup={'by': by, 'release': {'version': '4.0.0'}}, mode='normal'))
        return {'set_up': True}

    def protected(self, path, private=False):
        if path == s.BOOTSTRAP:
            return {'clientId': 'synthetic', 'clientSecret': 'synthetic'}
        if path == s.CONFIG:                          # the migration reads the catalog file as written
            if self.catalog is None:
                raise FileNotFoundError(path)
            return json.loads(json.dumps(self.catalog))
        raise AssertionError('setup reads no other protected file here: ' + str(path))

    def transact(self, data, apply=False):
        self.assertTrue(apply)
        self.written.append(data)
        self.catalog = data['catalog']
        return {}

    def states(self):
        return {i['item']: i['state'] for i in setup.plan(self.registered)['items']}

    def output(self):
        text = ' '.join(str(a) for call in self.printed.call_args_list for a in call.args)
        self.printed.reset_mock()
        return text


class PlanApplyTests(Home):
    def test_a_fresh_machine_gets_every_item_is_brought_up_once_and_a_second_run_changes_nothing(self):
        self.assertEqual(self.states(), dict.fromkeys(ITEMS, 'would-set'))
        self.assertEqual(setup.run(False, self.registered), 0)
        self.assertFalse(self.policy.exists() or self.written or self.brought_up)
        self.assertIn('Then the bring-up', self.output())
        self.assertEqual(setup.run(True, self.registered, by='owner-ssh session 7'), 0)
        self.assertEqual(json.loads(self.policy.read_text()), {
            'schema_version': 1, 'owner': OWNER, 'edge': {'address': ADDRESS, 'host_key': KEY, 'user': GATEWAY_USER}})
        self.assertEqual(oct(self.policy.stat().st_mode & 0o777), '0o644')
        (data,) = self.written
        self.assertEqual(data['bootstrap'], {'clientId': 'synthetic', 'clientSecret': 'synthetic'})
        self.assertEqual(data['catalog']['schema_version'], 3)
        edge_key = data['catalog']['native_placements']['gateway-key']
        self.assertEqual((edge_key['path'], edge_key['fingerprint']),
                         (str(self.home / '.ssh/id_ed25519_example_gateway'), fingerprint(CLIENT_KEY)))
        self.assertIn('source_observed_utc', edge_key)
        for entry in data['catalog']['native_placements'].values():
            self.assertNotIn('admitted_capabilities', entry)
        self.assertEqual(self.brought_up, ['owner-ssh session 7'])
        self.assertIn('Set up', self.output())
        self.assertEqual(self.states(), dict.fromkeys(ITEMS, 'set'))
        setup.run(True, self.registered)
        self.assertEqual((len(self.written), len(self.brought_up)), (1, 1))
        self.assertIn('Nothing to change', self.output())

    def test_placements_keep_a_schema_4_catalog_and_its_password_manager_binding(self):
        binding = {'project_id': '00000000-0000-0000-0000-0000000000a7', 'environments': ['prod', 'dev']}
        self.catalog = dict(self.catalog, schema_version=4, password_manager=binding)
        self.assertEqual(setup.run(True, self.registered, by='owner-ssh session 8'), 0)
        (data,) = self.written
        self.assertEqual((data['catalog']['schema_version'], data['catalog']['password_manager']), (4, binding))
        self.assertIn('gateway-key', data['catalog']['native_placements'])
        s.checked_password_manager(data['catalog'])       # the binding still validates as written

    def test_the_policy_and_placements_are_written_before_the_bring_up_starts(self):
        seen = {}

        def bring_up(by):
            seen['policy'] = json.loads(self.policy.read_text())
            seen['placements'] = sorted((self.catalog.get('native_placements') or {}))
            return self.bring_up(by)
        with patch.object(setup, 'bring_up', side_effect=bring_up):
            setup.run(True, self.registered)
        self.assertEqual(seen['policy']['owner'], OWNER)
        self.assertEqual(seen['placements'], ['gateway-key', 'github-native'])

    def test_a_complete_policy_on_a_machine_not_yet_set_up_is_still_brought_up(self):
        setup.run(True, self.registered)
        self.store.update_state(lambda st_: st_.update(setup=None, mode='stopped'))     # taken down since
        before = self.policy.read_bytes()
        setup.run(False, self.registered)
        self.assertIn('Then the bring-up', self.output())
        self.assertEqual(len(self.brought_up), 1)
        setup.run(True, self.registered)
        self.assertEqual(len(self.brought_up), 2)
        self.assertEqual(self.policy.read_bytes(), before)
        self.assertEqual(len(self.written), 1)

    def test_a_failed_bring_up_is_named_and_the_written_items_stay(self):
        with patch.object(setup, 'bring_up', side_effect=ValueError('Setup stopped at relay-start: synthetic.')):
            with self.assertRaisesRegex(ValueError, 'relay-start'):
                setup.run(True, self.registered)
        self.assertEqual(json.loads(self.policy.read_text())['owner'], OWNER)
        self.assertIsNone(self.store.state()['setup'])
        setup.run(True, self.registered)                  # running it again finishes the bring-up
        self.assertEqual(len(self.brought_up), 1)
        self.assertEqual(len(self.written), 1)

    def test_an_accepted_owner_is_kept_and_another_account_is_a_trust_change(self):
        accepted = {'schema_version': 1, 'owner': {'login': c.GITHUB_USER, 'github_id': 1111}}
        self.policy.write_text(json.dumps(accepted))
        self.assertEqual(self.states()['owner'], 'kept')
        text = setup.render(setup.plan(self.registered))
        self.assertIn('GitHub id 1111', text)
        self.assertIn('GitHub id 4242', text)
        self.assertIn('a different account is a trust change', text)
        setup.run(True, self.registered)
        self.assertEqual(json.loads(self.policy.read_text())['owner'], accepted['owner'])

    def test_an_accepted_value_is_kept_and_shown_never_overwritten(self):
        accepted = {'schema_version': 1, 'owner': OWNER,
                    'edge': {'address': ADDRESS, 'host_key': OTHER_KEY, 'user': c.OWNER}}
        self.policy.write_text(json.dumps(accepted))
        model = setup.plan(self.registered)
        self.assertEqual({i['item']: i['state'] for i in model['items'] if i['area'] == 'policy'},
                         {'owner': 'set', 'edge': 'kept'})
        text = setup.render(model)
        self.assertIn('remove edge from the policy', text)
        setup.run(True, self.registered)
        self.assertEqual(json.loads(self.policy.read_text()), accepted)

    def test_what_cannot_be_derived_is_skipped_with_its_first_step(self):
        (self.home / '.ssh/known_hosts').write_text('')
        self.catalog = None
        self.owner = setup.Skip('The owner\'s gh login could not be read (synthetic): gh auth login first.')
        model = setup.plan(['os'])
        detail = {i['item']: (i['state'], i.get('detail', '')) for i in model['items']}
        self.assertEqual(detail['owner'][0], 'skipped')
        self.assertIn('gh auth login', detail['owner'][1])
        self.assertEqual(detail['edge'][0], 'skipped')
        self.assertIn('pin the verified key for gateway', detail['edge'][1])
        self.assertEqual(detail['gateway-key'], detail['edge'])
        self.assertEqual(detail['github-native'][0], 'skipped')
        self.assertIn('secrets configure', detail['github-native'][1])
        (self.home / '.ssh/known_hosts').write_text(ADDRESS + ' ' + KEY + '\n')
        missing = {i['item']: i for i in setup.plan(self.registered)['items']}
        self.assertEqual(missing['gateway-key']['state'], 'skipped')
        self.assertIn('secrets configure', missing['gateway-key']['detail'])
        (self.home / '.ssh/known_hosts').write_text('')
        self.assertEqual(setup.run(True, ['os']), 3)
        self.assertEqual(json.loads(self.policy.read_text()), {'schema_version': 1})
        self.assertEqual(self.written, [])
        # Without the owner nothing is admitted: setup says so and never brings the administrator up.
        self.assertIn('Not set up', self.output())
        self.assertEqual(self.brought_up, [])
        self.assertIsNone(self.store.state()['setup'])
        admin = adm.Admin(self.store, registered=['os'], relay=lambda r: {'ok': True})
        self.assertFalse(admin.ready())
        self.owner = dict(OWNER)                      # gh auth login done: the next run binds it and brings it up
        self.assertEqual(setup.run(True, ['os']), 0)
        self.assertEqual(len(self.brought_up), 1)

    def test_existing_valid_gateway_key_shows_set_when_derive_edge_skips_and_invalid_stays_skipped(self):
        # Client config names the owner account, so derive_edge() skips with the enrol hint.
        setup.SSH_CONFIG.write_text(f'Host gateway\n  HostName {ADDRESS}\n  User {c.OWNER}\n'
                                    '  IdentityFile ~/.ssh/id_ed25519_example_gateway\n')
        key_path = self.home / '.ssh/id_ed25519_example_gateway'
        pub_path = self.home / '.ssh/id_ed25519_example_gateway.pub'
        secret_body = 'PRIVATE-KEY-SENTINEL-MUST-NEVER-PRINT'
        key_path.write_text(secret_body + '\n')
        key_path.chmod(0o600)
        pub_path.write_text(CLIENT_KEY + '\n')
        pub_path.chmod(0o644)
        fp = fingerprint(CLIENT_KEY)
        recorded = setup.placement('gateway-key', 'ssh-key', key_path, fp)

        # 1. Missing placement -> skipped with the enrol hint.
        self.catalog = dict(catalog(), schema_version=3, native_placements={})
        missing_model = setup.plan(self.registered)
        missing_item = next(i for i in missing_model['items'] if i['item'] == 'gateway-key')
        self.assertEqual(missing_item['state'], 'skipped')
        self.assertIn('Enroll a dedicated gateway account', missing_item['detail'])

        # 2. Existing valid placement + valid 0600 key + matching .pub fingerprint -> set, no key content shown.
        self.catalog = dict(catalog(), schema_version=3, native_placements={'gateway-key': recorded})
        valid_model = setup.plan(self.registered)
        valid_item = next(i for i in valid_model['items'] if i['item'] == 'gateway-key')
        self.assertEqual(valid_item['state'], 'set')
        rendered = setup.render(valid_model)
        key_line = next(ln for ln in rendered.splitlines() if ln.strip().startswith('gateway-key'))
        self.assertIn(fp, key_line)
        self.assertNotIn(secret_body, rendered)
        self.assertNotIn('Enroll a dedicated gateway account', key_line)

        # 3. Loose mode (0644) -> stays skipped with reason.
        key_path.chmod(0o644)
        bad_mode = next(i for i in setup.plan(self.registered)['items'] if i['item'] == 'gateway-key')
        self.assertEqual(bad_mode['state'], 'skipped')
        self.assertIn('0600 or 0400', bad_mode['detail'])
        key_path.chmod(0o600)

        # 4. Mismatched fingerprint -> stays skipped with reason.
        pub_path.write_text(OTHER_KEY + '\n')
        bad_fp = next(i for i in setup.plan(self.registered)['items'] if i['item'] == 'gateway-key')
        self.assertEqual(bad_fp['state'], 'skipped')
        self.assertIn('fingerprint does not match', bad_fp['detail'])
        pub_path.write_text(CLIENT_KEY + '\n')

        # 5. Missing key file -> stays skipped with reason.
        key_path.unlink()
        gone = next(i for i in setup.plan(self.registered)['items'] if i['item'] == 'gateway-key')
        self.assertEqual(gone['state'], 'skipped')
        self.assertIn('does not exist', gone['detail'])

    def test_a_placement_that_drifted_from_the_key_on_disk_is_brought_up_to_date(self):
        setup.run(True, self.registered)
        (self.home / '.ssh/id_ed25519_example_gateway.pub').write_text(OTHER_KEY + f' {c.OWNER}@dev\n')
        self.assertEqual({k: v for k, v in self.states().items() if v != 'set'}, {'gateway-key': 'would-set'})
        setup.run(True, self.registered)
        self.assertEqual(self.catalog['native_placements']['gateway-key']['fingerprint'], fingerprint(OTHER_KEY))
        self.assertEqual(len(self.written), 2)
        self.assertEqual(len(self.brought_up), 1)

    def test_gateway_requires_a_dedicated_account_and_an_identity_in_the_ssh_directory(self):
        for config in (CONFIG.replace(f'User {GATEWAY_USER}', 'User root'),
                       CONFIG.replace(f'User {GATEWAY_USER}', 'User ' + c.OWNER),
                       CONFIG.replace('~/.ssh/', '~/')):
            with self.subTest(config=config):
                setup.SSH_CONFIG.write_text(config)
                with self.assertRaises(setup.Skip):
                    setup.derive_edge()
                items = {i['item']: i['state'] for i in setup.plan(self.registered)['items']}
                self.assertEqual((items['edge'], items['gateway-key']), ('skipped', 'skipped'))

    def test_a_link_or_a_file_others_can_change_is_not_read(self):
        (self.home / '.ssh/config').unlink()
        (self.home / '.ssh/config').symlink_to(self.root / 'elsewhere')
        with self.assertRaises(setup.Skip):
            setup.owner_text(self.home / '.ssh/config')
        os.chmod(self.home / '.ssh/known_hosts', 0o666)
        with self.assertRaises(setup.Skip) as e:
            setup.owner_text(self.home / '.ssh/known_hosts')
        self.assertIn('only the owner can change', str(e.exception))
        with self.assertRaises(setup.Skip):
            setup.owner_text(self.root / 'etc/admin.json')

    def test_a_malformed_policy_is_named_and_nothing_changes(self):
        for text, words in (('{"schema_version": 1, "surprise": true}', 'unknown keys surprise'),
                            ('{"schema_version": 1, "routine_repair": [], "surprise": true}', 'unknown keys')):
            for apply in (False, True):
                with self.subTest(words, apply=apply):
                    self.policy.write_text(text)
                    with self.assertRaises(ValueError) as e:
                        setup.run(apply, self.registered)
                    self.assertIn(words, str(e.exception))
                    self.assertEqual(self.policy.read_text(), text)
        self.assertEqual((self.written, self.brought_up), ([], []))

    def test_apply_finishes_a_policy_the_release_left_unmigrated(self):
        self.policy.write_text(json.dumps({'schema_version': 1, 'routine_repair': ['dev.unit.start'],
                                           'objective_projects': ['os'],
                                           'ret': {'checkout': 'project.example.com', 'commit': 'a' * 40}}))
        self.assertEqual(setup.run(True, self.registered), 0)
        policy = json.loads(self.policy.read_text())
        self.assertFalse(set(adm.RETIRED_POLICY_KEYS) & set(policy))
        self.assertEqual(policy['owner'], OWNER)
        self.assertNotIn('ret', policy)
        self.assertEqual(len(self.brought_up), 1)

    def test_apply_first_finishes_what_the_release_migration_left_and_a_plan_changes_nothing(self):
        # A 3.x leftover (Hermes's project lists, the relay's card record, the catalog's capability lists)
        # is removed by setup apply before it writes the policy or brings anything up.
        self.settings.write_text(json.dumps({'telegram_user_id': '111', 'edit_projects': ['os'],
                                             'handoff_projects': []}))
        cards = self.relay_state / 'cards.json'
        cards.write_text('{}')
        self.catalog['aliases']['fixture']['capabilities'] = ['owner.exec']
        before = (self.settings.read_bytes(), json.dumps(self.catalog, sort_keys=True))
        setup.run(False, self.registered)
        self.assertEqual((self.settings.read_bytes(), json.dumps(self.catalog, sort_keys=True)), before)
        self.assertTrue(cards.exists())
        self.assertEqual(self.written, [])
        order, migrate, write_policy = [], setup.migrate, setup.write_policy
        with patch.object(setup, 'migrate', side_effect=lambda r: order.append('migrate') or migrate(r)), \
                patch.object(setup, 'write_policy', side_effect=lambda *a: order.append('policy') or write_policy(*a)), \
                patch.object(setup, 'bring_up', side_effect=lambda by: order.append('bring-up') or self.bring_up(by)):
            self.assertEqual(setup.run(True, self.registered), 0)
        self.assertEqual(order, ['migrate', 'policy', 'bring-up'])
        self.assertEqual(json.loads(self.settings.read_text()), {'telegram_user_id': '111'})
        self.assertFalse(cards.exists())
        migrated = self.written[0]['catalog']
        self.assertNotIn('capabilities', migrated['aliases']['fixture'])
        self.assertNotIn('native_placements', migrated)            # the migration only removes; placements follow
        self.assertEqual(self.written[0]['bootstrap'], {'clientId': 'synthetic', 'clientSecret': 'synthetic'})
        self.assertNotIn('capabilities', self.catalog['aliases']['fixture'])
        self.assertEqual(sorted(self.catalog['native_placements']), ['gateway-key', 'github-native'])
        self.assertNotIn('warning', self.output())

    def test_a_migration_step_that_fails_again_is_shown_and_setup_still_finishes(self):
        with patch.object(setup, 'migrate_relay_cards', side_effect=PermissionError('read-only file system')):
            self.assertEqual(setup.run(True, self.registered), 0)
        text = self.output()
        self.assertIn('warning: relay cards: PermissionError: read-only file system', text)
        self.assertIn('Set up', text)
        self.assertEqual(len(self.brought_up), 1)

    def test_apply_with_nothing_to_change_still_retries_the_migration(self):
        """The hint a failed unit enable names (setup apply) re-runs the migration on a set-up machine."""
        setup.run(True, self.registered)
        with patch.object(setup, 'migrate', return_value=[]) as migrate:
            self.assertEqual(setup.run(False, self.registered), 0)
            migrate.assert_not_called()                          # a plan changes nothing
            self.assertEqual(setup.run(True, self.registered), 0)
        migrate.assert_called_once_with(self.registered)
        self.assertIn('Nothing to change', self.output())
        with patch.object(setup, 'migrate_admin_units', side_effect=ValueError('Could not enable x')):
            self.assertEqual(setup.run(True, self.registered), 0)
        self.assertIn('warning: administration units: ValueError: Could not enable x', self.output())
        self.assertEqual(len(self.brought_up), 1)


class CommandTests(Home):
    def test_apply_asks_the_owner_principal_first(self):
        with patch('os.geteuid', return_value=0), \
                patch.object(adm, 'owner_principal', side_effect=adm.Refusal('principal', 'Run it from your SSH session.')):
            with self.assertRaises(Refused):
                acli._main(['setup', 'apply'])
            self.assertFalse(self.policy.exists())
            self.assertEqual(self.brought_up, [])
            with patch.object(setup, 'run', return_value=0) as run:
                self.assertEqual(acli._main(['setup']), 0)
            run.assert_called_once_with(False, by='owner-ssh session None')
        with patch('os.geteuid', return_value=0), \
                patch.object(adm, 'owner_principal', return_value={'kind': 'owner', 'peer': 'owner', 'session': '7'}), \
                patch.object(setup, 'run', return_value=0) as run:
            self.assertEqual(acli._main(['setup', 'apply']), 0)
        run.assert_called_once_with(True, by='owner-ssh session 7')

    def test_setup_needs_root_and_takes_no_target(self):
        with patch('os.geteuid', return_value=1000), self.assertRaises(Refused):
            acli._main(['setup'])
        with self.assertRaises(ValueError):
            acli._main(['setup', 'now'])

    def test_there_is_no_activation_command_or_typed_phrase(self):
        for retired in ('activate', 'deactivate', 'approve', 'deny', 'grant', 'revoke', 'mode'):
            self.assertNotIn(retired, acli.ACTIONS)
        import om_manage
        self.assertEqual(om_manage.NEVER_AUTO, {'REPLACE'})


class FreshStoreInitTests(unittest.TestCase):
    """#686: fresh om-admin.tmpfiles layout initializes and retries safely; used/foreign stores refuse."""

    def _populate_tmpfiles_layout(self, base: pathlib.Path):
        tmpfiles = pathlib.Path(__file__).resolve().parents[1] / 'kit/templates/om-admin.tmpfiles'
        admin_root = base / 'var/lib/om/admin'
        etc_admin = base / 'etc/om/admin'
        created = []
        for raw in tmpfiles.read_text(encoding='utf-8').splitlines():
            line = raw.strip()
            if not line or line.startswith('#'):
                continue
            parts = line.split()
            if parts[0] != 'd':
                continue
            target = parts[1]
            if target == '/var/lib/om/admin' or target.startswith('/var/lib/om/admin/'):
                rel = target.removeprefix('/var/lib/om/admin').lstrip('/')
                dest = admin_root / rel if rel else admin_root
            elif target == '/etc/om/admin' or target.startswith('/etc/om/admin/'):
                rel = target.removeprefix('/etc/om/admin').lstrip('/')
                dest = etc_admin / rel if rel else etc_admin
            else:
                continue
            dest.mkdir(parents=True, exist_ok=True)
            created.append(dest)
        self.assertTrue(created)
        return admin_root, etc_admin / 'instance'

    def test_actual_om_admin_tmpfiles_fresh_layout_initializes_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            admin_root, anchor = self._populate_tmpfiles_layout(pathlib.Path(tmp))
            store = st.Store(admin_root, anchor)
            # Before init, the empty tmpfiles skeleton is proved uninitialized and may use defaults.
            self.assertEqual(store.state(), st.Store.default_state())
            meta = store.init()
            self.assertFalse(store.foreign())
            self.assertEqual(store.state(), st.Store.default_state())
            self.assertEqual(store.init()['instance'], meta['instance'])
            # After init, removing state.json fails closed (never falls back to default_state or re-creates it).
            store.state_path.unlink()
            with self.assertRaises(st.ControlStateError):
                store.state()
            with self.assertRaises(st.ControlStateError):
                store.init()
            self.assertFalse(store.state_path.exists())

    def test_interrupted_fresh_init_retries_safely_at_state_meta_and_anchor_boundaries(self):
        import errno
        for interrupt_target in ('state', 'meta', 'anchor'):
            with self.subTest(interrupt=interrupt_target), tempfile.TemporaryDirectory() as tmp:
                admin_root, anchor = self._populate_tmpfiles_layout(pathlib.Path(tmp))
                store = st.Store(admin_root, anchor)
                real_replace = os.replace
                hit = []

                def crash_at_replace(src, dst):
                    dst_path = pathlib.Path(dst)
                    target_path = (store.state_path if interrupt_target == 'state' else
                                   store.meta_path if interrupt_target == 'meta' else store.anchor)
                    if dst_path == target_path and not hit:
                        hit.append(pathlib.Path(src))
                        # Simulate abrupt exit leaving the writer-produced temp file in place.
                        raise OSError(errno.EIO, 'abrupt atomic rename failure')
                    return real_replace(src, dst)

                # Leave the temp file behind (as SIGKILL at os.replace would), then retry Store.init().
                real_unlink = os.unlink

                def keep_temp_once(path):
                    if hit and pathlib.Path(path) == hit[0]:
                        return None
                    return real_unlink(path)

                with patch.object(st.os, 'replace', side_effect=crash_at_replace), \
                        patch.object(st.os, 'unlink', side_effect=keep_temp_once):
                    with self.assertRaises(OSError):
                        store.init()
                self.assertTrue(hit and hit[0].exists(), 'writer-produced temp file left on disk')
                prior_instance = store.meta()['instance'] if interrupt_target == 'anchor' else None

                # Retry completes cleanly, cleans stale temp, and keeps original metadata instance on anchor retry.
                meta = store.init()
                self.assertFalse(hit[0].exists())
                self.assertFalse(store.foreign())
                self.assertEqual(store.state(), st.Store.default_state())
                if prior_instance is not None:
                    self.assertEqual(meta['instance'], prior_instance)

    def test_used_or_unanchored_store_with_history_never_reinitializes(self):
        with tempfile.TemporaryDirectory() as tmp:
            admin_root, anchor = self._populate_tmpfiles_layout(pathlib.Path(tmp))
            store = st.Store(admin_root, anchor)
            store.init()
            store.update_state(lambda s: s.update(setup={'by': 'owner-ssh', 'release': '5.0.115'}))
            store.set_mode('stopped', by='owner-ssh', reason='taken down')
            # Removing metadata and anchor on a used store must NOT allow re-anchoring.
            store.meta_path.unlink()
            anchor.unlink()
            with self.assertRaises(st.ControlStateError):
                store.init()
            self.assertFalse(store.meta_path.exists())
            self.assertFalse(anchor.exists())

        # Any existing record inside a tmpfiles directory blocks fresh init and default_state fallback.
        for rel in ('ops/op-0123456789ab.json', 'pub/status.json', 'owner-requests/oq-1.json',
                    'relay/req.json', 'coordinator/item.json', 'telegram-inbox/msg.json', 'src/op-0123456789ab.step'):
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as tmp:
                admin_root, anchor = self._populate_tmpfiles_layout(pathlib.Path(tmp))
                (admin_root / rel).write_text('{}', encoding='utf-8')
                store = st.Store(admin_root, anchor)
                with self.assertRaises(st.ControlStateError):
                    store.state()
                with self.assertRaises(st.ControlStateError):
                    store.init()
                self.assertFalse(store.state_path.exists())
                self.assertFalse(store.meta_path.exists())
                self.assertFalse(anchor.exists())

    def test_legacy_fresh_completion_retries_after_state_and_witness_rename_faults(self):
        for target in ('state', 'witness'):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as tmp:
                admin_root, anchor = self._populate_tmpfiles_layout(pathlib.Path(tmp))
                store = st.Store(admin_root, anchor)
                # The legacy writer could commit these two files before reaching state.json.
                meta = {'schema': st.SCHEMA, 'instance': 'a' * 32, 'created_at': c.iso_now().isoformat()}
                st.write_atomic(store.meta_path, st.canonical(meta))
                st.write_atomic(anchor, (meta['instance'] + '\n').encode())
                meta_bytes, anchor_bytes = store.meta_path.read_bytes(), anchor.read_bytes()
                replace, unlink = os.replace, os.unlink
                destination = store.state_path if target == 'state' else store.witness_path
                interrupted = []

                def fail_rename(src, dst):
                    if pathlib.Path(dst) == destination:
                        interrupted.append(pathlib.Path(src))
                        raise OSError(errno.EIO, 'interrupted fresh completion')
                    return replace(src, dst)

                def leave_temp(path, *args, **kwargs):
                    if pathlib.Path(path) not in interrupted:
                        return unlink(path, *args, **kwargs)

                with patch.object(os, 'replace', side_effect=fail_rename), \
                        patch.object(os, 'unlink', side_effect=leave_temp), self.assertRaises(OSError):
                    store.init()
                [temp] = interrupted
                self.assertTrue(temp.is_file())
                self.assertFalse(store.witness_path.exists())
                self.assertEqual(store.state_path.exists(), target == 'witness')

                self.assertEqual(store.init(), meta)
                self.assertEqual(store.state(), st.Store.default_state())
                witness = store.witness_path.read_bytes()
                self.assertEqual(json.loads(witness)['instance'], meta['instance'])
                self.assertEqual(store.init(), meta)
                self.assertEqual(store.witness_path.read_bytes(), witness)
                self.assertEqual((store.meta_path.read_bytes(), anchor.read_bytes()), (meta_bytes, anchor_bytes))

    def test_ambiguous_or_foreign_legacy_prefixes_never_initialize_defaults(self):
        import secrets
        # Mismatched (foreign) anchor with metadata and missing state.json refuses.
        with tempfile.TemporaryDirectory() as tmp:
            admin_root, anchor = self._populate_tmpfiles_layout(pathlib.Path(tmp))
            store = st.Store(admin_root, anchor)
            meta = {'schema': st.SCHEMA, 'instance': secrets.token_hex(16), 'created_at': c.iso_now().isoformat()}
            st.write_atomic(store.meta_path, st.canonical(meta))
            st.write_atomic(anchor, (secrets.token_hex(16) + '\n').encode())
            with self.assertRaises(st.ControlStateError):
                store.init()
            self.assertFalse(store.state_path.exists())

        # Metadata + matching anchor + non-empty subdir (e.g. ops record or activation.json) refuses.
        for extra_rel in ('activation.json', 'ops/op-0123456789ab.json', 'pub/status.json'):
            with self.subTest(extra=extra_rel), tempfile.TemporaryDirectory() as tmp:
                admin_root, anchor = self._populate_tmpfiles_layout(pathlib.Path(tmp))
                store = st.Store(admin_root, anchor)
                meta = {'schema': st.SCHEMA, 'instance': secrets.token_hex(16), 'created_at': c.iso_now().isoformat()}
                st.write_atomic(store.meta_path, st.canonical(meta))
                st.write_atomic(anchor, (meta['instance'] + '\n').encode())
                (admin_root / extra_rel).write_text('{}', encoding='utf-8')
                with self.assertRaises(st.ControlStateError):
                    store.init()
                self.assertFalse(store.state_path.exists())

        # Metadata-only prefix + existing operation record refuses.
        with tempfile.TemporaryDirectory() as tmp:
            admin_root, anchor = self._populate_tmpfiles_layout(pathlib.Path(tmp))
            store = st.Store(admin_root, anchor)
            meta = {'schema': st.SCHEMA, 'instance': secrets.token_hex(16), 'created_at': c.iso_now().isoformat()}
            st.write_atomic(store.meta_path, st.canonical(meta))
            (admin_root / 'ops/op-0123456789ab.json').write_text('{}', encoding='utf-8')
            with self.assertRaises(st.ControlStateError):
                store.init()
            self.assertFalse(store.state_path.exists())
            self.assertFalse(anchor.exists())


class ControlStateRepairTests(Home):
    """a6.6: real `host admin setup [apply]` repairs verified broken control state into stopped + fenced epoch."""

    def _run_real_setup_and_stop(self, *, with_activation_journal=True):
        """Set up the temp store with real writers, record an op and Stop, then return the admitted op."""
        if with_activation_journal:
            # Write a real Activation.activate journal (done, with record + monitoring done) as Activation does.
            now = c.iso_now().isoformat()
            journal = {
                'schema': 1, 'id': 'a1b2c3d4e5f6', 'kind': 'activate', 'started_at': now,
                'by': 'owner-ssh session 7', 'gateway_was': 'active', 'state': 'done', 'error': None,
                'finished_at': now, 'updated_at': now,
                'phases': {'record': {'state': 'done', 'at': now}, 'monitoring': {'state': 'done', 'at': now}},
            }
            def real_bring_up(by):
                self.brought_up.append(by)
                st.write_atomic(self.store.root / 'activation.json', st.canonical(journal))
                self.store.update_state(lambda s_: (
                    s_.update(setup={'at': now, 'by': by, 'journal': journal['id'], 'release': {'version': '5.0.116'}},
                              mode='normal', monitoring={'state': 'active'}),
                    s_.__setitem__('epoch', s_['epoch'] + 1),
                ))
                return {'set_up': True, 'journal': journal['id']}
            with patch.object(setup, 'bring_up', side_effect=real_bring_up):
                self.assertEqual(setup.run(True, self.registered, by='owner-ssh session 7'), 0)
        else:
            self.assertEqual(setup.run(True, self.registered, by='owner-ssh session 7'), 0)
        admin = adm.Admin(self.store, registered=self.registered, relay=lambda r: {'ok': True})
        op = self.store.create({'capability': 'dev.unit.start', 'class': 'R', 'args': {}, 'state': 'planned',
                                'epoch': self.store.state()['epoch'], 'initiator': {'kind': 'hermes'}})
        admin.stop('owner-ssh', 'stop before damage')
        return admin, op

    def test_real_owner_setup_apply_repairs_missing_state_keeps_stopped_and_fences_earlier_authority(self):
        admin, earlier_op = self._run_real_setup_and_stop(with_activation_journal=True)
        stopped_epoch = self.store.state()['epoch']
        self.assertEqual(self.store.state()['mode'], 'stopped')
        self.assertGreaterEqual(stopped_epoch, 3)

        # Remove state.json after durable Stop.
        self.store.state_path.unlink()
        with patch('os.geteuid', return_value=0), \
                patch.object(acli, '_store', return_value=self.store), \
                patch.object(adm, 'owner_principal', return_value={'kind': 'owner', 'peer': 'owner', 'session': '9'}), \
                patch.object(c, 'config', return_value={'repos': self.registered}):
            # Root status fails closed and points to setup / setup apply.
            with self.assertRaises(ValueError) as status_err:
                acli.main(['status'])
            self.assertIn('setup apply', str(status_err.exception))

            # Dry-run setup inspects and plans repair without mutating state.json.
            self.assertEqual(acli.main(['setup']), 0)
            self.assertFalse(self.store.state_path.exists())
            plan_text = self.output()
            self.assertIn('Control state repair', plan_text)
            self.assertIn('mode=stopped', plan_text)
            self.assertIn('epoch ' + str(stopped_epoch + 1), plan_text)

            # Real owner setup apply repairs state.json without re-running bring_up or resuming.
            self.assertEqual(acli.main(['setup', 'apply']), 0)
            self.assertEqual(len(self.brought_up), 1)
            apply_text = self.output()
            self.assertIn('Control state repaired', apply_text)
            self.assertIn('mode: stopped', apply_text)

            repaired = self.store.state()
            self.assertEqual(repaired['mode'], 'stopped')
            self.assertEqual(repaired['epoch'], stopped_epoch + 1)
            self.assertTrue(repaired['setup'] and repaired['setup'].get('repaired'))
            self.assertEqual(repaired['setup'].get('journal'), 'a1b2c3d4e5f6')
            self.assertEqual(repaired['monitoring'], {'state': 'active'})

            # Root status now succeeds cleanly and shows stopped mode.
            self.assertEqual(acli.main(['status']), 0)
            self.assertIn('stopped (epoch ' + str(stopped_epoch + 1) + ')', self.output())

            # A second setup apply changes nothing and NEVER auto-resumes.
            self.assertEqual(acli.main(['setup', 'apply']), 0)
            self.assertEqual(self.store.state()['mode'], 'stopped')
            self.assertEqual(self.store.state()['epoch'], stopped_epoch + 1)
            self.assertEqual(len(self.brought_up), 1)

        # Earlier operation stays fenced while stopped AND even after an explicit owner resume.
        with self.assertRaises(adm.Refusal) as stopped:
            admin.effect_binding(earlier_op, caps.get(earlier_op['capability']))
        self.assertEqual(stopped.exception.code, 'epoch')
        admin.resume('owner-ssh session 9', 'explicit owner resume')
        resumed = self.store.state()
        self.assertEqual(resumed['mode'], 'normal')
        self.assertEqual(resumed['epoch'], stopped_epoch + 2)
        with self.assertRaises(adm.Refusal) as old_epoch:
            admin.effect_binding(earlier_op, caps.get(earlier_op['capability']))
        self.assertEqual(old_epoch.exception.code, 'epoch')

    def test_repair_preserves_malformed_bytes_and_fences_the_last_committed_epoch(self):
        self._run_real_setup_and_stop(with_activation_journal=False)
        prior = self.store.bump_epoch(by='owner-ssh', reason='writer advanced the epoch')['epoch']
        broken_bytes = b'{"schema": 1, "mode": "corrupted"}\n'
        st.write_atomic(self.store.state_path, broken_bytes)

        self.assertEqual(setup.run(True, self.registered, by='owner-ssh session 12'), 0)
        repaired = self.store.state()
        self.assertEqual((repaired['mode'], repaired['epoch']), ('stopped', prior + 1))
        self.assertEqual(repaired['history'][-1]['from'], 'repaired')
        preserved = sorted(self.store.root.glob('state.json.broken.*'))
        self.assertEqual(len(preserved), 1)
        self.assertEqual(preserved[0].read_bytes(), broken_bytes)
        self.assertEqual(preserved[0].stat().st_mode & 0o777, 0o600)

    def test_damaged_or_foreign_witness_refuses_effects_and_setup_reseeds_it(self):
        self._run_real_setup_and_stop()
        witness_path = self.store.witness_path
        for label in ('damaged', 'foreign'):
            with self.subTest(label):
                prior = self.store.state()['epoch']
                higher = prior + 5 if label == 'foreign' else prior
                bad = (b'{not json' if label == 'damaged' else st.canonical(dict(
                    json.loads(witness_path.read_bytes()), instance='f' * 32, epoch=higher)))
                st.write_atomic(witness_path, bad)
                with self.assertRaises(st.ControlStateError):
                    self.store.state()
                self.assertEqual(setup.run(False, self.registered), 0)
                self.assertIn(str(self.store.root / 'control-epoch.json.broken.*'), self.output())
                self.assertEqual(witness_path.read_bytes(), bad)
                replace = os.replace

                def replace_witness(src, dst):
                    if pathlib.Path(dst) == witness_path:
                        self.assertEqual(witness_path.read_bytes(), bad)
                    return replace(src, dst)

                with patch.object(os, 'replace', side_effect=replace_witness):
                    self.assertEqual(setup.run(True, self.registered), 0)
                state = self.store.state()
                self.assertEqual((state['mode'], state['epoch']), ('stopped', higher + 1))
                self.assertEqual(state['history'][-1]['from'], 'repaired')
                self.assertEqual(json.loads(witness_path.read_bytes())['epoch'], higher + 1)
                [preserved] = [p for p in self.store.root.glob('control-epoch.json.broken.*') if p.read_bytes() == bad]
                self.assertIn('Kept the bad file at ' + str(preserved), self.output())
                self.assertIsNone(self.store.control_repair())

    def test_state_gate_and_repair_share_the_protected_read(self):
        self._run_real_setup_and_stop()
        for mode in (0o640, 0o604):
            self.store.state_path.chmod(mode)
            with self.assertRaises(st.ControlStateError) as gate:
                self.store.state()
            with self.assertRaises(st.ControlStateError) as repair:
                self.store.control_repair()
            self.assertEqual(gate.exception.reason, 'invalid')
            self.assertEqual(str(gate.exception), str(repair.exception))

    def test_repaired_not_set_up_store_says_resume_before_bring_up(self):
        def mark(state):
            state['mode'] = 'stopped'
            state['history'].append({'from': 'repaired', 'to': 'stopped'})
        self.store.update_state(mark)
        self.brought_up.clear()
        with patch('os.geteuid', return_value=0), patch.object(c, 'config', return_value={'repos': self.registered}):
            self.assertEqual(setup.run(True, self.registered), 3)
        self.assertIn('resume apply', self.output())
        self.assertEqual(self.brought_up, [])

    def test_setup_repair_preserves_unreadable_witness_and_retries_after_state_rename_failure(self):
        self._run_real_setup_and_stop()
        broken = b'{"mode":"invalid"}'
        st.write_atomic(self.store.state_path, broken)
        witness_before = self.store.witness_path.read_bytes()
        real_open, real_replace = os.open, os.replace

        def unreadable_witness(path, *args, **kwargs):
            if pathlib.Path(path) == self.store.witness_path:
                raise BlockingIOError(errno.EAGAIN, 'witness read fault')
            return real_open(path, *args, **kwargs)

        with patch.object(os, 'open', side_effect=unreadable_witness):
            with self.assertRaises(st.ControlStateError) as refused:
                setup.run(True, self.registered)
        self.assertTrue(refused.exception.needs_check)
        self.assertEqual(self.store.witness_path.read_bytes(), witness_before)
        self.assertEqual(self.store.state_path.read_bytes(), broken)
        self.assertEqual(list(self.store.root.glob('state.json.broken.*')), [])

        def interrupted_repair(src, dst):
            if pathlib.Path(dst) == self.store.state_path:
                raise OSError(errno.EIO, 'state rename fault')
            return real_replace(src, dst)

        with patch.object(os, 'replace', side_effect=interrupted_repair), self.assertRaises(OSError):
            setup.run(True, self.registered)
        attempted = json.loads(self.store.witness_path.read_bytes())['epoch']
        self.assertGreater(attempted, json.loads(witness_before)['epoch'])
        self.assertEqual(self.store.state_path.read_bytes(), broken)
        [diagnostic] = self.store.root.glob('state.json.broken.*')
        self.assertEqual(diagnostic.read_bytes(), broken)

        self.assertEqual(setup.run(True, self.registered), 0)
        state = self.store.state()
        self.assertEqual((state['mode'], state['epoch']), ('stopped', attempted + 1))
        self.assertEqual(diagnostic.read_bytes(), broken)
        self.assertEqual(len(self.brought_up), 1)

    def test_setup_apply_finishes_interrupted_train_fresh_prefix(self):
        import secrets
        fresh_root = self.root / 'fresh-admin'
        fresh_anchor = self.root / 'fresh-anchor/instance'
        for name in st.FRESH_SKELETON_DIRS:
            (fresh_root / name).mkdir(parents=True, exist_ok=True)
        fresh_anchor.parent.mkdir(parents=True, exist_ok=True)
        fresh_store = st.Store(fresh_root, fresh_anchor)
        meta = {'schema': st.SCHEMA, 'instance': secrets.token_hex(16), 'created_at': c.iso_now().isoformat()}
        st.write_atomic(fresh_store.meta_path, st.canonical(meta))
        st.write_atomic(fresh_anchor, (meta['instance'] + '\n').encode())

        def bring_up_fresh(by):
            self.brought_up.append(by)
            fresh_store.update_state(lambda s_: s_.update(setup={'by': by, 'release': {'version': '5.0.116'}}, mode='normal'))
            return {'set_up': True}

        with patch.object(setup, 'store', return_value=fresh_store), \
                patch.object(setup, 'bring_up', side_effect=bring_up_fresh):
            self.assertEqual(setup.run(False, self.registered), 0)
            self.assertFalse(fresh_store.state_path.exists())
            self.assertEqual(setup.run(True, self.registered, by='owner-ssh session 5'), 0)
        self.assertEqual(fresh_store.meta()['instance'], meta['instance'])
        self.assertFalse(fresh_store.foreign())
        self.assertTrue(fresh_store.state()['setup'])

    def test_repair_refuses_foreign_ambiguous_tampered_and_still_unreadable_evidence(self):
        import errno
        import secrets
        # 1. Foreign anchor
        self._run_real_setup_and_stop(with_activation_journal=True)
        self.store.state_path.unlink()
        orig_anchor = self.store.anchor.read_bytes()
        st.write_atomic(self.store.anchor, (secrets.token_hex(16) + '\n').encode())
        with self.assertRaises(st.ControlStateError) as e:
            setup.run(True, self.registered)
        self.assertEqual(e.exception.reason, 'foreign')
        self.assertFalse(self.store.state_path.exists())
        st.write_atomic(self.store.anchor, orig_anchor)

        # 2. Missing control-epoch.json witness (pub/status.json alone cannot prove epoch ceiling)
        witness_path = self.store.witness_path
        orig_witness = witness_path.read_bytes()
        witness_path.unlink()
        with self.assertRaises(st.ControlStateError) as e:
            setup.run(True, self.registered)
        self.assertEqual(e.exception.reason, 'ambiguous')
        self.assertFalse(self.store.state_path.exists())
        # Foreign control-epoch.json witness refuses.
        foreign_witness = json.loads(orig_witness)
        foreign_witness['instance'] = secrets.token_hex(16)
        st.write_atomic(witness_path, st.canonical(foreign_witness))
        with self.assertRaises(st.ControlStateError) as e:
            setup.run(True, self.registered)
        self.assertEqual(e.exception.reason, 'foreign')
        self.assertFalse(self.store.state_path.exists())
        st.write_atomic(witness_path, orig_witness)

        # 3. Conflicting activation.json (running / incomplete)
        journal_path = self.store.root / 'activation.json'
        orig_journal = journal_path.read_bytes()
        bad_journal = json.loads(orig_journal)
        bad_journal['state'] = 'running'
        st.write_atomic(journal_path, st.canonical(bad_journal))
        with self.assertRaises(st.ControlStateError) as e:
            setup.run(True, self.registered)
        self.assertEqual(e.exception.reason, 'ambiguous')
        self.assertFalse(self.store.state_path.exists())
        st.write_atomic(journal_path, orig_journal)

        os.chmod(witness_path, 0o666)
        with self.assertRaises(st.ControlStateError) as e:
            setup.run(True, self.registered)
        self.assertEqual(e.exception.reason, 'invalid')
        self.assertFalse(self.store.state_path.exists())
        os.chmod(witness_path, 0o600)

        # 6. Symlink at state.json refuses without replacing symlink
        self.store.state_path.symlink_to(self.root / 'nowhere')
        with self.assertRaises(st.ControlStateError):
            setup.run(True, self.registered)
        self.assertTrue(self.store.state_path.is_symlink())
        self.store.state_path.unlink()

        # 7. Still-unreadable state.json (EIO and EAGAIN) refuses and preserves needs_check on EAGAIN
        st.write_atomic(self.store.state_path, b'{}')
        real_open = os.open
        for err_no, expect_check in ((errno.EIO, False), (errno.EAGAIN, True)):
            with self.subTest(errno=err_no):
                def fail_state_open(path, *args, **kwargs):
                    if pathlib.Path(path) == self.store.state_path:
                        raise OSError(err_no, 'injected fault')
                    return real_open(path, *args, **kwargs)
                with patch.object(st.os, 'open', side_effect=fail_state_open):
                    with self.assertRaises(st.ControlStateError) as e:
                        setup.run(True, self.registered)
                self.assertEqual(e.exception.needs_check, expect_check)
                self.assertEqual(self.store.state_path.read_bytes(), b'{}')

        # 8. Wrong file ownership on protected evidence refuses repair (never weakens ownership checks)
        self.store.state_path.unlink()
        real_fstat = os.fstat
        def wrong_uid_fstat(fd):
            res = real_fstat(fd)
            return os.stat_result((res.st_mode, res.st_ino, res.st_dev, res.st_nlink, res.st_uid + 1,
                                   res.st_gid, res.st_size, res.st_atime, res.st_mtime, res.st_ctime))
        with patch.object(st.os, 'fstat', side_effect=wrong_uid_fstat):
            with self.assertRaises(st.ControlStateError) as e:
                setup.run(True, self.registered)
        self.assertEqual(e.exception.reason, 'invalid')
        self.assertFalse(self.store.state_path.exists())

    def test_real_activation_writer_then_stop_then_missing_state_repairs_via_setup_apply(self):
        """Real Activation.activate() writer + Admin.stop() + unlink state.json -> setup apply repairs cleanly."""
        import om_admin_activate as act
        import om_hermes_paths as hp
        from test_admin_activate import BOT, RELEASE, FakeHermes

        keys = self.root / 'keys'
        keys.mkdir(mode=0o700)
        tg_env = keys / 'telegram.env'
        tg_env.write_text('TELEGRAM_BOT_TOKEN=' + BOT + '\n')
        os.chmod(tg_env, 0o600)
        units = self.root / 'act-units'
        units.mkdir()
        for unit in (act.RELAY_UNIT, *act.SOCKETS, act.RECONCILE, hp.ENV_PATH_UNIT):
            (units / unit).write_text('[Unit]\n')
        hermes = FakeHermes()
        status = {'ok': True, 'upstream': 'ok', 'token': 'ok', 'identity': 'ok', 'custody': 'relay-only'}

        def real_bring_up(by):
            self.brought_up.append(by)
            activation = act.Activation(
                self.store, systemctl=lambda *a: None, hermes=hermes,
                relay_status=lambda: dict(status), probe=lambda: {'verdict': 'PASS', 'checks': []},
                gateway_env=lambda: hashlib.sha256(hermes.token.encode()).hexdigest(),
                notice=lambda m: None, sleep=lambda sec: None, unit_dir=units, is_root=lambda: True)
            return activation.activate(by=by)

        with patch.object(act, 'TELEGRAM_DIR', self.root / 'telegram'), \
                patch.object(act, 'BOT_TOKEN', self.root / 'telegram/bot-token'), \
                patch.object(act, 'CLIENT_TOKEN', self.root / 'telegram/client-token'), \
                patch.object(act, 'EXPOSED', self.root / 'telegram/exposed-sha256'), \
                patch.object(act, '_installed_release', return_value=dict(RELEASE)), \
                patch.object(hp, 'TELEGRAM_ENV', tg_env), \
                patch.object(setup, 'bring_up', side_effect=real_bring_up):
            self.assertEqual(setup.run(True, self.registered, by='owner-ssh session 1'), 0)

        self.assertTrue((self.store.root / 'activation.json').is_file())
        journal = json.loads((self.store.root / 'activation.json').read_text())
        self.assertEqual(journal['state'], 'done')
        admin = adm.Admin(self.store, registered=self.registered, relay=lambda r: {'ok': True})
        admin.stop('owner-ssh', 'stop after real activation')
        stopped_epoch = self.store.state()['epoch']
        self.assertGreaterEqual(stopped_epoch, 3)
        original_setup = self.store.state()['setup']

        self.store.state_path.unlink()
        with patch('os.geteuid', return_value=0), \
                patch.object(acli, '_store', return_value=self.store), \
                patch.object(adm, 'owner_principal', return_value={'kind': 'owner', 'peer': 'owner', 'session': '2'}), \
                patch.object(c, 'config', return_value={'repos': self.registered}):
            self.assertEqual(acli.main(['setup', 'apply']), 0)
            self.assertEqual(acli.main(['status']), 0)
        repaired = self.store.state()
        self.assertEqual(repaired['mode'], 'stopped')
        self.assertEqual(repaired['epoch'], stopped_epoch + 1)
        self.assertEqual(repaired['setup']['journal'], journal['id'])
        self.assertEqual({key: repaired['setup'][key] for key in original_setup}, original_setup)
        self.assertEqual(repaired['monitoring'], {'state': 'active'})
        self.assertEqual(len(self.brought_up), 1)

    def test_repair_after_failed_stop_and_resume_publications_never_reuses_in_memory_epoch(self):
        """Real set_mode Stop+Resume with failed pub/status.json publications cannot cause epoch reuse after repair."""
        import errno
        self._run_real_setup_and_stop(with_activation_journal=True)
        # Resume once cleanly so we start in normal mode with a published epoch.
        admin = adm.Admin(self.store, registered=self.registered, relay=lambda r: {'ok': True})
        admin.resume('owner-ssh session 1', 'healthy resume')
        published_epoch = json.loads((self.store.pub / 'status.json').read_text())['epoch']
        self.assertEqual(self.store.state()['epoch'], published_epoch)

        # Fail all pub/status.json writes during real Store.set_mode Stop and Resume commits.
        real_write = st.write_atomic
        pub_status = self.store.pub / 'status.json'
        def fail_pub_write(path, *args, **kwargs):
            if pathlib.Path(path) == pub_status:
                raise OSError(errno.EIO, 'simulated pub/status.json failure')
            return real_write(path, *args, **kwargs)

        with patch.object(st, 'write_atomic', side_effect=fail_pub_write):
            stopped = self.store.set_mode('stopped', by='owner-ssh', reason='stop with failed publish')
            resumed = self.store.set_mode('normal', by='owner-ssh', reason='resume with failed publish')
        in_memory_epoch = resumed['epoch']
        self.assertEqual(stopped['epoch'], published_epoch + 1)
        self.assertEqual(in_memory_epoch, published_epoch + 2)
        # pub/status.json is still stale at published_epoch, and no op/card exists for in_memory_epoch.
        self.assertEqual(json.loads(pub_status.read_text())['epoch'], published_epoch)

        # Now state.json disappears while a verified request holds in_memory_epoch in memory.
        self.store.state_path.unlink()
        with patch('os.geteuid', return_value=0), \
                patch.object(acli, '_store', return_value=self.store), \
                patch.object(adm, 'owner_principal', return_value={'kind': 'owner', 'peer': 'owner', 'session': '3'}), \
                patch.object(c, 'config', return_value={'repos': self.registered}):
            self.assertEqual(acli.main(['setup', 'apply']), 0)

        repaired = self.store.state()
        self.assertEqual(repaired['mode'], 'stopped')
        self.assertEqual(repaired['epoch'], in_memory_epoch + 1)

        # Future owner resume advances past repaired epoch and NEVER reuses in_memory_epoch.
        admin.resume('owner-ssh session 3', 'post-repair owner resume')
        post_resume = self.store.state()
        self.assertEqual(post_resume['mode'], 'normal')
        self.assertEqual(post_resume['epoch'], in_memory_epoch + 2)
        self.assertGreater(post_resume['epoch'], in_memory_epoch)
        # An operation bound to the earlier in-memory epoch is refused after resume.
        cap = caps.get('dev.unit.start')
        stale_op = {'id': 'op-123456789abc', 'capability': 'dev.unit.start', 'args': {'unit': 'om-project-audit.service'},
                    'epoch': in_memory_epoch, 'initiator': {'kind': 'hermes'}, 'state': 'planned'}
        with self.assertRaises(adm.Refusal) as e:
            admin.effect_binding(stale_op, cap, locked=True)
        self.assertEqual(e.exception.code, 'epoch')


class DeriveOwnerGithubUserTests(unittest.TestCase):
    def _derive_with_login(self, login, github_id=4242, *, linux_user='alex', github_user='alex-dev'):
        payload = {'login': login, 'id': github_id}
        hosts_bytes = (
            f'github.com:\n    oauth_token: {FAKE_GH}\n    user: {github_user}\n'
            f'    git_protocol: https\n'
        ).encode()
        with patch.object(c, 'OWNER', linux_user), patch.object(c, 'GITHUB_USER', github_user), \
                patch.object(c, 'uidgid', return_value=(1000, 1000)), \
                patch.object(cred, 'open_owned', return_value=hosts_bytes), \
                patch('om_admin_exec.opener', return_value=Mock(open=Mock())), \
                patch('om_admin_exec.gh', return_value=(200, {}, payload)):
            return setup.derive_owner()

    def test_derive_owner_binds_exact_github_user_and_shows_github_spelling_on_case_mismatch(self):
        bound = self._derive_with_login('alex-dev', 9001)
        self.assertEqual(bound, {'login': 'alex-dev', 'github_id': 9001})

        # Linux name that differs from configured github_user is refused.
        with self.assertRaises(setup.Skip) as linux_err:
            self._derive_with_login('alex', 9001)
        self.assertIn('alex', str(linux_err.exception))
        self.assertIn('alex-dev', str(linux_err.exception))

        # Case mismatch is refused (exact comparison), showing GitHub's exact spelling so settings can be fixed.
        with self.assertRaises(setup.Skip) as case_err:
            self._derive_with_login('Alex-Dev', 9001)
        self.assertIn('Alex-Dev', str(case_err.exception))
        self.assertIn('alex-dev', str(case_err.exception))

        # Another GitHub account is refused.
        with self.assertRaises(setup.Skip) as other_err:
            self._derive_with_login('someone-else', 9001)
        self.assertIn('someone-else', str(other_err.exception))

        # Non-int github_id stays refused.
        for bad_id in (True, '9001', None):
            with self.subTest(github_id=bad_id), self.assertRaises(setup.Skip):
                self._derive_with_login('alex-dev', bad_id)

        # Same-name parity when Linux and GitHub names match.
        self.assertEqual(
            self._derive_with_login('j3w1', 4242, linux_user='j3w1', github_user='j3w1'),
            {'login': 'j3w1', 'github_id': 4242},
        )

    def test_placement_keeps_linux_owner_not_github_user(self):
        with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'):
            entry = setup.placement('github-native', 'file', pathlib.Path('/home/alex/.config/gh/hosts.yml'))
        self.assertEqual(entry['owner'], 'alex')

    def test_derive_owner_shows_stored_hosts_spelling_on_case_mismatch_without_exposing_token(self):
        hosts_bytes = (
            'github.com:\n'
            '    users:\n'
            '        Alex-Dev:\n'
            f'            oauth_token: {FAKE_GH}\n'
            '    git_protocol: https\n'
            f'    oauth_token: {FAKE_GH}\n'
            '    user: Alex-Dev\n'
        ).encode()
        gh_mock = Mock()
        with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'), \
                patch.object(c, 'uidgid', return_value=(1000, 1000)), \
                patch.object(cred, 'open_owned', return_value=hosts_bytes), \
                patch('om_admin_exec.opener', return_value=Mock(open=Mock())), \
                patch('om_admin_exec.gh', gh_mock):
            with self.assertRaises(setup.Skip) as err:
                setup.derive_owner()
        msg = str(err.exception)
        self.assertIn('Alex-Dev', msg)
        self.assertIn('alex-dev', msg)
        self.assertNotIn(FAKE_GH, msg)
        gh_mock.assert_not_called()

        # Multiple users (block or inline mapping) must stay on the generic refusal without case guidance.
        for extra_user in (
            f'        other-user:\n            oauth_token: {FAKE_GH}\n',
            '        other-user: {}\n',
        ):
            multi_hosts = (
                'github.com:\n'
                '    users:\n'
                '        Alex-Dev:\n'
                f'            oauth_token: {FAKE_GH}\n'
                + extra_user +
                f'    oauth_token: {FAKE_GH}\n'
                '    user: Alex-Dev\n'
            ).encode()
            with self.subTest(extra_user=extra_user.strip()), \
                    patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'), \
                    patch.object(c, 'uidgid', return_value=(1000, 1000)), \
                    patch.object(cred, 'open_owned', return_value=multi_hosts), \
                    patch('om_admin_exec.gh', gh_mock):
                with self.assertRaises(setup.Skip) as err:
                    setup.derive_owner()
            self.assertNotIn('exact case required', str(err.exception))
            self.assertNotIn(FAKE_GH, str(err.exception))
            gh_mock.assert_not_called()


if __name__ == '__main__':
    unittest.main()
