"""The installed release, the canonical checkout, and never one standing in for the other.

Before 2.16.2 `update status` built the kit row by copying the reviewed version onto the
installed one, so the kit could only ever read `current`; the machine lock recorded the
checkout's VERSION as the installed kit; a digest difference of any direction was labelled
`CHECKOUT_NEWER`; a tool that could not be probed counted as lock drift; and every JSON
envelope printed by the installed binary said `kit_version: "unknown"`.

Nothing here reads this machine: the installed tree, the checkout, the lock and the owner
uid are all fixtures, because a test that consults /usr/local or the real user database
passes on forge and fails on a runner.
"""
import contextlib, hashlib, io, json, os, pathlib, shutil, subprocess, sys, tempfile, unittest
from unittest.mock import patch

import support
from support import ROOT
import om_core as c
import om_install as inst
import om_kit
import om_machine_update
import om_release as rel
import om_toolchain as tc


class ReleaseFixture:
    """Two trees and an owner uid, all supplied.

    A mixin rather than a base test class: inheriting the cases as well as the helpers
    would re-run every one of them once per subclass, which reads as coverage and is not.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)
        self.installed = self.home / 'installed'
        self.source = self.home / 'source'
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        # The record must be root-owned on the machine; the fixture owns its own temp tree,
        # and test_the_shipped_installed_owner_is_root pins the shipped constant.
        self.stack.enter_context(patch.object(om_kit, 'INSTALLED_OWNER', os.getuid()))
        self.stack.enter_context(patch.object(om_kit, 'INSTALLED', self.installed))
        self.stack.enter_context(patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())))

    def git(self, root, *args):
        return subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True, check=True)

    def make_release(self, root, version, pins=None, commit=True):
        """A checkout-shaped tree: VERSION, SHA256SUMS and kit/templates/toolchain.json."""
        (root / 'kit/templates').mkdir(parents=True, exist_ok=True)
        (root / 'kit/lib').mkdir(exist_ok=True)
        (root / 'kit/lib/om_install.py').write_text('DOCKER_FREE_DEV_KIT = True\n')
        (root / 'docs').mkdir(exist_ok=True)
        for name in inst._inventory.RUNTIME_POLICY_DOCUMENTS:
            (root / 'docs' / name).parent.mkdir(parents=True, exist_ok=True)
            (root / 'docs' / name).write_text('Reviewed runtime policy: ' + name + '\n')
        (root / 'VERSION').write_text(version + '\n')
        document = json.loads((ROOT / 'kit/templates/toolchain.json').read_text())
        if pins:
            document['npm_packages'].update(pins)
        (root / 'kit/templates/toolchain.json').write_text(json.dumps(document, indent=2) + '\n')
        (root / 'SHA256SUMS').write_text(version + '  VERSION\n')
        if commit:
            self.git(root, 'init', '-q', '-b', 'main')
            self.git(root, 'add', '-A')
            self.git(root, '-c', 'user.email=t@example.invalid', '-c', 'user.name=t',
                     'commit', '-qm', 'release ' + version)
        return root

    def install(self, root, version, pins=None, commit=True, **overrides):
        """Lay down an installed tree the way _sync_source does, then its release record."""
        staged = self.make_release(root.parent / (root.name + '-src'), version, pins, commit)
        shutil.copytree(staged / 'kit', root, dirs_exist_ok=True)
        shutil.copytree(staged / 'docs', root / 'docs', dirs_exist_ok=True)
        (root / 'VERSION').write_text(version + '\n')
        with patch.object(inst, 'KIT', staged / 'kit'):
            document = inst.release_document()
        document.update(overrides)
        (root / 'release.json').write_text(json.dumps(document, indent=2) + '\n')
        manifest = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in root.rglob('*') if p.is_file() and p.name != 'source-manifest.json'}
        (root / 'source-manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
        return document


class ReleaseRecordTests(ReleaseFixture, unittest.TestCase):
    """What the installed tree says it is, and when that answer must not be trusted."""

    def test_a_malformed_release_record_refuses_to_be_read(self):
        self.install(self.installed, '2.16.2')
        (self.installed / 'release.json').write_text('{not json\n')
        self.assertEqual(om_kit.installed_release(self.installed)['state'], 'malformed')
        (self.installed / 'release.json').write_text('{"schema_version": 1}\n')
        record = om_kit.installed_release(self.installed)
        self.assertEqual(record['state'], 'malformed')
        self.assertIsNone(record['version'])

    def test_a_writable_or_foreign_owned_record_is_not_evidence(self):
        self.install(self.installed, '2.16.2')
        (self.installed / 'release.json').chmod(0o666)
        self.assertEqual(om_kit.installed_release(self.installed)['state'], 'unsafe')
        (self.installed / 'release.json').chmod(0o644)
        with patch.object(om_kit, 'INSTALLED_OWNER', os.getuid() + 1):
            self.assertEqual(om_kit.installed_release(self.installed)['state'], 'unsafe')
        link = self.installed / 'release.json'
        link.unlink(); link.symlink_to(self.home / 'elsewhere.json')
        self.assertEqual(om_kit.installed_release(self.installed)['state'], 'unsafe')

    def test_an_unreadable_release_record_path_degrades_instead_of_raising(self):
        """A probe that cannot run must not take the dashboard down with it.

        Each probe is failed on its own, because which one runs first is an interpreter
        detail: 3.13 routes is_symlink through stat and 3.14 does not, so a guard that
        covered only some of them passed here and raised on a runner.
        """
        self.install(self.installed, '2.16.2')
        for probe in ('stat', 'is_symlink', 'is_file'):
            with self.subTest(probe):
                with patch.object(pathlib.Path, probe, side_effect=OSError('injected failure')):
                    record = om_kit.installed_release(self.installed)
                self.assertEqual(record['state'], 'unsafe')
                self.assertIn('cannot inspect', record['detail'])

    def test_a_missing_record_names_the_path_it_looked_at(self):
        self.install(self.installed, '2.16.2')
        (self.installed / 'release.json').unlink()
        record = om_kit.installed_release(self.installed)
        self.assertEqual(record['state'], 'missing')
        self.assertIsNone(record['version'])
        self.assertIn(str(self.installed / 'release.json'), record['detail'])

    def test_the_shipped_installed_owner_is_root(self):
        # The fixture points INSTALLED_OWNER at the test account, so read the shipped value.
        import ast
        tree = ast.parse((ROOT / 'kit/lib/om_kit.py').read_text())
        shipped = {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign)
                   for t in n.targets if isinstance(t, ast.Name) and isinstance(n.value, ast.Constant)}
        self.assertEqual(shipped['INSTALLED_OWNER'], 0)
        self.assertEqual(c.RELEASE_FILE, 'release.json')
        self.assertIs(om_kit.RELEASE_FILE, c.RELEASE_FILE)
        self.assertIs(inst.RELEASE_FILE, c.RELEASE_FILE)

    # ---------- what the install writes ----------

    def test_an_archive_install_records_a_version_without_git(self):
        archive = self.home / 'archive'
        self.make_release(archive, '2.16.2', commit=False)
        with patch.object(inst, 'KIT', archive / 'kit'):
            document = inst.release_document()
        self.assertEqual(document['version'], '2.16.2')
        self.assertIsNone(document['source_commit'])
        self.assertIsNone(document['source_tree'])
        self.assertTrue(document['manifest_digest'])

    def test_a_release_without_a_usable_version_refuses_to_be_recorded(self):
        root = self.home / 'nameless'
        (root / 'kit').mkdir(parents=True)
        with patch.object(inst, 'KIT', root / 'kit'), self.assertRaises(ValueError) as caught:
            inst.release_document()
        self.assertIn('no VERSION', str(caught.exception))
        (root / 'VERSION').write_text('   \n')
        with patch.object(inst, 'KIT', root / 'kit'), self.assertRaises(ValueError) as caught:
            inst.release_document()
        self.assertIn('empty VERSION', str(caught.exception))

    def test_git_answers_are_picked_out_of_noisy_output(self):
        self.assertEqual(c.object_id('warning: noise\n' + 'a' * 40 + '\nrunuser: more noise'), 'a' * 40)
        self.assertEqual(c.object_id('b' * 64), 'b' * 64)
        self.assertIsNone(c.object_id('fatal: not a repository'))

    def test_the_release_record_is_covered_by_installed_integrity(self):
        installed = self.home / 'dest'
        checkout = self.make_release(self.home / 'checkout', '2.16.2')
        with patch.object(inst, 'KIT', checkout / 'kit'), patch.object(inst, 'DEST', installed), \
             patch.object(inst, 'ROLLBACK', self.home / 'rollback'), \
             patch.object(inst, 'BINDIR', self.home / 'bin'), \
             patch.object(inst, 'confirm'):
            (self.home / 'bin').mkdir()
            inst._sync_source('dev')
        record = json.loads((installed / 'release.json').read_text())
        self.assertEqual(record['version'], '2.16.2')
        manifest = json.loads((installed / 'source-manifest.json').read_text())
        self.assertIn('release.json', manifest)
        for name in inst._inventory.RUNTIME_POLICY_DOCUMENTS:
            self.assertEqual(manifest['docs/' + name], hashlib.sha256((checkout / 'docs' / name).read_bytes()).hexdigest())
        with patch.object(om_kit, 'INSTALL_FILES', self.home / 'absent.json'):
            self.assertEqual(om_kit.integrity(installed), ([], False))
            (installed / 'release.json').write_text('{"version": "9.9.9"}\n')
            failures, _ = om_kit.integrity(installed)
        self.assertTrue(any('release.json' in f for f in failures), failures)

    def test_an_installed_only_file_is_not_reported_as_a_deletion(self):
        """The record and the manifest are written by the install, never by the repo.

        Reading them as files the release deleted would make every plan after this one
        propose removing them, and `update status` would never report a matching source.
        """
        manifest = {'lib/om_core.py': 'x', 'source-manifest.json': 'y', 'release.json': 'z',
                    'VERSION': 'v'}
        kit = self.home / 'kit'
        (kit / 'lib').mkdir(parents=True)
        (kit / 'lib/om_core.py').write_text('x\n')
        self.assertEqual(inst.changed_paths(kit=kit, manifest=manifest)['removed'], [])


class IdentityOnlyApplyTests(ReleaseFixture, unittest.TestCase):
    """Real fixture trees through apply, integrity, status and the next plan.

    Only machine/configuration boundaries are mocked, never installed identity.
    """

    def setUp(self):
        super().setUp()
        self.make_release(self.source, '2.16.2')
        (self.source / 'kit/lib/example.py').write_text('# old code\n')
        (self.source / 'tests').mkdir()
        (self.source / 'tests/example.py').write_text('old test\n')
        (self.source / 'tools').mkdir()
        shutil.copyfile(ROOT / 'tools/verify-release.py', self.source / 'tools/verify-release.py')
        (self.source / 'CHANGELOG.md').write_text('Old release\n')
        self.commit_release('complete fixture')
        for mod, name, value in ((inst, 'KIT', self.source / 'kit'), (inst, 'DEST', self.installed),
                                 (inst, 'ROLLBACK', self.home / 'rollback'), (inst, 'BINDIR', self.home / 'bin'),
                                 (rel, 'KIT', self.source / 'kit'), (rel, 'RECORD', self.home / 'transaction.json'),
                                 (om_kit, 'INSTALL_FILES', self.home / 'absent.json'),
                                 (om_machine_update, 'STATE', self.home / 'maintenance.json')):
            self.stack.enter_context(patch.object(mod, name, value))
        self.stack.enter_context(patch.object(inst, 'confirm'))
        self.stack.enter_context(patch.object(inst, 'owner_and_mount'))
        self.stack.enter_context(patch.object(rel, 'require_host'))
        self.stack.enter_context(patch.object(rel, 'transaction_lock', lambda role: contextlib.nullcontext()))
        self.stack.enter_context(patch.object(rel, 'config_changes', return_value=[]))
        self.stack.enter_context(patch.object(rel, 'reconcile_config', return_value=None))
        self.stack.enter_context(patch.object(rel, '_service_facts', return_value={}))
        self.stack.enter_context(patch.object(om_machine_update, 'missing_components', return_value={
            'packages': [], 'targets': [], 'tools': [], 'conflicts': [], 'not_inspectable': []}))
        self.stack.enter_context(patch.object(om_machine_update, 'release_pending', return_value=False))
        self.stack.enter_context(patch.object(om_machine_update, 'note_release'))
        self.stack.enter_context(patch.object(om_machine_update, 'candidate_state', return_value=None))
        self.stack.enter_context(patch.object(om_machine_update, 'lock_status', return_value={'status': 'CURRENT'}))
        self.stack.enter_context(patch.object(rel.lane, 'INSTALL_LANE_ENABLED', False))
        self.stack.enter_context(patch.object(rel.lane, 'POD_PLACE_ENABLED', False))
        self.isolate_dev_host()
        # changed_paths' default KIT was bound at import, before the fixture existed.
        changed_paths = inst.changed_paths
        self.stack.enter_context(patch.object(inst, 'changed_paths',
            side_effect=lambda kit=None, manifest=None: changed_paths(kit or self.source / 'kit', manifest)))
        inst.sync_source('dev')
        self.before = om_kit.installed_release()

    def isolate_dev_host(self):
        # Keep Git, source comparison, promotion, the transaction journal and kit pin comparison real.
        capture = rel.capture

        def local_capture(argv, **kwargs):
            if argv[0] == 'systemctl':
                return 3, 'inactive'
            return capture(argv, **kwargs)

        for target, value in (
            ('om_orca_update.management', contextlib.nullcontext()),
            ('om_orca_update.lifecycle_guard', None), ('om_orca_update.incomplete', False),
            ('om_hold.assert_no_hold', None), ('om_install.dev_config_document', {}),
            ('om_install.dropins_drifted', False), ('om_orca.policy_state', {'state': 'STOPPED'}),
            ('om_project_contract.inspect', []), ('om_orca.pending_view', None),
            ('om_machine_update.browser_engine_state', {'state': 'absent'}),
            ('om_toolchain.observations', {}), ('om_core.reboot_pending', False),
            ('om_retention.status', {}), ('om_release.hermes_summary', None),
            ('om_release.hermes_changes', []), ('om_release.retired_preflight', None),
            ('om_release._relay_preflight', {}), ('om_release.migrate_admin', ('skipped', '')),
            ('om_release.migrate_password_manager', None), ('om_release.migrate_cert_window_guard', None),
            ('om_release.installed_pod_capacity_drift', ''),
            ('om_release.restart_relay', {'state': 'not-running', 'detail': 'inactive'}),
            ('om_release.restart_om_comms', None), ('om_release.stage_hermes', {'state': 'current'}),
            ('om_release.install_browser_engine', {'state': 'absent'}),
            ('om_release.browser_controller_restarts', {}), ('om_release.reconcile_orca_lock', None),
            ('om_release.reconcile_pod_lock', None), ('om_release._check_release_seats', None),
            ('om_release.record_rollback_retention', None),
        ):
            self.stack.enter_context(patch(target, return_value=value))
        self.stack.enter_context(patch.object(rel, 'capture', side_effect=local_capture))

    def commit_release(self, message):
        self.git(self.source, 'add', '-A')
        names = self.git(self.source, 'ls-files').stdout.splitlines()
        (self.source / 'SHA256SUMS').write_text(''.join(
            hashlib.sha256((self.source / n).read_bytes()).hexdigest() + '  ' + n + '\n'
            for n in names if n != 'SHA256SUMS'))
        self.git(self.source, 'add', '-A')
        self.git(self.source, '-c', 'user.email=t@example.invalid', '-c', 'user.name=t',
                 'commit', '-qm', message)

    def next_release(self, version='2.16.3'):
        (self.source / 'VERSION').write_text(version + '\n')
        (self.source / 'CHANGELOG.md').write_text('Next release\n')
        (self.source / 'tests/example.py').write_text('new test\n')
        self.commit_release('tests-only release')

    def apply(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return rel.apply('dev')

    def transaction(self):
        return json.loads(rel.RECORD.read_text())

    def assert_identity(self):
        expected = inst.release_document()
        actual = om_kit.installed_release()
        self.assertEqual(actual['state'], 'ok')
        for key, value in expected.items():
            self.assertEqual(actual[key], value, key)
        self.assertEqual((self.installed / 'VERSION').read_text(), expected['version'] + '\n')
        self.assertEqual(om_kit.integrity(), ([], False))
        status = rel.status_model(self.source / 'kit', role='dev')
        self.assertEqual(status['release']['installed'], expected['version'])
        self.assertEqual(status['release']['installed_commit'], expected['source_commit'])
        self.assertEqual(status['release']['relation'], 'matches')
        self.assertFalse(status['release']['pending_source'])
        self.assertEqual(status['maintenance']['pins'][0]['verdict'], 'current')
        plan = rel.plan('dev')
        self.assertEqual((plan.from_version, plan.to_version), (expected['version'], expected['version']))
        self.assertEqual(plan.source_sha, expected['source_commit'][:12])
        self.assertEqual(plan.changes, [])

    def test_installed_os_status_requires_public_commit_evidence_even_when_version_matches(self):
        installed = om_kit.installed_release()
        installed['version'] = '0.6.631'
        release = dict(version=installed['version'], commit=installed['source_commit'])
        with patch.object(om_kit, 'installed_release', return_value=installed), \
                patch.object(om_kit, 'source_root', side_effect=AssertionError('unexpected checkout')), \
                patch.object(om_kit, 'source_state', side_effect=AssertionError('unexpected local comparison')), \
                patch.object(om_kit, '_select_github_release', return_value=release) as select:
            def read():
                return rel.status_model(self.installed, role='dev')['release']
            self.assertEqual(read()['source_state'], 'CURRENT')
            select.return_value = dict(release, commit='a' * 40)
            self.assertEqual(read()['source_state'], 'CHECKOUT_DIVERGED')
            select.return_value = dict(release, commit='b' * 40, version='0.6.632')
            self.assertEqual(read()['source_state'], 'CHECKOUT_NEWER')
            rendered = rel.render_status(rel.status_model(self.installed, role='dev'))
            self.assertIn('newer release available', rendered)
            self.assertNotIn('checkout newer', rendered)
            select.side_effect = OSError('offline')
            unavailable = read()
            self.assertEqual(unavailable['release_lookup'], 'not checked')
            self.assertEqual(unavailable['source_state'], 'UNKNOWN')
            self.assertIsNone(unavailable['pending_source'])

    def test_tests_only_release_records_identity_without_recopying_source(self):
        inodes = {p.relative_to(self.installed): p.stat().st_ino
                  for p in self.installed.rglob('*') if p.is_file() and p.name not in inst.INSTALLED_ONLY}
        self.next_release()
        names = self.git(self.source, 'diff', '--name-only', self.before['source_commit'], 'HEAD').stdout.splitlines()
        self.assertEqual(set(names), {'VERSION', 'CHANGELOG.md', 'SHA256SUMS', 'tests/example.py'})
        verified = subprocess.run([sys.executable, str(self.source / 'tools/verify-release.py')],
                                  capture_output=True, text=True)
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        self.assertEqual(self.apply(), 0)
        self.assert_identity()
        # The runtime policy copies installed beside the kit are retained like its code.
        self.assertLessEqual({pathlib.Path('docs', n) for n in inst._inventory.RUNTIME_POLICY_DOCUMENTS}, set(inodes))
        self.assertEqual({p: (self.installed / p).stat().st_ino for p in inodes}, inodes)
        old = next(inst.ROLLBACK.iterdir())
        self.assertEqual(om_kit.installed_release(old), {**self.before, 'path': str(old / 'release.json')})
        self.assertEqual(om_kit.integrity(old), ([], False))
        self.assertEqual(self.transaction()['phases'][1]['status'], 'done')

    def test_same_version_and_same_tree_merge_identity_both_advance(self):
        self.next_release(version=self.before['version'])
        self.assertEqual(self.apply(), 0)
        self.assert_identity()
        old = om_kit.installed_release()
        self.git(self.source, '-c', 'user.email=t@example.invalid', '-c', 'user.name=t',
                 'commit', '--allow-empty', '-qm', 'same-tree merge identity')
        self.assertEqual(self.apply(), 0)
        self.assert_identity()
        current = om_kit.installed_release()
        self.assertEqual(current['source_tree'], old['source_tree'])
        self.assertEqual(current['manifest_digest'], old['manifest_digest'])
        self.assertNotEqual(current['source_commit'], old['source_commit'])

    def test_exact_release_is_a_true_noop(self):
        inodes = {p.relative_to(self.installed): p.stat().st_ino
                  for p in self.installed.rglob('*') if p.is_file()}
        self.assertEqual(self.apply(), 0)
        self.assert_identity()
        self.assertEqual({p: (self.installed / p).stat().st_ino for p in inodes}, inodes)
        self.assertFalse(inst.ROLLBACK.exists())
        self.assertEqual(self.transaction()['phases'][1]['status'], 'skipped')

    def test_promotion_failure_restores_coherent_identity_and_resume_finishes(self):
        self.next_release()
        real_exchange = inst.exchange_dirs
        def fail_promotion(source, target):
            if source.name.startswith('.om-stage-') and target == self.installed:
                raise OSError('injected identity promotion failure')
            return real_exchange(source, target)
        with patch.object(inst, 'exchange_dirs', side_effect=fail_promotion), self.assertRaisesRegex(OSError, 'injected'):
            self.apply()
        self.assertEqual(om_kit.installed_release(), self.before)
        self.assertEqual(om_kit.integrity(), ([], False))
        failed = self.transaction()
        self.assertEqual((failed['status'], failed['phase']), ('failed', 'promote-source'))
        self.assertEqual(self.apply(), 0)
        self.assert_identity()
        self.assertEqual(self.transaction()['resume_of'], failed['id'])

    def test_error_directly_after_exchange_keeps_old_program_and_never_reports_success(self):
        self.next_release()
        real_exchange = inst.exchange_dirs
        exchanged = False

        def wrap_exchange(source, target):
            nonlocal exchanged
            result = real_exchange(source, target)
            if source.name.startswith('.om-stage-') and target == self.installed:
                exchanged = True
            return result

        real_fsync = inst.fsync_directory

        def fail_after_exchange(path):
            if exchanged and path == self.installed.parent:
                raise OSError('injected failure directly after exchange')
            return real_fsync(path)

        with patch.object(inst, 'exchange_dirs', side_effect=wrap_exchange), \
             patch.object(inst, 'fsync_directory', side_effect=fail_after_exchange), \
             self.assertRaisesRegex(OSError, 'directly after exchange'):
            self.apply()
        kept = list(self.installed.parent.glob('.om-stage-*')) + list(self.installed.parent.glob('.om-old-*'))
        self.assertEqual(len(kept), 1)
        kept_doc = {k: v for k, v in om_kit.installed_release(kept[0]).items() if k != 'path'}
        before_doc = {k: v for k, v in self.before.items() if k != 'path'}
        self.assertEqual(kept_doc, before_doc)
        failed = self.transaction()
        self.assertEqual((failed['status'], failed['phase']), ('failed', 'promote-source'))

    def test_installed_drift_cannot_be_certified_by_identity_refresh(self):
        self.next_release()
        for rel_path in ('lib/example.py', 'docs/' + inst._inventory.RUNTIME_POLICY_DOCUMENTS[0]):
            with self.subTest(rel_path):
                installed = self.installed / rel_path
                good = installed.read_bytes()
                installed.write_text('unexpected installed bytes\n')
                with self.assertRaisesRegex(ValueError, 'integrity'):
                    self.apply()
                self.assertEqual(om_kit.installed_release(), self.before)
                self.assertEqual(self.transaction()['phase'], 'promote-source')
                self.assertEqual(self.transaction()['status'], 'failed')
                installed.write_bytes(good)

    def test_identity_refresh_refuses_a_symlinked_installed_docs_root(self):
        self.next_release()
        docs = self.installed / 'docs'
        alias = self.installed.parent / 'policy-alias'
        docs.rename(alias)
        docs.symlink_to(alias, target_is_directory=True)
        self.assertEqual(om_kit.integrity(), ([], False))
        with self.assertRaisesRegex(ValueError, 'Installed source must not contain symlinks'):
            self.apply()
        self.assertEqual(om_kit.installed_release(), self.before)
        self.assertTrue(docs.is_symlink())
        self.assertEqual(self.transaction()['status'], 'failed')

    def test_invalid_source_identity_leaves_previous_install_intact(self):
        (self.source / 'VERSION').write_text('  \n')
        with self.assertRaisesRegex(ValueError, 'empty VERSION'):
            self.apply()
        self.assertEqual(om_kit.installed_release(), self.before)
        self.assertEqual(om_kit.integrity(), ([], False))
        self.assertEqual(self.transaction()['status'], 'failed')

    def test_real_source_change_still_copies_new_source(self):
        policy = 'docs/' + inst._inventory.RUNTIME_POLICY_DOCUMENTS[0]
        for installed_path, source_path, version in (('lib/example.py', 'kit/lib/example.py', '2.16.3'),
                                                      (policy, policy, '2.16.4')):
            with self.subTest(installed_path):
                previous_inode = (self.installed / installed_path).stat().st_ino
                self.next_release(version)
                (self.source / source_path).write_text('# new bytes ' + version + '\n')
                self.commit_release('source change')
                self.assertEqual(self.apply(), 0)
                self.assert_identity()
                self.assertEqual((self.installed / installed_path).read_text(), '# new bytes ' + version + '\n')
                self.assertNotEqual((self.installed / installed_path).stat().st_ino, previous_inode)


class SourceRelationTests(ReleaseFixture, unittest.TestCase):
    """How the canonical checkout stands to the installed release, on object identity.

    Equal VERSION strings are not equal trees, and a probe that could not answer is not a
    divergence. `update status` must make neither mistake.
    """

    def stands(self, installed_root, source_root):
        return om_kit.relation(om_kit.installed_release(installed_root),
                               om_kit.source_state(source_root))

    def test_the_same_tree_reports_as_matching(self):
        document = self.install(self.installed, '2.16.2')
        shutil.copytree(self.installed.parent / 'installed-src', self.source)
        state = om_kit.source_state(self.source)
        self.assertEqual(state['tree'], document['source_tree'])
        self.assertEqual(self.stands(self.installed, self.source), 'matches')

    def test_a_dirty_worktree_over_the_installed_commit_is_not_simply_matching(self):
        self.install(self.installed, '2.16.2')
        shutil.copytree(self.installed.parent / 'installed-src', self.source)
        (self.source / 'work-in-progress.txt').write_text('uncommitted\n')
        self.assertEqual(self.stands(self.installed, self.source), 'matches-head-dirty-worktree')

    def test_equal_versions_with_different_trees_are_not_called_equivalent(self):
        self.install(self.installed, '2.16.2')
        self.make_release(self.source, '2.16.2')
        (self.source / 'docs.md').write_text('a file the installed release never had\n')
        self.git(self.source, 'add', '-A')
        self.git(self.source, '-c', 'user.email=t@example.invalid', '-c', 'user.name=t',
                 'commit', '-qm', 'same version, different tree')
        installed = om_kit.installed_release(self.installed)
        state = om_kit.source_state(self.source)
        self.assertEqual(installed['version'], state['version'])
        self.assertNotEqual(installed['source_tree'], state['tree'])
        self.assertNotEqual(self.stands(self.installed, self.source), 'matches')

    def test_a_checkout_behind_the_installed_release_is_not_an_update(self):
        """An older checkout never reads CHECKOUT_NEWER, the one label meaning 'install me'."""
        self.make_release(self.source, '2.16.1')
        older = subprocess.run(['git', '-C', str(self.source), 'rev-parse', 'HEAD'],
                               capture_output=True, text=True, check=True).stdout.strip()
        (self.source / 'later.txt').write_text('a release that came after\n')
        self.git(self.source, 'add', '-A')
        self.git(self.source, '-c', 'user.email=t@example.invalid', '-c', 'user.name=t',
                 'commit', '-qm', 'release 2.16.2')
        newer_tree = subprocess.run(['git', '-C', str(self.source), 'rev-parse', 'HEAD^{tree}'],
                                    capture_output=True, text=True, check=True).stdout.strip()
        head = subprocess.run(['git', '-C', str(self.source), 'rev-parse', 'HEAD'],
                              capture_output=True, text=True, check=True).stdout.strip()
        installed_newer = {'state': 'ok', 'source_commit': head, 'source_tree': newer_tree,
                           'manifest_digest': None}
        self.git(self.source, 'checkout', '-q', older)
        self.assertEqual(om_kit.relation(installed_newer, om_kit.source_state(self.source)), 'behind')

    def test_an_unanswerable_cleanliness_probe_is_not_reported_as_clean(self):
        """Reporting an unanswered probe as a clean tree is how an unverified worktree
        reaches `matches`, which is the class of mistake this release is about."""
        self.make_release(self.source, '2.16.2')
        real = c.capture
        def mute(argv, timeout=20):
            return (127, 'git: command not found') if 'status' in argv else real(argv, timeout)
        with patch.object(c, 'capture', side_effect=mute):
            state = om_kit.source_state(self.source)
        self.assertIsNone(state['clean'])
        record = {'state': 'ok', 'source_tree': state['tree'], 'source_commit': state['head'],
                  'manifest_digest': state['manifest_digest']}
        self.assertEqual(om_kit.relation(record, state), 'matches-worktree-unverified')

    def test_an_unanswerable_ancestry_probe_is_not_reported_as_divergent(self):
        installed = {'state': 'ok', 'source_tree': 'a' * 40, 'source_commit': 'b' * 40,
                     'manifest_digest': None}
        source = {'state': 'ok', 'tree': 'c' * 40, 'head': 'd' * 40, 'clean': True,
                  'manifest_digest': None, 'path': str(self.source)}
        with patch.object(c, 'capture', return_value=(128, 'fatal: not a valid object name')):
            self.assertEqual(om_kit.relation(installed, source), 'unknown')
        with patch.object(c, 'capture', return_value=(1, '')):
            self.assertEqual(om_kit.relation(installed, source), 'divergent')

    def test_an_unidentifiable_side_leaves_the_relation_unknown(self):
        self.install(self.installed, '2.16.2')
        (self.installed / 'release.json').unlink()
        self.make_release(self.source, '2.16.2')
        self.assertEqual(self.stands(self.installed, self.source), 'unknown')
        self.assertEqual(om_kit.source_state(self.home / 'no-such-checkout')['state'], 'missing')


class InstalledPinTests(ReleaseFixture, unittest.TestCase):
    """Tools are judged against the pins the installed release shipped."""

    def test_machine_tools_are_judged_against_the_installed_pin_not_the_proposal(self):
        """A regression scenario: the machine runs codex 1.0.87 against an installed 1.0.86 pin,
        and status called it current by reading the checkout's unreviewed proposal."""
        self.install(self.installed, '2.16.2', pins={'@openai/codex': '1.0.86'})
        self.make_release(self.source, '2.16.2', pins={'@openai/codex': '1.0.87'})
        rows = tc.compare(self.installed, installed_kit='2.16.2', reviewed_kit='2.16.2')
        codex_pin = [r for r in rows if r['tool'] == 'codex'][0]['reviewed']
        self.assertEqual(codex_pin, '1.0.86', 'the reviewed pin is the installed one')
        proposal = tc.compare(self.source / 'kit', installed_kit='2.16.2', reviewed_kit='2.16.2')
        self.assertEqual([r for r in proposal if r['tool'] == 'codex'][0]['reviewed'], '1.0.87')


