"""Mocked exact maintenance input selection; disposable sync database and root-file fixture."""
import contextlib
import copy
import io
import json
import os
import pathlib
import shlex
import tempfile
import unittest
from unittest.mock import call, patch

import support
import ce_core as c
import ce_machine_update as mu
import ce_maintenance_inputs as inputs
from test_admin_dev import DevCase
import ce_admin_fam_dev as dev
import ce_admin_families as families


class ApprovalInputTests(DevCase):
    def test_every_selected_material_input_changes_the_approval_digest(self):
        for field in ('tools', 'npm_locked', 'hermes', 'packages', 'recipes'):
            with self.subTest(field=field):
                saved = copy.deepcopy(self.selected)
                digest = dev.maintenance_facts()['plan_digest']
                target = self.selected if field in ('packages', 'recipes') else self.selected['resolved']
                if field == 'packages':
                    target[field] = dict(target[field], transaction=[['linux', '6.18.56-1', 'c' * 64]])
                else:
                    target[field] = {'changed': 'synthetic'}
                self.assertNotEqual(dev.maintenance_facts()['plan_digest'], digest)
                plan_file = inputs.SNAPSHOTS / 'plans' / (digest.split(':', 1)[1] + '.json')
                doc = json.loads(plan_file.read_text())
                tampered_target = doc['plan']['selected'] if field in ('packages', 'recipes') else doc['plan']['selected']['resolved']
                tampered_target[field] = {'changed': 'synthetic'}
                plan_file.write_text(json.dumps(doc))
                with self.assertRaises(families.PlanError):
                    dev.plan_system_maintain({'plan_digest': digest}, {})
                self.selected = saved


class NativeInputTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = pathlib.Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.kit = self.tmp / 'kit'
        (self.kit / 'templates').mkdir(parents=True)
        (self.kit / 'templates/toolchain.json').write_text('{}')
        (self.kit / 'vendor').mkdir()
        (self.kit / 'vendor/installer.sh').write_text('reviewed')
        self.db = self.tmp / 'sync'
        self.db.mkdir()
        (self.db / 'core.db').write_bytes(b'selected database')
        self.stack.enter_context(patch.object(inputs, 'SYNC_DB', self.db))
        self.stack.enter_context(patch.object(inputs, 'INPUT_OWNER', os.getuid()))
        self.transaction = 'pkg\t1.2.3\t' + 'a' * 64
        self.stack.enter_context(patch.object(c, 'capture', side_effect=self.capture))
        self.fresh_reader = inputs.fresh_packages
        self.stack.enter_context(patch.object(inputs, 'fresh_packages', side_effect=mu.package_inputs))
        self.resolved = {'packages': ['pkg'], 'scope': ['system'], 'role': 'dev',
                         'tools': {'npm': {'tool': '1.2.3'}, 'claude': '9', 'claude_sha256': 'b' * 64},
                         'hermes': {'pin': {'commit': 'c' * 40}}}
        with patch.object(mu, 'plan', return_value=copy.deepcopy(self.resolved)), \
                patch.object(mu, 'resolve_npm_lock', return_value=('manifest', 'exact lock')):
            self.selected = inputs.select(self.kit)
        self.path = self.tmp / 'selected.json'
        self.path.write_text(json.dumps(self.selected))
        self.path.chmod(0o600)

    def capture(self, argv, **kw):
        if argv == ['pacman-conf']:
            return 0, 'resolved pacman config'
        if argv == ['pacman', '-Q']:
            return 0, 'pkg 1.2.2'
        self.assertEqual(argv[:2], ['pacman', '-Sup'])
        return 0, self.transaction

    def test_native_plan_reuses_approved_versions_and_dependency_lock(self):
        with patch.dict(os.environ, {inputs.INPUT_ENV: str(self.path)}), patch.object(mu, 'latest_npm') as latest:
            resolved = mu.plan(self.kit, 'dev', scope={mu.SYSTEM})
        self.assertEqual(resolved, self.selected['resolved'])
        self.assertEqual(resolved['npm_locked']['lock'], 'exact lock')
        latest.assert_not_called()

    def test_a_tools_only_approval_ignores_the_package_database_and_starts_from_the_installed_lock(self):
        # Review of 4.1.5: a codex-only run was refused whenever the package database moved, though no pacman runs.
        only = dict(self.resolved, packages=[], arch_transaction=None, only=['codex'], tools={'npm': {'tool': '1.2.4'}})
        locks = []
        with patch.object(mu, 'plan', return_value=copy.deepcopy(only)) as plan, \
                patch.object(mu, 'installed_npm_lock', return_value='installed lock'), \
                patch.object(mu, 'resolve_npm_lock', side_effect=lambda pkgs, base=None: (locks.append(base), ('m', 'l'))[1]):
            selected = inputs.select(self.kit, {'codex'})
        self.assertEqual(plan.call_args.kwargs['only'], {'codex'})
        self.assertEqual(locks, ['installed lock'])
        self.assertIsNone(selected['packages'])
        (self.db / 'core.db').write_bytes(b'moved since the plan')
        inputs.verify(selected, self.kit)                          # no package is installed, so no refusal
        with self.assertRaisesRegex(ValueError, 'tools-only approval names packages'):
            inputs.verify(dict(selected, packages=self.selected['packages']), self.kit)
        path = self.tmp / 'only.json'; path.write_text(json.dumps(selected)); path.chmod(0o600)
        with patch.dict(os.environ, {inputs.INPUT_ENV: str(path)}):
            self.assertEqual(mu.plan(self.kit, 'dev', scope={mu.SYSTEM}, only={'codex'})['only'], ['codex'])
            with self.assertRaisesRegex(ValueError, 'other tools'):
                mu.plan(self.kit, 'dev', scope={mu.SYSTEM})        # the child must ask for what was approved

    def test_changed_database_recipe_and_transaction_refuse_before_pacman(self):
        inputs.verify(self.selected, self.kit)
        for path in (self.db / 'core.db', self.kit / 'vendor/installer.sh'):
            old = path.read_bytes()
            path.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'changed'):
                inputs.verify(self.selected, self.kit)
            path.write_bytes(old)
        self.transaction = 'pkg\t1.2.4\t' + 'a' * 64
        with self.assertRaisesRegex(ValueError, 'changed'):
            inputs.verify(self.selected, self.kit)

    def test_apply_never_refreshes_and_hook_refuses_database_moved_after_preparation(self):
        with patch.dict(os.environ, {inputs.INPUT_ENV: str(self.path)}):
            argv = mu.approved_pacman(self.kit, self.selected['resolved'])
        self.assertEqual(argv[1], '-Su')
        self.assertNotIn('-Syu', argv)
        hook = next((self.tmp / 'pacman-hooks').glob('*.hook')).read_text()
        self.assertIn('When=PreTransaction\nAbortOnFail', hook)
        (self.db / 'core.db').write_bytes(b'changed between prepare and native transaction')
        with patch.object(mu, 'governed_boundary') as boundary, self.assertRaises(ValueError):
            inputs.hook(self.path, self.kit)
        boundary.assert_not_called()

    def test_artifact_or_dependency_input_changed_in_memory_is_refused(self):
        for field in ('tools', 'npm_locked', 'hermes'):
            changed = copy.deepcopy(self.selected['resolved'])
            changed[field] = {'changed': True}
            with patch.dict(os.environ, {inputs.INPUT_ENV: str(self.path)}), self.assertRaises(ValueError):
                mu.approved_pacman(self.kit, changed)

    def _run_snapshot_transaction(self, *, drift=False, cancel=False):
        snapshot = self.tmp / 'snapshots' / ('a' * 64)
        sync = snapshot / 'sync'
        sync.mkdir(parents=True)
        database = sync / 'core.db'
        database.write_bytes(b'fresh mirror database')
        mutations = []
        expected_boundary_count = 1 if drift else 2

        def native_pacman(executable, argv):
            self.assertEqual(executable, '/usr/bin/pacman')
            hooks = self.path.parent / 'pacman-hooks'
            self.assertEqual(argv, ['pacman', '-Su', '--needed', '--noconfirm', '--hookdir', str(hooks), 'pkg'])
            self.assertEqual(mount.call_args_list, [
                call(['mount', '--bind', str(sync), str(self.db)], check=True),
                call(['mount', '-o', 'remount,bind,ro', str(self.db)], check=True),
            ])
            verify.assert_called_once()
            self.assertEqual(admin.store.read.call_count, 1)
            hook = (hooks / '00-ce-approved-inputs.hook').read_text()
            self.assertIn('Operation=Install\nOperation=Upgrade\nOperation=Remove\nType=Package\nTarget=*\n', hook)
            self.assertIn('When=PreTransaction\nAbortOnFail\n', hook)
            command = shlex.split(hook.split('Exec=', 1)[1])
            self.assertEqual(command[:3], ['/usr/bin/python3', '-I', '-c'])
            self.assertIn('m.hook(sys.argv[1], sys.argv[2])', command[3])
            self.assertEqual(command[4:], [str(self.path), str(self.kit)])
            # Simulate pacman holding its lock and running the hook before applying packages.
            if cancel:
                admin.store.read.return_value = {'state': 'cancel-requested'}
            inputs.hook(*command[4:])
            mutations.append('pkg')

        with patch.object(inputs, 'SNAPSHOTS', snapshot.parent), \
                patch.dict(os.environ, {inputs.INPUT_ENV: str(self.path), 'CE_ADMIN_OPERATION': 'fixture'}), \
                patch.object(inputs, 'verify', wraps=inputs.verify) as verify, \
                patch.object(c, 'require_host') as require_host, \
                patch('ce_stage_d.assert_no_hold'), patch('ce_admin.Admin') as admin_class, \
                patch.object(inputs.os, 'readlink', side_effect=['mnt:[fixture]', 'mnt:[host]']), \
                patch.object(inputs.subprocess, 'run') as mount, \
                patch.object(inputs.os, 'execv', side_effect=native_pacman) as execv:
            admin = admin_class.return_value
            admin.store.read.return_value = {'state': 'running', 'capability': 'dev.system.maintain'}
            selected = copy.deepcopy(self.selected)
            selected['packages'] = dict(mu.package_inputs(['pkg'], dbpath=snapshot), snapshot='a' * 64)
            self.path.write_text(json.dumps(selected))
            argv = mu.approved_pacman(self.kit, selected['resolved'])
            self.assertEqual(argv[:7], ['unshare', '--mount', '--propagation', 'private', '/usr/bin/python3', '-I',
                                        inputs.__file__])
            self.assertEqual(argv[7], 'transact')
            verify.assert_called_once()
            refusal = contextlib.nullcontext()
            if drift:
                database.write_bytes(b'changed snapshot')
                refusal = self.assertRaisesRegex(ValueError, 'selected package database or transaction changed')
            elif cancel:
                refusal = self.assertRaisesRegex(ValueError, 'safe boundary: cancel-requested')
            with refusal:
                inputs.main(argv[7:])
            require_host.assert_called_once_with(c.HOSTS['dev'], root=True)
            execv.assert_called_once()
            self.assertEqual(verify.call_count, 2)
            self.assertEqual(admin.store.read.call_count, expected_boundary_count)
        return mutations

    def test_snapshot_transaction_verifies_only_at_preparation_and_under_native_lock(self):
        self.assertEqual(self._run_snapshot_transaction(), ['pkg'])

    def test_snapshot_drift_after_preparation_is_refused_under_native_lock_before_mutation(self):
        self.assertEqual(self._run_snapshot_transaction(drift=True), [])

    def test_cancellation_before_native_lock_is_refused_by_hook_before_mutation(self):
        self.assertEqual(self._run_snapshot_transaction(cancel=True), [])

    def test_tools_only_never_requests_fresh_package_metadata(self):
        only = dict(self.resolved, packages=[], only=['codex'])
        with patch.object(mu, 'plan', return_value=only), \
                patch.object(inputs, 'fresh_packages', side_effect=AssertionError('no package inspection')), \
                patch.object(mu, 'installed_npm_lock', return_value='lock'), \
                patch.object(mu, 'resolve_npm_lock', return_value=('manifest', 'lock')):
            self.assertIsNone(inputs.select(self.kit, {'codex'})['packages'])

    def test_fresh_transaction_cannot_mount_over_the_host_namespace(self):
        with patch.object(inputs.os, 'readlink', return_value='mnt:[host]'), \
                patch.object(inputs.subprocess, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'private mount namespace'):
                inputs.transact(str(self.path), str(self.kit), str(self.tmp / 'hooks'))
        run.assert_not_called()

    def test_unsafe_snapshot_member_is_refused_before_any_mount(self):
        snapshot = self.tmp / 'snapshots' / ('a' * 64)
        snapshot.mkdir(parents=True)
        sync = snapshot / 'sync'
        sync.mkdir()
        selected = copy.deepcopy(self.selected)
        selected['packages']['snapshot'] = 'a' * 64
        self.path.write_text(json.dumps(selected))
        member = sync / 'core.db'
        for kind in ('writable', 'link', 'directory'):
            if kind == 'writable':
                member.write_bytes(b'unsafe')
                member.chmod(0o666)
            elif kind == 'link':
                member.symlink_to(self.db / 'core.db')
            else:
                member.mkdir()
            with self.subTest(kind=kind), patch.object(inputs, 'SNAPSHOTS', snapshot.parent), \
                    patch.object(inputs.os, 'readlink', side_effect=['mnt:[fixture]', 'mnt:[host]']), \
                    patch.object(inputs.subprocess, 'run') as mount:
                with self.assertRaisesRegex(ValueError, 'member is unsafe'):
                    inputs.transact(str(self.path), str(self.kit), str(self.tmp / 'hooks'))
                mount.assert_not_called()
            member.rmdir() if kind == 'directory' else member.unlink()

    def test_fresh_reader_uses_only_the_installed_root_helper_and_explicit_cache(self):
        snapshot = self.tmp / 'snapshots' / ('a' * 64)
        snapshot.mkdir(parents=True)
        receipt = {'snapshot': 'a' * 64}
        with patch.object(inputs, 'SNAPSHOTS', snapshot.parent), \
                patch.object(c, 'capture', return_value=(0, json.dumps(receipt))) as capture:
            self.assertEqual(self.fresh_reader(['pkg']), receipt)
        argv = capture.call_args.args[0]
        self.assertIn(str(c.INSTALLED / 'lib/ce_maintenance_inputs.py'), argv)
        self.assertNotIn(inputs.__file__, argv)
        self.assertIn('--property=CacheDirectory=ce-dev/package-metadata', argv)
        self.assertFalse(any('disable-sandbox' in argument for argument in argv))

    def test_failed_refresh_has_no_cached_success_fallback(self):
        with patch.object(c, 'capture', return_value=(1, 'fixture mirror unavailable')):
            with self.assertRaisesRegex(ValueError, 'Fresh isolated package metadata inspection failed'):
                self.fresh_reader(['pkg'])

    def test_refresh_targets_only_the_disposable_database(self):
        self.stack.enter_context(patch.object(inputs, 'SNAPSHOTS', self.tmp / 'snapshots'))
        self.stack.enter_context(patch.object(inputs, 'LOCAL_DB', self.tmp / 'local'))
        inputs.LOCAL_DB.mkdir()
        (inputs.LOCAL_DB / 'ALPM_DB_VERSION').write_text('9')
        original = (self.db / 'core.db').read_bytes()
        native = self.capture
        commands = []
        def capture(argv, **kw):
            commands.append(argv)
            if argv[:2] == ['pacman', '-Syup']:
                db = pathlib.Path(argv[argv.index('--dbpath') + 1])
                (db / 'sync/core.db').write_bytes(b'fresh mirror database')
                return 0, self.transaction
            return native(argv, **kw)
        with patch.object(c, 'capture', side_effect=capture):
            selected = inputs.acquire(['pkg'])
        self.assertEqual((self.db / 'core.db').read_bytes(), original)
        refreshed = [argv for argv in commands if argv[:2] == ['pacman', '-Syup']]
        self.assertEqual(len(refreshed), 1)
        self.assertIn('--dbpath', refreshed[0])
        self.assertNotEqual(pathlib.Path(refreshed[0][refreshed[0].index('--dbpath') + 1]), self.db.parent)
        self.assertEqual((inputs.snapshot_path(selected['snapshot']) / 'sync/core.db').read_bytes(),
                         b'fresh mirror database')

    def test_save_and_load_plan_enforces_ownership_digest_age_and_prunes_expired(self):
        import ce_admin_store as st
        self.stack.enter_context(patch.object(inputs, 'SNAPSHOTS', self.tmp / 'snapshots'))
        old_plan = {'scope': 'system', 'upgrades': ['pkg 1.0-1']}
        old_digest = st.digest(old_plan)
        old_path = inputs.save_plan(old_digest, old_plan, now=1_000_000)
        new_plan = {'scope': 'system', 'upgrades': ['pkg 1.1-1']}
        new_digest = st.digest(new_plan)
        new_path = inputs.save_plan(new_digest, new_plan, now=1_000_000 + inputs.PLAN_MAX_AGE + 10)
        self.assertFalse(old_path.exists(), 'expired plan files are pruned when a new plan is saved')
        self.assertTrue(new_path.exists())
        loaded = inputs.load_plan(new_digest, now=1_000_000 + inputs.PLAN_MAX_AGE + 60)
        self.assertEqual(loaded['plan'], new_plan)
        with self.assertRaises(inputs.PlanExpiredError):
            inputs.load_plan(new_digest, now=1_000_000 + 2 * inputs.PLAN_MAX_AGE + 11)
        with self.assertRaises(inputs.PlanExpiredError):
            inputs.load_plan(new_digest, now=1_000_000)
        new_path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'protected root file'):
            inputs.load_plan(new_digest, now=1_000_000 + inputs.PLAN_MAX_AGE + 60)
        new_path.chmod(0o600)
        link_plan = {'scope': 'system', 'upgrades': ['pkg 1.2-1']}
        link_digest = st.digest(link_plan)
        (inputs.SNAPSHOTS / 'plans' / (link_digest.split(':', 1)[1] + '.json')).symlink_to(new_path)
        with self.assertRaisesRegex(ValueError, 'protected root file'):
            inputs.load_plan(link_digest, now=1_000_000 + inputs.PLAN_MAX_AGE + 60)

    def test_snapshot_path_missing_raises_clear_plan_again_error(self):
        self.stack.enter_context(patch.object(inputs, 'SNAPSHOTS', self.tmp / 'snapshots'))
        inputs.SNAPSHOTS.mkdir()
        with self.assertRaisesRegex(ValueError, 'plan and approve again'):
            inputs.snapshot_path('a' * 64)


