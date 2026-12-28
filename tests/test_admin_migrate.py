"""The 4.0.0 migration (om_admin_setup.migrate), mocked: a 3.2.1-shaped installation (policy with the
approval-model keys, a catalog with per-capability credential lists, a store that recorded an activation,
Hermes's per-project lists and the relay's card record) is converted in place, keeps everything else,
and a second run changes nothing. Every path is a temporary file; nothing of this machine is read."""
import support  # noqa: F401
import base64
import copy
import hashlib
import json
import os
import pathlib
import stat
import tempfile
import unittest
from unittest.mock import patch

import om_admin as adm
import om_admin_setup as setup
import om_admin_store as st
import om_hermes_paths as hp
import om_secrets as s
import om_secrets_setup
import om_telegram_relay as relay
from test_secrets_admission import v3

KEY = 'ssh-ed25519 ' + base64.b64encode(b'\0\0\0\x0bssh-ed25519\0\0\0\x20' + bytes(range(32))).decode()
EDGE = {'address': '198.51.100.50', 'host_key': KEY, 'user': adm.c.OWNER}
ret = {'checkout': 'project.example.com', 'commit': 'a' * 40}
OWNER = {'login': adm.c.GITHUB_USER, 'github_id': 4242}
REGISTERED = ['project.example.com', 'os', 'pod']
BOOTSTRAP = {'clientId': 'synthetic', 'clientSecret': 'synthetic'}
#: /etc/om/admin.json as 3.2.1 wrote it.
POLICY_321 = {'schema_version': 1, 'repos': 'registered', 'extra_repos': [], 'routine_repair': ['dev.unit.start'],
              'objective_projects': ['os'], 'card_ttl_minutes': 30, 'envelope_max_hours': 24,
              'edge': EDGE, 'ret': ret}
ACTIVATION = {'at': '2026-09-20T10:00:00+00:00', 'by': 'owner-ssh session 7', 'journal': 'a1b2c3d4e5f6',
              'release': {'version': '3.2.1', 'source_commit': 'b' * 40},
              'gate_review': {'path': f'{adm.c.HOME}/evidence/os/issue-62/REVIEW.md', 'sha256': 'c' * 64}}


def catalog_321():
    """The secrets catalog as 3.2.1 kept it: placements and admin aliases listed their capabilities."""
    data = v3()
    data['native_placements']['github-native']['admitted_capabilities'] = ['github.issue.comment', 'git.push']
    data['native_placements']['gateway-key']['admitted_capabilities'] = ['edge.health']
    data['aliases']['ops-admin']['capabilities'] = ['owner.exec']
    return data