class EnvelopeVersionTests(ReleaseFixture, unittest.TestCase):
    """Every `--json` envelope printed by the installed binary said kit_version unknown."""

    def test_the_installed_binary_stamps_envelopes_with_the_release_record(self):
        tree = self.home / 'envelope-root/envelope'
        (tree / 'lib/omctl').mkdir(parents=True)
        # A blank VERSION one level up stands for /usr/local, where the checkout lookup
        # lands from the installed layout: present, unhelpful, and silently swallowed.
        (self.home / 'envelope-root/VERSION').write_text('   \n')
        shutil.copy(ROOT / 'kit/lib/omctl/model.py', tree / 'lib/omctl/model.py')
        (tree / 'release.json').write_text(json.dumps({'schema_version': 1, 'version': '2.16.2'}) + '\n')
        probe = ('import sys; sys.path.insert(0, %r); import omctl.model as m; '
                 'print(m.kit_version())' % str(tree / 'lib'))
        # A clean environment: an inherited PYTHONPATH would let a different omctl win,
        # and this test is about which tree answers, so it must not depend on the caller's.
        env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}
        def version_reported():
            read = subprocess.run([sys.executable, '-c', probe], capture_output=True,
                                  text=True, env=env, cwd=str(tree))
            self.assertEqual(read.returncode, 0, read.stderr)
            return read.stdout.strip()
        self.assertEqual(version_reported(), '2.16.2')
        (tree / 'release.json').write_text(json.dumps({'schema_version': 1, 'version': '  '}) + '\n')
        self.assertEqual(version_reported(), 'unknown')
        (tree / 'release.json').unlink()
        self.assertEqual(version_reported(), 'unknown')

    def test_a_checkout_still_answers_from_its_own_version_file(self):
        from omctl import model
        self.assertEqual(model.kit_version(), (ROOT / 'VERSION').read_text().strip())