OWNER_UID = 1000
SRI = 'sha512-' + 'A' * 86 + '=='


def confined(**over):
    """What a unit built as CE builds it reports about itself (ce_maintenance_inputs.confinement)."""
    return dict({'invocation': 'f' * 32, 'uid': OWNER_UID, 'euid': OWNER_UID, 'pid': 1, 'no_new_privs': '1',
                 'caps': {k: inputs.NO_CAPS for k in inputs.CAPS}, 'pts': ['ptmx'], 'interfaces': ['lo']}, **over)


def record(name, version, **over):
    return dict({'version': version, 'resolved': mu.NPM_REGISTRY + name + '/-/' + name.split('/')[-1] + '-' + version + '.tgz',
                 'integrity': SRI}, **over)


def npm_lock(npm, **records):
    """A v3 lock for exactly `npm`, every record from the registry with its integrity."""
    packages = {'': {'name': 'ce-npm-tools', 'dependencies': dict(sorted(npm.items()))},
                **{'node_modules/' + name: record(name, version) for name, version in npm.items()},
                'node_modules/esbuild': record('esbuild', '0.25.0', hasInstallScript=True),
                'node_modules/fsevents': record('fsevents', '2.3.3', hasInstallScript=True, optional=True, os=['darwin'])}
    packages.update(records)
    return json.dumps({'name': 'ce-npm-tools', 'lockfileVersion': 3, 'requires': True,
                       'packages': {k: v for k, v in packages.items() if v is not None}})