class Migration(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = pathlib.Path(t.name)
        (self.root / 'etc').mkdir()
        self.policy = self.root / 'etc/admin.json'
        self.settings = self.root / 'etc/hermes.json'
        self.relay_state = self.root / 'om-telegram'
        self.relay_state.mkdir()
        self.units = self.root / 'units'
        self.units.mkdir()
        for name in setup.ADMIN_UNITS_NOW + setup.ADMIN_UNITS_AT_BOOT + (setup.MONITOR_TIMER, setup.HERMES_BROKER_SOCKET):
            (self.units / name).write_text('[Unit]\n')
        self.store = st.Store(self.root / 'admin', self.root / 'anchor/instance')
        self.store.init()
        self.catalog, self.bootstrap, self.transactions = catalog_321(), dict(BOOTSTRAP), []
        self.owner = dict(OWNER)
        for p in (patch.object(adm, 'POLICY', self.policy), patch.object(hp, 'SETTINGS', self.settings),
                  patch.object(relay, 'STATE', self.relay_state), patch.object(setup, 'store', return_value=self.store),
                  patch.object(setup, 'ADMIN_UNIT_DIR', self.units),
                  patch.object(setup, 'admin_systemctl', return_value=(0, '')),
                  patch.object(setup, 'derive_owner', side_effect=self.derive_owner),
                  patch.object(adm.c, 'config', return_value={'repos': REGISTERED}),
                  patch.object(s, 'protected_json', side_effect=self.protected),
                  patch.object(om_secrets_setup, 'transact', side_effect=self.transact)):
            p.start()
            self.addCleanup(p.stop)

    # ---- a 3.2.1 machine ----

    def install_321(self, mode='observe-only', activation=ACTIVATION):
        self.policy.write_text(json.dumps(POLICY_321, indent=2) + '\n')
        os.chmod(self.policy, 0o644)
        state = {'schema': 1, 'activation': copy.deepcopy(activation), 'mode': mode, 'epoch': 7,
                 'monitoring': {'state': 'active', 'since': '2026-09-20T10:05:00+00:00', 'by': 'activation a1b2c3d4e5f6'},
                 'history': [{'at': '2026-09-20T10:00:00+00:00', 'field': 'activation', 'to': 'active', 'by': 'owner-ssh',
                              'reason': 'activated'}]}
        st.write_atomic(self.store.state_path, st.canonical(state))
        self.settings.write_text(json.dumps({'telegram_enabled': True, 'telegram_user_id': '5550001',
                                             'edit_projects': ['os'], 'handoff_projects': ['pod'],
                                             'model': 'synthetic-model'}, indent=2) + '\n')
        os.chmod(self.settings, 0o640)
        (self.relay_state / 'cards.json').write_text('{"cards": {"op-0123456789ab": {"message_id": 41}}}\n')
        (self.relay_state / 'ingress.json').write_text('{"messages": []}\n')

    def derive_owner(self):
        if isinstance(self.owner, Exception):
            raise self.owner
        return dict(self.owner)

    def protected(self, path, private=False):
        if path == s.CONFIG:
            if self.catalog is None:
                raise FileNotFoundError(path)
            return copy.deepcopy(self.catalog)
        if path == s.BOOTSTRAP:
            if self.bootstrap is None:
                raise FileNotFoundError(path)
            return dict(self.bootstrap)
        raise AssertionError('the migration reads no other protected file: ' + str(path))

    def transact(self, data, apply=False):
        self.assertTrue(apply)
        s.checked_catalog(data['catalog'])          # the real transaction validates first
        self.transactions.append(data)
        self.catalog = copy.deepcopy(data['catalog'])
        return {}

    def snapshot(self):
        files = [self.policy, self.settings, self.store.state_path, *sorted(self.relay_state.iterdir())]
        return {str(p): p.read_bytes() for p in files if p.exists()}, copy.deepcopy(self.catalog)

    def migrate(self):
        return setup.migrate(REGISTERED)


class MigrateTests(Migration):
    def test_a_321_installation_is_converted_in_place_and_a_second_run_changes_nothing(self):
        self.install_321()
        changed = self.migrate()
        self.assertEqual(sorted(changed), sorted(['policy', 'catalog', 'store setup', 'store mode', 'hermes settings',
                                                  'relay cards', 'store activation key removed']))
        before = self.snapshot()
        self.assertEqual(self.migrate(), [])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(self.transactions), 1)

    def test_setup_has_no_advisor_step_and_leaves_old_records_unchanged(self):
        import om_roles_thin as rt
        records = rt.RoleRecords(self.store)
        records.root.mkdir(parents=True)
        for role, project, old in (('director', None, {'advisor_enabled': False}),
                                   ('lead', 'project.example.com', {'advisor_enabled': False, 'advisor_choice': adm.c.OWNER}),
                                   ('lead', 'os', {'advisor_enabled': True}), ('lead', 'pod', {})):
            records.change(role, project, lambda r: None, create=dict(
                rt.placement(role, project), schema=rt.SCHEMA, state='parked', **old))
        stray = records.root / 'a-stray.json'
        stray.write_text(json.dumps({'schema': rt.SCHEMA, 'role': 'hermes-director', 'advisor_enabled': False}))
        before = {path.name: path.read_bytes() for path in records.root.glob('*.json')}
        self.assertEqual(len(before), 5)
        self.assertEqual([line for line in self.migrate() if 'advisor' in line], [])
        self.assertEqual({path.name: path.read_bytes() for path in records.root.glob('*.json')}, before)
        self.assertEqual(self.migrate(), [])                                  # once

    def test_the_policy_loses_the_approval_model_and_ret_keeps_edge_and_binds_the_owner(self):
        self.install_321()
        self.migrate()
        policy = json.loads(self.policy.read_text())
        self.assertEqual(policy, {'schema_version': 1, 'edge': EDGE, 'owner': OWNER})
        for key in adm.RETIRED_POLICY_KEYS:
            self.assertNotIn(key, policy)
        self.assertEqual(adm.validate_policy(policy, REGISTERED)['owner'], OWNER)
        self.assertEqual(stat.S_IMODE(self.policy.stat().st_mode), 0o644)
        self.assertNotIn('ret', adm.read_policy(REGISTERED))

    def test_an_owner_github_cannot_confirm_now_is_left_for_setup_and_the_retired_keys_still_go(self):
        self.install_321()
        self.owner = setup.Skip('GitHub did not answer who the gh login is (URLError).')
        changed = self.migrate()
        self.assertIn('policy', changed)
        self.assertTrue(any(line.startswith('warning: policy:') and 'setup apply' in line for line in changed),
                        'a missing owner is a warning naming the owner\'s step, never "done"')
        policy = json.loads(self.policy.read_text())
        self.assertEqual(policy, {'schema_version': 1, 'edge': EDGE})
        again = self.migrate()                              # still nothing to bind: nothing changes, it still says so
        self.assertEqual([line for line in again if not line.startswith('warning: ')], [])
        self.assertEqual(len(again), 1)
        self.owner = dict(OWNER)
        self.assertEqual(self.migrate(), ['policy'])        # the next release (or setup) binds it
        self.assertEqual(json.loads(self.policy.read_text())['owner'], OWNER)

    def test_one_steps_failure_is_a_warning_and_never_stops_the_others(self):
        self.install_321()
        with patch.object(setup, 'migrate_catalog', side_effect=OSError('disk full')):
            changed = self.migrate()
        self.assertIn('warning: catalog: OSError: disk full', changed)
        for done in ('store setup', 'hermes settings', 'relay cards', 'policy'):
            self.assertIn(done, changed)
        self.assertEqual(self.migrate(), ['catalog'], 'the next run finishes what failed')

    def test_before_the_migration_readers_refuse_the_321_files_and_a_release_finds_them(self):
        # 4.1.0 deleted the compat:4.0 readers: retired_keys names what is left, and a release migrates it first
        # or refuses to install (om_release.retired_preflight).
        import om_hermes_paths as hp
        self.install_321()
        found = setup.retired_keys()
        self.assertEqual(len(found), 3, found)
        self.assertIn('objective_projects', found[0])
        with self.assertRaises((adm.Refusal, ValueError)):
            adm.read_policy(['project.example.com', 'os'])
        with self.assertRaises(ValueError):
            hp.validate_settings({'edit_projects': ['os']})
        self.migrate()
        self.assertEqual(setup.retired_keys(), [])
        policy = adm.read_policy(['project.example.com', 'os'])
        self.assertEqual(policy['edge'], EDGE)
        self.assertNotIn('ret', policy)

    def test_observe_only_becomes_a_recorded_stop_that_only_a_later_owner_message_resumes(self):
        import om_admin as adm_
        self.install_321(mode='observe-only')
        self.migrate()
        state = self.store.state()
        stops = [h for h in state['history'] if h.get('field') == 'mode' and h.get('to') == 'stopped']
        self.assertEqual((state['mode'], stops[-1]['by']), ('stopped', '4.0.0 migration'))
        admin = adm_.Admin(self.store, registered=['project.example.com', 'os'],
                           relay=lambda req: {'ok': True, 'message': {'update_id': 7, 'date': 1, 'message_id': 3,
                                                                      'kind': 'message', 'text_sha256': 'a' * 64}})
        with patch.object(adm_, 'owner_telegram_id', return_value='1'):
            with self.assertRaises(adm_.Refusal) as e:            # a message from before the migration
                admin.resume_source({'kind': 'telegram'}, {'kind': 'hermes-gateway', 'peer': 'hermes', 'unit': 'x'})
        self.assertEqual(e.exception.code, 'source')

    def test_an_accepted_owner_is_never_replaced(self):
        self.install_321()
        accepted = dict(POLICY_321, owner={'login': adm.c.GITHUB_USER, 'github_id': 1111})
        self.policy.write_text(json.dumps(accepted))
        self.migrate()
        self.assertEqual(json.loads(self.policy.read_text())['owner'], accepted['owner'])

    def test_the_catalog_loses_every_capability_list_and_keeps_everything_else(self):
        self.install_321()
        old = catalog_321()
        with self.assertRaises(s.Refusal):          # 4.1.0: the 3.2.1 shape is no longer read
            s.checked_catalog(copy.deepcopy(old))
        self.migrate()
        (data,) = self.transactions
        self.assertEqual(data['bootstrap'], BOOTSTRAP)       # handed back unchanged, never rewritten
        self.assertEqual(data['catalog'], v3())             # exactly the old catalog without the lists
        self.assertIs(s.checked_catalog(self.catalog), self.catalog)
        self.assertEqual(data['catalog']['aliases']['ops-admin']['audience'], 'admin')
        self.assertEqual(data['catalog']['native_placements']['gateway-key']['fingerprint'],
                         old['native_placements']['gateway-key']['fingerprint'])

    def test_a_clean_catalog_no_catalog_or_no_bootstrap_is_left_alone(self):
        for case in ('clean', 'none', 'no bootstrap'):
            with self.subTest(case):
                self.transactions.clear()
                self.catalog = v3() if case == 'clean' else None if case == 'none' else catalog_321()
                self.bootstrap = None if case == 'no bootstrap' else dict(BOOTSTRAP)
                self.assertEqual(setup.migrate_catalog(), [])
                self.assertEqual(self.transactions, [])

    def test_the_stores_activation_becomes_setup_and_observe_only_becomes_stopped(self):
        self.install_321(mode='observe-only')
        self.migrate()
        state = self.store.state()
        self.assertNotIn('activation', state)
        self.assertEqual(state['setup'], {k: v for k, v in ACTIVATION.items() if k != 'gate_review'})
        self.assertEqual(state['mode'], 'stopped')           # the stricter mode it had: nothing new starts
        self.assertEqual(state['epoch'], 8, 'becoming stopped moves the epoch, like any stop')
        self.assertEqual(state['monitoring']['state'], 'active')
        self.assertEqual(state['history'][0]['reason'], 'activated')     # history is kept
        self.assertTrue(json.loads((self.store.root / 'pub/status.json').read_text())['ready'])

    def test_a_normal_or_stopped_store_keeps_its_mode(self):
        for mode in ('normal', 'stopped'):
            with self.subTest(mode):
                self.install_321(mode=mode)
                changed = self.migrate()
                self.assertNotIn('store mode', changed)
                self.assertEqual(self.store.state()['mode'], mode)
                self.assertEqual(self.store.state()['setup']['journal'], ACTIVATION['journal'])

    def test_a_321_store_that_was_never_activated_is_not_set_up(self):
        self.install_321(mode='stopped', activation=None)
        changed = self.migrate()
        self.assertNotIn('store setup', changed)
        state = self.store.state()
        self.assertNotIn('activation', state)
        self.assertEqual((state.get('setup'), state['mode']), (None, 'stopped'))
        admin = adm.Admin(self.store, registered=REGISTERED, relay=lambda r: {'ok': True})
        self.assertFalse(admin.ready())                       # setup's bring-up is still the owner's step

    def test_a_migrated_store_is_ready_for_the_owners_instructions(self):
        self.install_321(mode='normal')
        self.migrate()
        admin = adm.Admin(self.store, registered=REGISTERED, relay=lambda r: {'ok': True})
        self.assertTrue(admin.ready())

    def test_hermes_settings_lose_the_per_project_lists_and_keep_the_rest(self):
        self.install_321()
        self.migrate()
        settings = json.loads(self.settings.read_text())
        self.assertEqual(settings, {'telegram_enabled': True, 'telegram_user_id': '5550001', 'model': 'synthetic-model'})
        self.assertEqual(stat.S_IMODE(self.settings.stat().st_mode), 0o640)
        self.assertEqual(setup.migrate_hermes_settings(), [])

    def test_the_relays_card_record_goes_and_its_other_state_stays(self):
        self.install_321()
        self.migrate()
        self.assertFalse((self.relay_state / 'cards.json').exists())
        self.assertEqual((self.relay_state / 'ingress.json').read_text(), '{"messages": []}\n')

    def test_a_machine_without_a_policy_or_hermes_settings_gets_no_new_files(self):
        self.catalog = None
        self.assertEqual(self.migrate(), [])
        self.assertFalse(self.policy.exists())
        self.assertFalse(self.settings.exists())
        self.assertEqual(self.store.state()['setup'], None)

    def test_operation_history_survives_the_migration(self):
        self.install_321()
        old = self.store.create({'capability': 'github.issue.comment', 'class': 'M', 'args': {}, 'state': 'succeeded'})
        self.migrate()
        self.assertEqual(self.store.read(old['id'])['state'], 'succeeded')

    def test_3x_operations_left_waiting_for_a_card_or_a_start_end_and_never_hold_an_instruction(self):
        self.install_321()
        made = {}
        for state in ('awaiting-approval', 'approved'):
            op = self.store.create({'capability': 'github.issue.comment', 'class': 'M', 'args': {}, 'state': 'requested'})
            path = self.store.path_of(op['id'])      # written by 3.x: states 4.0.0 never enters
            data = __import__('json').loads(path.read_text())
            data['state'] = state
            path.write_text(__import__('json').dumps(data))
            made[state] = op['id']
        changed = self.migrate()
        self.assertEqual(self.store.read(made['awaiting-approval'])['state'], 'expired')
        self.assertEqual(self.store.read(made['approved'])['state'], 'interrupted')
        self.assertIn('ended ' + made['approved'], changed)
        self.assertEqual(self.store.open_ops(), [])
        self.assertEqual(self.migrate(), [])