class ReleaseNoteTests(ReleaseFixture, unittest.TestCase):
    """The release transaction corrects the lock's kit entry, and only from evidence."""

    def lock(self, versions):
        path = self.home / 'lock.json'
        path.write_text(json.dumps({'schema_version': 1, 'updated_at': 'then',
                                    'versions': versions}) + '\n')
        return path

    def test_the_lock_records_what_is_installed_not_what_was_intended(self):
        """A release whose changes are all outside kit/ promotes no source at all.

        Taking the version from the release being applied would then leave the lock naming
        a release the machine is not running — the same permanent drift, newly caused.
        """
        self.install(self.installed, '2.16.1')
        path = self.lock({'kit': '2.15.1', 'codex': '0.155.1'})
        with patch.object(om_machine_update, 'LOCK', path):
            self.assertTrue(om_machine_update.note_release())
        self.assertEqual(json.loads(path.read_text())['versions'],
                         {'kit': '2.16.1', 'codex': '0.155.1'})

    def test_an_unidentifiable_installed_release_leaves_the_lock_alone(self):
        self.install(self.installed, '2.16.2')
        (self.installed / 'release.json').unlink()
        path = self.lock({'kit': '2.15.1'})
        with patch.object(om_machine_update, 'LOCK', path):
            self.assertFalse(om_machine_update.note_release())
        self.assertEqual(json.loads(path.read_text())['versions']['kit'], '2.15.1')

    def test_a_lock_that_records_no_versions_is_not_given_one(self):
        """An edge lock deliberately records no tool versions, so it has no kit to correct,
        and a machine with no lock has never had maintenance to assert."""
        self.install(self.installed, '2.16.2')
        path = self.lock({})
        with patch.object(om_machine_update, 'LOCK', path):
            self.assertFalse(om_machine_update.note_release())
        self.assertEqual(json.loads(path.read_text())['versions'], {})
        with patch.object(om_machine_update, 'LOCK', self.home / 'no-lock.json'):
            self.assertFalse(om_machine_update.note_release())
        self.assertFalse((self.home / 'no-lock.json').exists())


if __name__ == '__main__':
    unittest.main()