class ConfinedDiscoveryTests(unittest.TestCase):
    """SEAL #97 R10 / PES #102: a typed plan is made in the broker, which has no network and runs no owner
    code. Discovery runs as the owner in a fixed unit; only its checked answer comes back."""

    def setUp(self):
        self.npm = {'pnpm': '12.11.2', '@openai/codex': '0.162.1', 'vercel': '63.1.2',
                    'neonctl': '8.3.4'}
        self.running = dict(self.npm, pnpm='12.10.1')
        self.found = {'resolved': {'role': 'dev', 'scope': ['system'], 'only': ['pnpm'], 'packages': [],
                                   'arch_transaction': None, 'blocked': {}, 'tools': {'npm': dict(self.npm)},
                                   'relocked': {'vercel': '63.1.2'}},
                      'npm_locked': {'manifest': mu.npm_manifest(self.npm), 'lock': npm_lock(self.npm)},
                      'confinement': confined(interfaces=['eth0', 'lo'])}
        patcher = patch.object(inputs, 'owner_uid', return_value=OWNER_UID)
        patcher.start()
        self.addCleanup(patcher.stop)

    def answer(self, found=None):
        return 'npm warn something\n' + inputs.TOOLS_MARK + json.dumps(found or self.found)

    def test_typed_discovery_runs_as_the_owner_in_a_confined_unit(self):
        import ce_kit
        calls = []

        def capture(argv, timeout=20, stdin=None):
            calls.append(argv)
            return 0, self.answer()
        forbidden = AssertionError('the broker itself must not discover or run owner code')
        with patch.object(ce_kit, '_reader_root', return_value=True), patch.object(c, 'capture', side_effect=capture), \
                patch.object(mu, 'running_npm', return_value=self.running), \
                patch.object(inputs, 'tool_inputs', side_effect=forbidden), patch.object(mu, 'plan', side_effect=forbidden), \
                patch.object(c, 'as_owner', side_effect=forbidden), patch('urllib.request.urlopen', side_effect=forbidden), \
                patch('os.chown', side_effect=forbidden):
            found = inputs.discover(pathlib.Path('/usr/local/lib/ce-dev'), frozenset({'pnpm'}))
        self.assertEqual(found, self.found)
        # PES #102 delta review F2: root holds the unit to what each npm launcher runs now.
        with patch.object(ce_kit, '_reader_root', return_value=True), patch.object(c, 'capture', side_effect=capture), \
                patch.object(mu, 'running_npm', return_value=dict(self.running, vercel='63.1.0')), \
                self.assertRaisesRegex(ValueError, 'moved npm tools nobody named: vercel'):
            inputs.discover(pathlib.Path('/usr/local/lib/ce-dev'), frozenset({'pnpm'}))
        calls[1:] = []
        (argv,) = calls
        self.assertEqual(argv[0], 'systemd-run')
        for prop in ('NoNewPrivileges=yes', 'ProtectHome=read-only', 'CapabilityBoundingSet=', 'PrivateTmp=yes',
                     'PrivatePIDs=yes', 'AmbientCapabilities='):
            self.assertIn('--property=' + prop, argv)
        self.assertIn('--uid=' + c.OWNER, argv)
        self.assertIn('--setenv=npm_config_cache=/tmp/ce-npm-cache', argv)
        tail = argv[argv.index('--') + 1:]
        self.assertEqual(tail, ['/usr/bin/python3', '-I', '/usr/local/lib/ce-dev/lib/ce_maintenance_inputs.py',
                                'tools', '/usr/local/lib/ce-dev', '["pnpm"]'])

    def test_a_failed_unit_is_a_discovery_refusal(self):
        import ce_kit
        with patch.object(ce_kit, '_reader_root', return_value=True), \
                patch.object(c, 'capture', return_value=(1, 'npm error E503')):
            with self.assertRaisesRegex(ValueError, 'discovery in its confined unit failed'):
                inputs.discover(pathlib.Path('/kit'), frozenset({'pnpm'}))

    def test_only_an_answer_of_the_exact_bound_shape_is_accepted(self):
        def changed(**edit):
            found = json.loads(json.dumps(self.found))
            for path, value in edit.items():
                target = found
                *parents, leaf = path.split('.')
                for part in parents:
                    target = target[part]
                target[leaf] = value
            return found
        bad = {'no marker': 'just text',
               'other selection': self.answer(changed(**{'resolved.only': ['codex']})),
               'blocked': self.answer(changed(**{'resolved.blocked': {'system': 'x'}})),
               'inexact version': self.answer(changed(**{'resolved.tools.npm.vercel': 'latest'})),
               'lock for other versions': self.answer(changed(**{'npm_locked.manifest': '{}'})),
               'unreadable lock': self.answer(changed(**{'npm_locked.lock': 'not json'})),
               'extra field': self.answer(dict(self.found, run='rm -rf /')),
               # PES #102 review F2: a Hermes step, or any key the selected plan does not carry, was accepted and
               # reached _apply_system; so was a lock that is not one.
               'hermes on a selected plan': self.answer(changed(**{'resolved.hermes': {
                   'action': 'update', 'detail': 'x', 'pin': self.hermes_pin()}})),
               'hermes tool on a selected plan': self.answer(changed(**{'resolved.tools.hermes': 'v2026.10.1'})),
               'extra plan key': self.answer(changed(**{'resolved.run': 'x'})),
               'another tool': self.answer(changed(**{'resolved.tools.claude': '2.1.300'})),
               'packages on a selected plan': self.answer(changed(**{'resolved.packages': ['git']})),
               'a transaction on a selected plan': self.answer(changed(**{'resolved.arch_transaction': 'pacman -Syu'})),
               'another scope': self.answer(changed(**{'resolved.scope': ['orca', 'system']})),
               'a relock of the selected tool': self.answer(changed(**{'resolved.relocked': {'pnpm': '12.10.1'}})),
               'an inexact relock': self.answer(changed(**{'resolved.relocked': {'vercel': 'latest'}})),
               'null lock': self.answer(changed(**{'npm_locked.lock': 'null'})),
               'a list for a lock': self.answer(changed(**{'npm_locked.lock': '[]'})),
               # PES #102 delta review F2: the lock's own records were never checked.
               'an empty lock': self.answer(changed(**{'npm_locked.lock': json.dumps({'lockfileVersion': 3, 'packages': {}})})),
               'another lock version': self.answer(changed(**{'npm_locked.lock': npm_lock(self.npm).replace(
                   '"lockfileVersion": 3', '"lockfileVersion": 2')})),
               'a root for other versions': self.answer(changed(**{'npm_locked.lock': npm_lock(
                   self.npm, **{'': {'dependencies': dict(self.npm, pnpm='12.10.1')}})})),
               'the selected tool at another version': self.answer(changed(**{'npm_locked.lock': npm_lock(
                   self.npm, **{'node_modules/pnpm': record('pnpm', '999.0.0')})})),
               'the selected tool missing': self.answer(changed(**{'npm_locked.lock': npm_lock(
                   self.npm, **{'node_modules/pnpm': None})})),
               'an artifact from elsewhere': self.answer(changed(**{'npm_locked.lock': npm_lock(
                   self.npm, **{'node_modules/left-pad': record('left-pad', '1.3.0', resolved='https://example.invalid/x.tgz')})})),
               'a tarball of another version': self.answer(changed(**{'npm_locked.lock': npm_lock(
                   self.npm, **{'node_modules/left-pad': record('left-pad', '1.3.0',
                                resolved=mu.NPM_REGISTRY + 'left-pad/-/left-pad-1.2.0.tgz')})})),
               'an invalid integrity': self.answer(changed(**{'npm_locked.lock': npm_lock(
                   self.npm, **{'node_modules/left-pad': record('left-pad', '1.3.0', integrity='garbage')})})),
               'a local file': self.answer(changed(**{'npm_locked.lock': npm_lock(
                   self.npm, **{'node_modules/left-pad': record('left-pad', '1.3.0', resolved='file:/fixture')})})),
               'a git source': self.answer(changed(**{'npm_locked.lock': npm_lock(
                   self.npm, **{'node_modules/left-pad': record('left-pad', '1.3.0', resolved='git+https://x/y.git')})})),
               'a link': self.answer(changed(**{'npm_locked.lock': npm_lock(
                   self.npm, **{'node_modules/left-pad': {'resolved': '../outside', 'link': True}})})),
               'a path outside node_modules': self.answer(changed(**{'npm_locked.lock': npm_lock(
                   self.npm, **{'../etc/x': record('x', '1.0.0')})})),
               'an install script nobody allowed': self.answer(changed(**{'npm_locked.lock': npm_lock(
                   self.npm, **{'node_modules/left-pad': record('left-pad', '1.3.0', hasInstallScript=True)})})),
               'an install script for linux': self.answer(changed(**{'npm_locked.lock': npm_lock(
                   self.npm, **{'node_modules/fsevents': record('fsevents', '2.3.3', hasInstallScript=True,
                                                                optional=True, os=['linux'])})})),
               # PES #102 delta review F3: the unit reports its own boundary, and root requires it.
               'no confinement report': self.answer({k: v for k, v in self.found.items() if k != 'confinement'}),
               'no invocation': self.answer(changed(**{'confinement.invocation': None})),
               'the host PID namespace': self.answer(changed(**{'confinement.pid': 4242})),
               'root': self.answer(changed(**{'confinement.uid': 0, 'confinement.euid': 0})),
               'new privileges': self.answer(changed(**{'confinement.no_new_privs': '0'})),
               'a capability': self.answer(changed(**{'confinement.caps.CapBnd': '000001ffffffffff'})),
               'an ambient capability': self.answer(changed(**{'confinement.caps.CapAmb': '0000000000000400'})),
               'a shared terminal': self.answer(changed(**{'confinement.pts': ['0', '1', 'ptmx']}))}
        for name, text in bad.items():
            with self.subTest(name), self.assertRaises(ValueError):
                inputs.checked_tool_inputs(text, frozenset({'pnpm'}))
        self.assertEqual(inputs.checked_tool_inputs(self.answer(), frozenset({'pnpm'})), self.found)
        # The plan comes back rebuilt from the checked values, never the unit's own object.
        self.assertIsNot(inputs.checked_tool_inputs(self.answer(), frozenset({'pnpm'}))['resolved'], self.found['resolved'])
        repair = changed(**{'resolved.repair': "CE's npm tool tree is incomplete: its installation never completed"})
        self.assertEqual(inputs.checked_tool_inputs(self.answer(repair), frozenset({'pnpm'}))['resolved']['repair'],
                         repair['resolved']['repair'])
        for value in ('', 'x' * 201, 'two\nlines', 7):
            with self.subTest(repair=value), self.assertRaises(ValueError):
                inputs.checked_tool_inputs(self.answer(changed(**{'resolved.repair': value})), frozenset({'pnpm'}))
        # SEAL #97 R10, installed acceptance of 4.3.13: a named tool already at its newest that runs from outside CE's
        # lock is a relink of that tool, carried to the apply; one of a tool nobody named, or not a sorted list of
        # npm tools, is refused.
        relinked = changed(**{'resolved.relinked': ['pnpm']})
        self.assertEqual(inputs.checked_tool_inputs(self.answer(relinked), frozenset({'pnpm'}))['resolved']['relinked'], ['pnpm'])
        self.assertNotIn('relinked', inputs.checked_tool_inputs(self.answer(), frozenset({'pnpm'}))['resolved'])
        for value in (['vercel'], ['left-pad'], 'pnpm', ['pnpm', 'pnpm'], {'pnpm': '12.11.2'}, [7]):
            with self.subTest(relinked=value), self.assertRaisesRegex(ValueError, 'inexact relink'):
                inputs.checked_tool_inputs(self.answer(changed(**{'resolved.relinked': value})), frozenset({'pnpm'}))

    def test_the_reviewed_and_a_live_shaped_lock_pass_the_record_checks(self):
        kit = pathlib.Path(__file__).resolve().parents[1] / 'kit'
        manifest, lock = mu.reviewed_npm(kit)
        mu.checked_npm_lock(lock, json.loads(manifest)['dependencies'])
        mu.checked_npm_lock(npm_lock(self.npm, **{'node_modules/a': record('a', '1.0.0'),
                                                  'node_modules/a/node_modules/b': {'version': '1.0.0', 'inBundle': True},
                                                  'node_modules/a/node_modules/b/node_modules/c': {'version': '2.0.0',
                                                                                                   'inBundle': True},
                                                  'node_modules/string-width-cjs': dict(record('string-width', '4.2.3'),
                                                                                        name='string-width')}), self.npm)

    def test_bundled_records_need_a_checked_owner_and_paths_have_no_dot_segments(self):
        # Second delta review (N2): a bundled record is covered only by an enclosing, checked tarball; a top-level
        # or orphaned one, or a requested tool marked bundled, is refused, and . or .. never names a package.
        top = sorted(self.npm)[0]
        hostile = {'orphan bundled child': {'node_modules/x/node_modules/y': {'version': '1.0.0', 'inBundle': True}},
                   'top-level bundled record': {'node_modules/y': {'version': '1.0.0', 'inBundle': True}},
                   'requested tool marked bundled': {'node_modules/' + top: {'version': self.npm[top], 'inBundle': True}},
                   'owner chain of bundled records only': {
                       'node_modules/x/node_modules/y': {'version': '1.0.0', 'inBundle': True},
                       'node_modules/x/node_modules/y/node_modules/z': {'version': '1.0.0', 'inBundle': True}},
                   'dot segment': {'node_modules/./node_modules/y': record('y', '1.0.0')},
                   'dot-dot segment': {'node_modules/a': record('a', '1.0.0'),
                                       'node_modules/a/node_modules/..': record('..', '1.0.0')},
                   'dot-dot package': {'node_modules/..': record('..', '1.0.0')},
                   'leading-dot name': {'node_modules/.bin': record('.bin', '1.0.0')}}
        for name, records in hostile.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, 'The npm lock is refused'):
                mu.checked_npm_lock(npm_lock(self.npm, **records), self.npm)

    def test_the_root_side_answer_check_refuses_a_hostile_lock(self):
        # Second delta review (N2): the consuming checks refuse the same answers, before any npm runs.
        top = sorted(self.npm)[0]
        for name, records in {'orphan bundled child': {'node_modules/x/node_modules/y': {'version': '1.0.0', 'inBundle': True}},
                              'requested tool marked bundled': {'node_modules/' + top: {'version': self.npm[top],
                                                                                        'inBundle': True}},
                              'dot-dot segment': {'node_modules/a': record('a', '1.0.0'),
                                                  'node_modules/a/node_modules/..': record('..', '1.0.0')}}.items():
            found = dict(self.found, npm_locked=dict(self.found['npm_locked'], lock=npm_lock(self.npm, **records)))
            with self.subTest(name), self.assertRaisesRegex(ValueError, 'The npm lock is refused'):
                inputs.checked_tool_inputs(self.answer(found), frozenset({'pnpm'}))

    def hermes_pin(self):
        reviewed = json.loads((pathlib.Path(__file__).resolve().parents[1] / 'kit/templates/toolchain.json').read_text())
        return dict(reviewed['hermes'], tag='v2026.10.1', commit='c' * 40)

    def full(self, **hermes):
        tools = {'npm': dict(self.npm), 'claude': '2.1.300', 'claude_sha256': 'a' * 64, 'junie': '1.0.5',
                 'junie_sha256': 'b' * 64, 'agy': '1.5.14',
                 'agy_url': mu.AGY_URL_PREFIX + '1.5.14-123/linux-x64/cli_linux_x64.tar.gz',
                 'agy_sha512': 'e' * 128, 'oh_my_zsh': 'd' * 40}
        plan = hermes or {'action': 'current', 'detail': 'installed release is the latest stable', 'pin': self.hermes_pin()}
        if plan.get('action') == 'update' and 'pin' in plan:
            tools['hermes'] = plan['pin']['tag']
        return {'resolved': {'role': 'dev', 'scope': ['system'], 'packages': ['git', 'zsh'],
                             'arch_transaction': 'pacman -Syu --needed', 'blocked': {}, 'tools': tools, 'hermes': plan},
                'npm_locked': {'manifest': mu.npm_manifest(self.npm), 'lock': npm_lock(self.npm)},
                'confinement': confined(interfaces=['eth0', 'lo'])}

    def test_a_full_plan_carries_only_a_checked_hermes_step(self):
        # PES #102 review F2: only a full --system plan carries Hermes, and only in plan_system's own shape.
        for found in (self.full(), self.full(action='update', detail='a -> b', pin=self.hermes_pin()),
                      self.full(action='skip', detail='Hermes is not installed')):
            self.assertEqual(inputs.checked_tool_inputs(self.answer(found)), found)
        bad_pin = dict(self.hermes_pin(), repo='https://example.invalid/hermes')
        mismatch = self.full(action='update', detail='a -> b', pin=self.hermes_pin())
        mismatch['resolved']['tools']['hermes'] = 'v2027.1.1'
        unannounced = self.full()
        unannounced['resolved']['tools']['hermes'] = 'v2026.10.1'
        for name, found in (('another repository', self.full(action='update', detail='x', pin=bad_pin)),
                            ('an unknown action', self.full(action='run', detail='x')),
                            ('an update without a pin', self.full(action='update', detail='x')),
                            ('a tag the step does not name', mismatch),
                            ('a tools entry without an update', unannounced),
                            ('selected tools on a full plan', dict(self.full(), resolved=dict(self.full()['resolved'], only=['pnpm'])))):
            with self.subTest(name), self.assertRaises(ValueError):
                inputs.checked_tool_inputs(self.answer(found))

    def test_a_selected_plan_carries_hermes_exactly_when_it_names_it(self):
        # 4.3.19: --only hermes plans Hermes alone: no packages, no other tool, a current or update step with its pin.
        def only_hermes(tools=None, **hermes):
            step = hermes or {'action': 'current', 'detail': 'installed release is the latest stable', 'pin': self.hermes_pin()}
            if tools is None:
                tools = {'hermes': step['pin']['tag']} if step.get('action') == 'update' else {}
            return {'resolved': {'role': 'dev', 'scope': ['system'], 'only': ['hermes'], 'packages': [],
                                 'arch_transaction': None, 'blocked': {}, 'tools': tools, 'hermes': step},
                    'npm_locked': None, 'confinement': confined(interfaces=['eth0', 'lo'])}
        for found in (only_hermes(), only_hermes(action='update', detail='a -> b', pin=self.hermes_pin())):
            checked = inputs.checked_tool_inputs(self.answer(found), only={'hermes'})['resolved']
            self.assertEqual((checked['only'], checked['tools'], checked['hermes'], checked['packages']),
                             (['hermes'], found['resolved']['tools'], found['resolved']['hermes'], []))
        no_step = only_hermes()
        del no_step['resolved']['hermes']
        packages = only_hermes()
        packages['resolved'].update(packages=['git'], arch_transaction='pacman -Syu --needed')
        for name, found in (('no Hermes step', no_step),
                            ('a blocked step', only_hermes(action='blocked', detail='offline')),
                            ('a skip', only_hermes(action='skip', detail='Hermes is not installed')),
                            ('an update without its tools entry', only_hermes(tools={}, action='update', detail='x', pin=self.hermes_pin())),
                            ('another tool', only_hermes(tools={'claude': '2.1.300'})),
                            ('packages', packages)):
            with self.subTest(name), self.assertRaises(ValueError):
                inputs.checked_tool_inputs(self.answer(found), only={'hermes'})

    def test_only_agy_inputs_are_strictly_validated(self):
        valid_url = mu.AGY_URL_PREFIX + '1.5.14-5302690847260672/linux-x64/cli_linux_x64.tar.gz'
        base = {'resolved': {'role': 'dev', 'scope': ['system'], 'only': ['agy'], 'packages': [],
                             'arch_transaction': None, 'blocked': {},
                             'tools': {'agy': '1.5.14', 'agy_url': valid_url, 'agy_sha512': 'a' * 128}},
                'npm_locked': None, 'confinement': confined(interfaces=['eth0', 'lo'])}
        checked = inputs.checked_tool_inputs(self.answer(base), only={'agy'})
        self.assertEqual(checked['resolved']['tools']['agy'], '1.5.14')
        with_sha256 = json.loads(json.dumps(base))
        with_sha256['resolved']['tools']['agy_sha256'] = 'b' * 64
        self.assertEqual(inputs.checked_tool_inputs(self.answer(with_sha256), only={'agy'})['resolved']['tools']['agy_sha256'], 'b' * 64)
        for bad_field, bad_val in (('agy_url', 'https://evil.example/linux-x64/cli_linux_x64.tar.gz'),
                                   ('agy_url', mu.AGY_URL_PREFIX + '../evil/linux-x64/cli_linux_x64.tar.gz'),
                                   ('agy_sha512', 'a' * 64),
                                   ('agy_sha256', 'not-hex')):
            bad = json.loads(json.dumps(base))
            bad['resolved']['tools'][bad_field] = bad_val
            with self.subTest(bad_field=bad_field), self.assertRaises(ValueError):
                inputs.checked_tool_inputs(self.answer(bad), only={'agy'})

    def test_the_discovery_unit_isolates_like_a_coding_worker(self):
        # PES #102 review F3: the unit lacked a private PID namespace, a private terminal and ambient-capability
        # clearing. It now carries every worker invariant except what discovery needs (the network).
        import ce_kit
        from ce_policy import invariant_props
        from ce_owner_pts import properties as terminal
        with patch.object(ce_kit, '_reader_root', return_value=True):
            argv = inputs.discovery_argv(pathlib.Path('/usr/local/lib/ce-dev'), frozenset({'pnpm'}))
        props = [a[len('--property='):] for a in argv[:argv.index('--')] if a.startswith('--property=')]
        (unit,) = [a[len('--unit='):] for a in argv[:argv.index('--')] if a.startswith('--unit=')]
        self.assertTrue(unit.startswith('ce-owner-tools-') and unit.endswith('.service'))
        for prop in terminal(unit):
            self.assertIn(prop, props, 'a private terminal for this unit')
        hidden = {p for prop in props if prop.startswith('InaccessiblePaths=') for p in prop.split('=', 1)[1].split()}
        for prop in invariant_props(c.HOME):
            if prop.startswith('InaccessiblePaths='):
                self.assertLessEqual(set(prop.split('=', 1)[1].split()), hidden)
            elif prop not in terminal():
                self.assertIn(prop, props)
        for prop in ('PrivatePIDs=yes', 'AmbientCapabilities=', 'IPAddressDeny=' + ' '.join(ce_kit.LOCAL_NETWORKS)):
            self.assertIn(prop, props)
        self.assertLess(argv.index('--property=PrivatePIDs=yes'), argv.index('--'))

    def test_discovery_memory_limit_applies_only_to_npm_lock_resolve(self):
        import ce_kit
        def mem_props(argv):
            head = argv[:argv.index('--')]
            return [a[len('--property='):] for a in head if a.startswith('--property=MemoryMax=')]
        with patch.object(ce_kit, '_reader_root', return_value=True):
            full = inputs.discovery_argv(pathlib.Path('/usr/local/lib/ce-dev'))
            npm_only = inputs.discovery_argv(pathlib.Path('/usr/local/lib/ce-dev'), frozenset({'pnpm'}))
            non_npm = inputs.discovery_argv(pathlib.Path('/usr/local/lib/ce-dev'), frozenset({'claude'}))
            verify = inputs.verification_argv(pathlib.Path('/usr/local/lib/ce-dev'), ('claude', 'pnpm'))
            generic = ce_kit.owner_net_argv(['/usr/bin/true'], as_root=True)
        self.assertEqual(mem_props(full), ['MemoryMax=' + inputs.TOOLS_MEMORY_MAX])
        self.assertEqual(mem_props(npm_only), ['MemoryMax=' + inputs.TOOLS_MEMORY_MAX])
        self.assertEqual(mem_props(non_npm), ['MemoryMax=512M'])
        self.assertEqual(mem_props(verify), ['MemoryMax=512M'])
        self.assertEqual(mem_props(generic), ['MemoryMax=512M'])

    def test_confined_unit_oom_or_signal_reports_plain_message(self):
        import ce_kit
        argv_tail = ("Package metadata/transaction refused: Command '['/usr/bin/npm', '--prefix', "
                     "'/tmp/ce-npm-lock-deadbeef', 'install', '--package-lock-only', '--ignore-scripts']' "
                     "died with <Signals.SIGKILL: 9>.")
        cases = (
            ('sigkill negative rc', -9, 'npm --prefix /tmp/ce-npm-lock-deadbeef install --package-lock-only',
             'killed by SIGKILL, likely ran out of memory (1536M) while resolving the npm lock'),
            ('sigkill 128+9 rc', 137, 'npm --prefix /tmp/ce-npm-lock-deadbeef install --package-lock-only',
             'killed by SIGKILL, likely ran out of memory (1536M) while resolving the npm lock'),
            ('sigkill in stderr', 1, argv_tail,
             'killed by SIGKILL, likely ran out of memory (1536M) while resolving the npm lock'),
            ('oom-kill in stderr', 1, "Service ce-owner-tools-123456789abc.service failed with result 'oom-kill'.",
             'ran out of memory (1536M) while resolving the npm lock'),
            ('sigterm negative rc', -15, 'npm --prefix /tmp/ce-npm-lock-deadbeef install --package-lock-only',
             'killed by SIGTERM while resolving the npm lock'),
        )
        phase = inputs.TOOLS_PHASE_MARK + inputs.TOOLS_LOCK_PHASE + '\n'
        for name, rc, text, expected in cases:
            with self.subTest(name), patch.object(ce_kit, '_reader_root', return_value=True), \
                    patch.object(c, 'capture', return_value=(rc, phase + text)):
                with self.assertRaises(ValueError) as exc:
                    inputs.discover(pathlib.Path('/kit'))
                message = str(exc.exception)
                self.assertIn(expected, message)
                self.assertNotIn('--package-lock-only', message)
                self.assertNotIn('ce-npm-lock-', message)
        with patch.object(ce_kit, '_reader_root', return_value=True), \
                patch.object(c, 'capture', return_value=(-9, 'noise')):
            with self.assertRaises(ValueError) as exc:
                inputs.discover(pathlib.Path('/kit'), frozenset({'claude'}))
            self.assertIn('ran out of memory (512M)', str(exc.exception))
            self.assertNotIn('npm lock', str(exc.exception))
        with patch.object(c, 'capture', return_value=(-9, 'noise')):
            with self.assertRaises(ValueError) as exc:
                inputs.verified_launchers(pathlib.Path('/kit'), ('claude',))
            self.assertIn('ran out of memory (512M)', str(exc.exception))

    def test_confined_unit_reads_systemd_result_and_resets_failed_state(self):
        import ce_kit
        for name, show_out, expected in (
            ('oom-kill', 'Result=oom-kill\nExecMainCode=2\nExecMainStatus=9\n',
             'ran out of memory (1536M) while resolving the npm lock'),
            ('signal sigkill', 'Result=signal\nExecMainCode=2\nExecMainStatus=9\n',
             'killed by SIGKILL, likely ran out of memory (1536M) while resolving the npm lock'),
            ('signal sigterm', 'Result=signal\nExecMainCode=2\nExecMainStatus=15\n',
             'killed by SIGTERM while resolving the npm lock'),
            ('timeout', 'Result=timeout\nExecMainCode=2\nExecMainStatus=15\n',
             'timed out while resolving the npm lock'),
        ):
            calls = []
            def fake_capture(argv, **kw):
                calls.append(list(argv))
                if argv[0] == 'systemd-run':
                    return 1, (inputs.TOOLS_PHASE_MARK + inputs.TOOLS_LOCK_PHASE + '\n'
                               'npm --prefix /tmp/ce-npm-lock-deadbeef install --package-lock-only')
                if argv[:2] == ['systemctl', 'show']:
                    return 0, show_out
                if argv[:2] == ['systemctl', 'reset-failed']:
                    return 0, ''
                raise AssertionError(argv)
            with self.subTest(name), patch.object(ce_kit, '_reader_root', return_value=True), \
                    patch.object(c, 'capture', side_effect=fake_capture):
                with self.assertRaises(ValueError) as exc:
                    inputs.discover(pathlib.Path('/kit'))
                message = str(exc.exception)
                self.assertIn(expected, message)
                self.assertNotIn('--package-lock-only', message)
            self.assertEqual([call[0] for call in calls], ['systemd-run', 'systemctl', 'systemctl'])
            self.assertNotIn('--collect', calls[0])
            unit = [a[len('--unit='):] for a in calls[0] if a.startswith('--unit=')][0]
            self.assertEqual(calls[1][-1], unit)
            self.assertEqual(calls[2], ['systemctl', 'reset-failed', unit])

    def test_discovery_unit_failure_attributes_pre_lock_and_lock_phases(self):
        import ce_kit, ce_machine_update as mu
        phase_line = inputs.TOOLS_PHASE_MARK + inputs.TOOLS_LOCK_PHASE + '\n'
        # Failure before the npm lock phase marker uses neutral wording, not npm lock attribution.
        for only in (None, frozenset({'pnpm'})):
            for name, show_out, expected in (
                ('oom-kill', 'Result=oom-kill\nExecMainCode=2\nExecMainStatus=9\n',
                 'ran out of memory (1536M) while discovering tool versions'),
                ('signal sigkill', 'Result=signal\nExecMainCode=2\nExecMainStatus=9\n',
                 'killed by SIGKILL, likely ran out of memory (1536M) while discovering tool versions'),
                ('signal sigterm', 'Result=signal\nExecMainCode=2\nExecMainStatus=15\n',
                 'killed by SIGTERM while discovering tool versions'),
                ('timeout', 'Result=timeout\nExecMainCode=2\nExecMainStatus=15\n',
                 'timed out while discovering tool versions'),
            ):
                def fake_capture(argv, **kw):
                    if argv[0] == 'systemd-run':
                        return 1, 'network lookup output'
                    if argv[:2] == ['systemctl', 'show']:
                        return 0, show_out
                    if argv[:2] == ['systemctl', 'reset-failed']:
                        return 0, ''
                    raise AssertionError(argv)
                with self.subTest(phase='pre-lock', only=only, case=name), \
                        patch.object(ce_kit, '_reader_root', return_value=True), \
                        patch.object(c, 'capture', side_effect=fake_capture):
                    with self.assertRaises(ValueError) as exc:
                        inputs.discover(pathlib.Path('/kit'), only)
                    message = str(exc.exception)
                    self.assertIn(expected, message)
                    self.assertNotIn('npm lock', message)
        # Failure after the npm lock phase marker attributes the failure to npm lock resolution.
        for only in (None, frozenset({'pnpm'})):
            with self.subTest(phase='npm-lock', only=only), \
                    patch.object(ce_kit, '_reader_root', return_value=True), \
                    patch.object(c, 'capture', return_value=(-9, phase_line + 'npm killed')):
                with self.assertRaises(ValueError) as exc:
                    inputs.discover(pathlib.Path('/kit'), only)
                self.assertIn('killed by SIGKILL, likely ran out of memory (1536M) while resolving the npm lock',
                              str(exc.exception))
        # Non-npm discovery never attributes failure to npm lock even if output contains a phase marker.
        with patch.object(ce_kit, '_reader_root', return_value=True), \
                patch.object(c, 'capture', return_value=(-9, phase_line + 'noise')):
            with self.assertRaises(ValueError) as exc:
                inputs.discover(pathlib.Path('/kit'), frozenset({'claude'}))
            message = str(exc.exception)
            self.assertIn('ran out of memory (512M) while discovering tool versions', message)
            self.assertNotIn('npm lock', message)
        # main(['tools', ...]) emits the flushed phase marker after mu.plan() and before mu.resolve_npm_lock().
        events = []
        buf = io.StringIO()
        def fake_plan(kit, role, *, strict, scope, only):
            events.append(('plan', buf.getvalue()))
            return self.found['resolved']
        def fake_resolve(npm, base):
            events.append(('resolve_npm_lock', buf.getvalue()))
            return self.found['npm_locked']['manifest'], self.found['npm_locked']['lock']
        with patch('os.geteuid', return_value=OWNER_UID), patch.object(c, 'require_host'), \
                patch.object(mu, 'plan', side_effect=fake_plan), \
                patch.object(mu, 'base_npm_lock', return_value=None), \
                patch.object(mu, 'resolve_npm_lock', side_effect=fake_resolve), \
                patch.object(inputs, 'confinement', return_value=self.found['confinement']), \
                contextlib.redirect_stdout(buf):
            self.assertEqual(inputs.main(['tools', '/kit', '["pnpm"]']), 0)
        self.assertEqual(events[0], ('plan', ''))
        self.assertEqual(events[1], ('resolve_npm_lock', phase_line))
        self.assertEqual(inputs.checked_tool_inputs(buf.getvalue(), frozenset({'pnpm'})), self.found)
        # Non-npm main(['tools', ...]) emits no npm lock phase marker.
        non_npm_buf = io.StringIO()
        non_npm_plan = {'role': 'dev', 'scope': [mu.SYSTEM], 'blocked': {}, 'arch_transaction': None,
                        'packages': [], 'only': ['claude'], 'relocked': {},
                        'tools': {'claude': '2.1.80', 'claude_sha256': 'a' * 64}}
        with patch('os.geteuid', return_value=OWNER_UID), patch.object(c, 'require_host'), \
                patch.object(mu, 'plan', return_value=non_npm_plan), \
                patch.object(inputs, 'confinement', return_value=self.found['confinement']), \
                contextlib.redirect_stdout(non_npm_buf):
            self.assertEqual(inputs.main(['tools', '/kit', '["claude"]']), 0)
        self.assertNotIn(inputs.TOOLS_PHASE_MARK, non_npm_buf.getvalue())

    def test_the_discovery_command_never_runs_as_root(self):
        with patch('os.geteuid', return_value=0), self.assertRaisesRegex(ValueError, 'never as root'):
            inputs.main(['tools', '/kit', '[]'])

    def test_unprivileged_discovery_runs_in_process(self):
        import ce_kit
        with patch.object(ce_kit, '_reader_root', return_value=False), \
                patch.object(inputs, 'tool_inputs', return_value=self.found) as local:
            self.assertEqual(inputs.discover(pathlib.Path('/kit'), frozenset({'pnpm'})), self.found)
        local.assert_called_once()