class StoreChangeReportTests(Migration):
    def test_current_store_migration_does_not_write_or_publish(self):
        paths = (self.store.state_path, self.store.pub / 'status.json')
        before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths]
        with patch.object(self.store, 'update_state', side_effect=AssertionError('unconditional writer')), \
                patch.object(self.store, 'publish', wraps=self.store.publish) as publish:
            self.assertEqual(setup.migrate_store(), [])
        self.assertEqual([(p.read_bytes(), p.stat().st_mtime_ns) for p in paths], before)
        publish.assert_not_called()

    def test_every_store_state_mutation_is_reported(self):
        cases = (
            ({'activation': ACTIVATION}, ['store setup', 'store activation key removed']),
            ({'activation': None}, ['store activation key removed']),
            ({'activation': {}, 'setup': {'by': adm.c.OWNER}}, ['store activation key removed']),
            ({'activation': ACTIVATION, 'setup': {'by': adm.c.OWNER}}, ['store activation key removed']),
            ({'mode': 'observe-only'}, ['store mode']),
            ({'history': [{'number': n} for n in range(201)]}, ['store rewritten']),
        )
        for delta, expected in cases:
            with self.subTest(delta=delta):
                state = dict(self.store.default_state(), **copy.deepcopy(delta))
                st.write_atomic(self.store.state_path, st.canonical(state))
                before = self.store.state_path.read_bytes()
                self.assertEqual(setup.migrate_store(), expected)
                self.assertNotEqual(self.store.state_path.read_bytes(), before)
                self.assertLessEqual(len(self.store.state()['history']), 200)
                self.assertEqual(setup.migrate_store(), [])
        self.assertEqual(self.store.state()['history'][0], {'number': 1})

    def test_recanonicalization_and_an_absent_history_are_reported_as_rewrites(self):
        for missing_history in (False, True):
            with self.subTest(missing_history=missing_history):
                state = self.store.default_state()
                if missing_history:
                    del state['history']
                self.store.state_path.write_text(json.dumps(state, indent=2) + '\n')
                self.assertEqual(setup.migrate_store(), ['store rewritten'])
                self.assertEqual(self.store.state_path.read_bytes(), st.canonical(self.store.default_state()))
                self.assertEqual(setup.migrate_store(), [])

    def test_only_ended_operations_are_reported_without_rewriting_control_state(self):
        ids = []
        for old in ('awaiting-approval', 'approved'):
            op = self.store.create({'capability': 'github.issue.comment', 'state': 'requested'})
            op['state'] = old
            st.write_atomic(self.store.path_of(op['id']), st.canonical(op))
            ids.append(op['id'])
        before = (self.store.state_path.read_bytes(), self.store.state_path.stat().st_mtime_ns)
        self.assertEqual(sorted(setup.migrate_store()), sorted('ended ' + ident for ident in ids))
        self.assertEqual((self.store.state_path.read_bytes(), self.store.state_path.stat().st_mtime_ns), before)
        self.assertEqual(self.store.read(ids[0])['state'], 'expired')
        self.assertEqual(self.store.read(ids[1])['state'], 'interrupted')
        self.assertEqual(setup.migrate_store(), [])


class MigrationFileContractTests(unittest.TestCase):
    def test_other_five_steps_report_nothing_and_preserve_all_owned_bytes_on_second_run(self):
        # Real step code and catalog transaction; only root/native boundaries are synthetic.
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            config = root / 'catalog.json'
            bootstrap = root / 'bootstrap.json'
            policy, settings = root / 'admin.json', root / 'hermes.json'
            cards = root / 'cards.json'
            config.write_text(json.dumps(catalog_321()))
            bootstrap.write_text(json.dumps(BOOTSTRAP))
            policy.write_text(json.dumps(POLICY_321))
            settings.write_text(json.dumps({'model': 'synthetic', 'edit_projects': [], 'handoff_projects': []}))
            cards.write_text('{"cards": {}}\n')
            (root / 'ingress.json').write_text('{"messages": []}\n')
            for unit in setup.ADMIN_UNITS_NOW + setup.ADMIN_UNITS_AT_BOOT + (setup.MONITOR_TIMER, setup.HERMES_BROKER_SOCKET):
                (root / unit).write_text('[Unit]\n')
            store = st.Store(root / 'store', root / 'instance')
            store.init()
            store.update_state(lambda state: state.update(setup={'by': adm.c.OWNER}))
            store.owner = 0  # root_owned below reports uid 0, so the state reader's owner check expects it too.

            def protected(path, **kwargs):
                self.assertIn(path, (config, bootstrap))
                return json.loads(path.read_text())

            fstat = os.fstat
            def root_owned(fd):
                info = list(fstat(fd))
                info[4] = 0  # The transaction's lock ownership check, without requiring root.
                return os.stat_result(info)

            native_calls, enabled_units = [], set()
            admin_units = list(setup.ADMIN_UNITS_NOW + setup.ADMIN_UNITS_AT_BOOT)
            def systemctl(*args):
                native_calls.append(args)
                if args[0] in ('is-enabled', 'is-active'):
                    return (0 if args[-1] in enabled_units else 1), ''
                self.assertEqual(args[0], 'enable')
                self.assertEqual(args[1:], ('--now', args[-1]) if args[-1] in setup.ADMIN_UNITS_NOW else (args[-1],))
                enabled_units.add(args[-1])
                return 0, ''

            def enables():
                return sum(1 for call in native_calls if call[0] == 'enable')

            def snapshot():
                return {str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest(),
                                                   p.stat().st_mode, p.stat().st_ino, p.stat().st_mtime_ns)
                        for p in root.rglob('*') if p.is_file()}

            with patch.object(s, 'CONFIG', config), patch.object(s, 'BOOTSTRAP', bootstrap), \
                    patch.object(s, 'protected_json', side_effect=protected), \
                    patch.object(om_secrets_setup, 'directory', side_effect=lambda create: os.open(root, os.O_RDONLY)), \
                    patch.object(os, 'fstat', side_effect=root_owned), \
                    patch.object(om_secrets_setup, 'run') as native, \
                    patch.object(om_secrets_setup, 'transact', wraps=om_secrets_setup.transact) as transact, \
                    patch.object(adm, 'POLICY', policy), patch.object(setup, 'derive_owner', return_value=OWNER), \
                    patch.object(hp, 'SETTINGS', settings), patch.object(relay, 'STATE', root):
                steps = ((setup.migrate_hermes_settings, 'hermes settings'),
                         (setup.migrate_relay_cards, 'relay cards'),
                         (setup.migrate_catalog, 'catalog'),
                         (lambda: setup.migrate_policy(REGISTERED), 'policy'),
                         (lambda: setup.migrate_admin_units(unit_dir=root, systemctl=systemctl,
                                                            state_store=store), 'administration units'))
                for step, label in steps:
                    with self.subTest(step=label):
                        self.assertEqual(step(), admin_units if label == 'administration units' else [label])
                        before = snapshot()
                        calls = (native.call_count, transact.call_count, enables())
                        self.assertEqual(step(), [])
                        self.assertEqual(snapshot(), before)
                        self.assertEqual((native.call_count, transact.call_count, enables()), calls)
                self.assertEqual(transact.call_count, 1)
                self.assertEqual(native.call_count, 4)
                self.assertEqual(enables(), len(admin_units))


if __name__ == '__main__':
    unittest.main()