class VerificationUnitTests(unittest.TestCase):
    """PES #102 delta review F1/N1/F3: where this process may not run owner code (OM Hermes's typed apply runs with
    no new privileges), the tools run in CE's confined owner unit with no network; files never stand in for a run."""

    def setUp(self):
        patcher = patch.object(inputs, 'owner_uid', return_value=OWNER_UID)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tools = ('claude', 'pnpm')
        self.observed = {'claude': {'state': 'present', 'value': '2.1.300', 'source': 'executable', 'reason': ''},
                         'pnpm': {'state': 'unknown', 'value': None, 'source': 'metadata',
                                  'reason': 'pnpm did not run: exit 77'}}

    def answer(self, observed=None, confinement=None):
        return 'noise\n' + inputs.VERSIONS_MARK + json.dumps({'observed': observed or self.observed,
                                                              'confinement': confinement or confined()})

    def test_the_unit_has_no_network_and_every_coding_worker_invariant(self):
        import ce_kit
        from ce_policy import invariant_props
        from ce_owner_pts import properties as terminal
        argv = inputs.verification_argv(pathlib.Path('/usr/local/lib/ce-dev'), self.tools)
        head = argv[:argv.index('--')]
        props = [a[len('--property='):] for a in head if a.startswith('--property=')]
        (unit,) = [a[len('--unit='):] for a in head if a.startswith('--unit=')]
        self.assertTrue(unit.startswith('ce-owner-verify-') and unit.endswith('.service'))
        for prop in ('PrivateNetwork=yes', 'IPAddressDeny=any', *terminal(unit)):
            self.assertIn(prop, props)
        self.assertFalse([p for p in props if p.startswith('IPAddressAllow=')], 'not even the resolver')
        self.assertNotIn('IPAddressDeny=' + ' '.join(ce_kit.LOCAL_NETWORKS), props)
        hidden = {p for prop in props if prop.startswith('InaccessiblePaths=') for p in prop.split('=', 1)[1].split()}
        for prop in invariant_props(c.HOME):
            if prop.startswith('InaccessiblePaths='):
                self.assertLessEqual(set(prop.split('=', 1)[1].split()), hidden)
            elif prop not in terminal():
                self.assertIn(prop, props)
        self.assertIn('--uid=' + c.OWNER, head)
        self.assertEqual(argv[argv.index('--') + 1:], ['/usr/bin/python3', '-I', '/usr/local/lib/ce-dev/lib/ce_maintenance_inputs.py',
                                                       'versions', '/usr/local/lib/ce-dev', '["claude", "pnpm"]'])

    def test_only_an_executing_observation_of_exactly_the_named_tools_is_accepted(self):
        self.assertEqual(inputs.checked_versions(self.answer(), self.tools), self.observed)
        ran = dict(self.observed['claude'])
        bad = {'no marker': 'just text',
               'another tool': self.answer(dict(self.observed, codex=ran)),
               'a tool missing': self.answer({'claude': ran}),
               'metadata passed off as a run': self.answer(dict(self.observed, claude=dict(ran, source='metadata'))),
               'a value for an unknown': self.answer(dict(self.observed, pnpm=dict(self.observed['pnpm'], value='12.11.2'))),
               'no value for a run': self.answer(dict(self.observed, claude=dict(ran, value=None))),
               'an unreadable value': self.answer(dict(self.observed, claude=dict(ran, value='$(id)'))),
               'an extra key': self.answer(dict(self.observed, claude=dict(ran, verdict='current'))),
               'a network interface': self.answer(confinement=confined(interfaces=['eth0', 'lo'])),
               'the host PID namespace': self.answer(confinement=confined(pid=812)),
               'a capability': self.answer(confinement=confined(caps=dict(confined()['caps'], CapEff='0000000000000001'))),
               'no confinement': inputs.VERSIONS_MARK + json.dumps({'observed': self.observed})}
        for name, text in bad.items():
            with self.subTest(name), self.assertRaises(ValueError):
                inputs.checked_versions(text, self.tools)

    def test_a_unit_that_cannot_run_fails_verification(self):
        with patch.object(c, 'capture', return_value=(1, 'Failed to start transient service unit')), \
                self.assertRaisesRegex(ValueError, 'verification in its confined unit failed'):
            inputs.verified_launchers(pathlib.Path('/kit'), self.tools)
        with patch.object(c, 'capture', return_value=(0, 'no answer')), self.assertRaisesRegex(ValueError, 'no readable'):
            inputs.verified_launchers(pathlib.Path('/kit'), self.tools)

    def test_the_unit_runs_each_launcher_as_the_owner_only(self):
        import ce_toolchain as tc
        with patch('os.geteuid', return_value=0), self.assertRaisesRegex(ValueError, 'never as root'):
            inputs.main(['versions', '/kit', '["pnpm"]'])
        with patch('os.geteuid', return_value=OWNER_UID), patch.object(c, 'require_host'), \
                self.assertRaisesRegex(ValueError, 'only the owner-installed launchers'):
            inputs.main(['versions', '/kit', '["node"]'])
        ran = []

        def observe(tool, execute=False, confined=False):
            ran.append((tool, execute, confined))
            return {'state': 'present', 'value': '1.0.0', 'source': 'executable', 'reason': ''}
        out = io.StringIO()
        with patch('os.geteuid', return_value=OWNER_UID), patch.object(c, 'require_host'), \
                patch.object(tc, 'observe', side_effect=observe), patch.object(inputs, 'confinement', return_value=confined()), \
                contextlib.redirect_stdout(out):
            inputs.main(['versions', '/kit', '["pnpm", "claude"]'])
        self.assertEqual(ran, [('pnpm', True, True), ('claude', True, True)])
        self.assertEqual(set(inputs.checked_versions(out.getvalue(), ('pnpm', 'claude'))), {'pnpm', 'claude'})

    def test_a_confined_observation_runs_the_launcher_under_no_new_privileges(self):
        # The unit has NoNewPrivileges, so _restricted() is true inside it; only `confined` lets the run happen.
        import ce_toolchain as tc
        with patch.object(tc, '_metadata', return_value=tc.seen('12.11.2', 'metadata')), \
                patch.object(tc, '_restricted', return_value=True), \
                patch.object(tc, 'capture', return_value=(0, '12.11.2')) as run:
            self.assertEqual(tc.observe('pnpm', execute=True)['state'], 'unknown')
            run.assert_not_called()
            self.assertEqual(tc.observe('pnpm', execute=True, confined=True), tc.seen('12.11.2', 'executable'))
        with patch.object(tc, '_metadata', return_value=tc.seen('12.11.2', 'metadata')), \
                patch.object(tc, 'capture', return_value=(77, '')):
            self.assertEqual(tc.observe('pnpm', execute=True, confined=True)['state'], 'unknown')


if __name__ == '__main__':
    unittest.main()
