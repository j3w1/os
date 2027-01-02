"""Exact-prior dev lane, entirely under temporary roots and mocked native probes."""
import contextlib
import ctypes
import errno
import io
import runpy
import sys
import json
import os
import pathlib
import stat
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import support  # noqa: F401
import om_core
import om_hermes
import om_hermes_paths
import om_hermes_update
import om_install
import om_kit
import om_release
import om_release_lane as lane
import om_retention
from omctl import registry
from test_release_transaction import Harness, RELAY_RUNNING, SOURCE_CHANGE, a_plan


class Interrupted(BaseException):
    pass


def report(failures=(), units=(), unknown=False):
    rows = [{'id': 'service:healthy', 'level': 'PASS', 'detail': 'fine'}]
    rows += [{'id': name, 'level': 'FAIL', 'detail': 'ignored probe detail'} for name in failures]
    if units:
        rows.append({'id': 'failed-units', 'level': 'FAIL', 'detail': '\n'.join(
            '● ' + unit + ' loaded failed failed ignored description' for unit in units)})
    if unknown:
        rows.append({'id': 'unreadable', 'level': 'NOT_TESTED', 'detail': 'not readable'})
    return {'schema_version': 2, 'checks': rows}


class LaneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.installed = self.root / 'installed'
        self.rollback = self.root / 'rollback'
        self.bindir = self.root / 'bin'
        self.rollback.mkdir()
        self.bindir.mkdir()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        p = self.stack.enter_context
        for name, value in (('INSTALLED', self.installed), ('ROLLBACK', self.rollback),
                            ('BINDIR', self.bindir), ('RECORD', self.root / 'release-lane.json'),
                            ('ROOT_UID', os.getuid()), ('INSTALL_LANE_ENABLED', True),
                            ('AUTO_RETURN_ENABLED', True)):
            p(patch.object(lane, name, value))
        p(patch.object(om_release, 'RECORD', self.root / 'release-update-status.json'))
        p(patch.object(om_release, 'transaction_lock', return_value=contextlib.nullcontext()))
        self.prune_rollbacks = p(patch.object(om_retention, 'prune_rollbacks', return_value={
            'removed': [], 'bytes_removed': 0, 'blocked': []}))
        p(patch.object(om_core, 'require_host'))
        p(patch.object(lane, '_require_live_settings', return_value=True))
        p(patch.object(os, 'geteuid', return_value=0))
        def _inproc_recover(snapshot, tx_id):
            res = lane.recover(tx_id, pathlib.Path(snapshot))
            return lane.subprocess.CompletedProcess([], 0 if res.get('status') == 'FAILED_RESTORED' else 1)
        self.handoff = p(patch.object(lane, '_invoke_prior_recover', side_effect=_inproc_recover))
        p(patch.object(lane, '_kit_backed_units', return_value={om_release.RELAY_UNIT, om_release.CERT_WINDOW_GUARD, 'zextra@.service'}))
        p(patch.object(lane, '_loaded_unit_names', return_value={
            'zextra@a.service', 'zextra@z.service', 'zextra@one.service', 'zextra@instance.service'}))
        self.unit_state = p(patch.object(lane, '_active_state', return_value='active'))
        p(patch.object(lane, '_unit_health', side_effect=lambda unit: (lane._active_state(unit), 'running', 0, 1)))
        p(patch.object(lane.time, 'sleep'))
        self.unit_start = p(patch.object(lane, '_unit_start', return_value=0))
        self.boot_id = p(patch.object(lane, '_boot_id', return_value='a' * 32))
        p(patch.object(lane.time, 'monotonic_ns', return_value=1000000000))
        p(patch.object(om_kit, 'INSTALLED_OWNER', os.getuid()))
        p(patch.object(om_kit, 'INSTALL_FILES', self.root / 'install-files.json'))
        p(patch.object(om_kit, 'integrity', return_value=([], False)))
        self.exchange = p(patch.object(lane, '_exchange', side_effect=self.fake_exchange))
        self.kit(self.installed, '1', 'a')
        self.tx = om_release.Transaction('1' * 32, 'dev', 'now', from_version='1', to_version='2',
                                         source_sha='b' * 40, status='complete', phases=[{'name': 'admin-migrate', 'status': 'skipped',
                    'effect': {'known': True, 'changed': False, 'change_count': 0, 'restarted_units': []}}],
                    browser_engine={'state': 'absent'}, hermes={'state': 'current', 'managed_changed': False})

    def kit(self, root, version, commit, *, retired=True):
        root.mkdir()
        (root / 'bin').mkdir()
        (root / 'lib').mkdir()
        (root / 'bin/omctl').write_text('command ' + version)
        (root / 'bin/omctl').chmod(0o755)
        if retired:
            (root / 'lib/om_install.py').write_text('DOCKER_FREE_DEV_KIT = True\n')
        if version in ('1', '2'):
            (root / 'lib/om_release_lane.py').write_bytes((support.ROOT / 'kit/lib/om_release_lane.py').read_bytes())
        (root / 'VERSION').write_text(version + '\n')
        (root / om_core.RELEASE_FILE).write_text(json.dumps({'version': version, 'source_commit': commit * 40}))
        manifest = {str(p.relative_to(root)): lane.digest(p.read_bytes()) for p in root.rglob('*') if p.is_file()}
        (root / om_core.MANIFEST_FILE).write_text(json.dumps(manifest))

    def fake_exchange(self, left, right):
        # Model one indivisible exchange; interrupts are injected at its boundaries.
        temporary = self.root / 'mock-exchange'
        left.rename(temporary)
        right.rename(left)
        temporary.rename(right)

    def prepared(self):
        return lane.prepare(self.tx)

    def forward(self, *, legacy_prior=False):
        if legacy_prior:
            self.installed.rename(self.root / 'unused-fixture-kit')
            self.kit(self.installed, '1', 'a', retired=False)
        prepared = self.prepared()
        self.snapshot = self.rollback / 'kit-123'
        self.installed.rename(self.snapshot)
        self.kit(self.installed, '2', 'b')
        lane.bind(prepared)
        self.tx.save()
        return lane.load()

    def failed_verdict(self):
        return {'outcome': 'fail', 'reason': 'installed_integrity',
                'checks': {'integrity': lane._check('fail', 'installed_integrity')},
                'unrelated_failed_units': []}

    def settle_fail(self):
        with patch.object(lane, 'verdict', return_value=self.failed_verdict()):
            res = lane.evaluate_and_settle(lane.load(), tx=self.tx)
        if res.get('recovery') == 'restore_intent_recorded':
            return lane.run_pending_recover(res)
        return res

    def test_switch_off_existing_apply_does_not_verify_capture_or_record(self):
        with patch.object(lane, 'INSTALL_LANE_ENABLED', False), \
                patch.object(lane, 'prepare') as prepare, patch.object(lane, 'bind') as bind, \
                patch.object(lane, 'identity') as verify:
            with Harness(a_plan([SOURCE_CHANGE])) as harness, contextlib.redirect_stdout(io.StringIO()):
                om_release.apply('dev')
                self.assertEqual(json.loads(harness.record.read_text())['status'], 'complete')
        for mock in (prepare, bind, verify):
            mock.assert_not_called()
        self.assertFalse(lane.RECORD.exists())

    def test_enabled_prepare_hook_refuses_before_source_promotion(self):
        with patch.object(lane, 'identity', side_effect=UnreadableFixture()), \
                Harness(a_plan([SOURCE_CHANGE])) as harness, contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(lane.LaneHold, 'prior_snapshot_unverifiable'):
                om_release.apply('dev')
            harness.mocks['sync_source'].assert_not_called()
        self.assertEqual(lane.load()['status'], 'HOLD')



    def test_bind_missing_mismatched_and_ambiguous_snapshots(self):
        for mode in ('mismatched', 'ambiguous'):
            with self.subTest(mode=mode):
                # Separate roots avoid reusing a settled transaction.
                with tempfile.TemporaryDirectory() as directory:
                    rollback = pathlib.Path(directory)
                    with patch.object(lane, 'ROLLBACK', rollback):
                        prepared = ({'schema': 1, 'transaction_id': self.tx.id, 'status': 'FORWARD',
                                     'prior': lane.identity(self.installed)}, set())
                        if mode != 'missing':
                            self.kit(rollback / 'kit-1', '9', 'c')
                        if mode == 'ambiguous':
                            self.kit(rollback / 'kit-2', '1', 'a')
                        with self.assertRaisesRegex(lane.LaneHold, 'prior_snapshot_missing'):
                            lane.bind(prepared)
                        self.assertEqual(lane.load()['reason'], 'prior_snapshot_missing')

    def test_exact_snapshot_binding_ignores_preexisting_backups(self):
        self.kit(self.rollback / 'kit-0', '0', 'f')
        record = self.forward()
        self.assertEqual(record['snapshot'], str(self.snapshot))
        self.assertEqual(record['snapshot_manifest_sha256'], record['prior']['manifest_sha256'])










    def test_all_irreversible_effect_classes_hold_forward(self):
        record = self.forward()
        for cls in ('GENERATED_CONFIG', 'RUNTIME_POLICY', 'admin-migrate'):
            with self.subTest(cls=cls):
                lane.save(record)
                self.tx.changes = {cls: ['changed']} if cls != 'admin-migrate' else {}
                self.tx.phases = [{'name': 'admin-migrate', 'status': 'done'}] if cls == 'admin-migrate' else []
                self.tx.save()
                result = self.settle_fail()
                self.assertEqual((result['status'], result['code']), ('HOLD', 'irreversible_effect:' + cls))
                self.assertEqual(lane.identity(self.installed), record['candidate'])
        self.exchange.assert_not_called()

    def test_staged_policy_even_without_change_list_is_irreversible(self):
        self.forward()
        self.tx.runtime_policy_staged = True
        self.tx.save()
        self.assertEqual(self.settle_fail()['code'], 'irreversible_effect:RUNTIME_POLICY')


    @contextlib.contextmanager
    def subfixture(self, root):
        with contextlib.ExitStack() as stack:
            old = self.root, self.installed, self.rollback, self.bindir
            self.root, self.installed = root, root / 'installed'
            self.rollback, self.bindir = root / 'rollback', root / 'bin'
            self.rollback.mkdir()
            self.bindir.mkdir()
            for key, value in (('INSTALLED', self.installed), ('ROLLBACK', self.rollback), ('BINDIR', self.bindir),
                               ('RECORD', root / 'lane.json')):
                stack.enter_context(patch.object(lane, key, value))
            stack.enter_context(patch.object(om_release, 'RECORD', root / 'tx.json'))
            self.kit(self.installed, '1', 'a')
            try:
                yield
            finally:
                self.root, self.installed, self.rollback, self.bindir = old


    def test_atomic_exchange_unavailable_and_cross_filesystem_refuse_fallback(self):
        self.forward()
        real = self.fake_exchange
        # Exercise the actual syscall adapter without loading native code.
        with patch.object(ctypes, 'CDLL') as library:
            syscall = library.return_value.renameat2
            for code in (errno.ENOSYS, errno.EXDEV, errno.EPERM):
                syscall.return_value = -1
                with patch.object(ctypes, 'get_errno', return_value=code), \
                        self.assertRaises(OSError) as error:
                    self.exchange.side_effect = None
                    self.actual_exchange(self.installed, self.snapshot)
                self.assertEqual(error.exception.errno, code)
                self.assertEqual(lane.identity(self.installed)['version'], '2')
            del library.return_value.renameat2
            with self.assertRaisesRegex(OSError, 'atomic_exchange_unavailable'):
                self.actual_exchange(self.installed, self.snapshot)
        self.exchange.side_effect = real

    actual_exchange = staticmethod(lane._exchange)


    def test_rollback_dependencies_propagates_archive_scan_error(self):
        self.forward()
        real_scandir = os.scandir

        def fail_scan(path='.'):
            if pathlib.Path(path) == self.rollback:
                raise OSError(errno.EIO, 'archive scan failed')
            return real_scandir(path)

        with patch.object(os, 'scandir', side_effect=fail_scan):
            with self.assertRaises(OSError):
                lane.rollback_dependencies(self.rollback)

    def test_identity_propagates_scan_error_via_shared_verify_kit_manifest(self):
        import om_install
        self.forward()
        with patch.object(om_install, 'verify_kit_manifest', side_effect=OSError(errno.EIO, 'walk failed')) as verify:
            with self.assertRaises(OSError):
                lane.identity(self.installed)
        verify.assert_called_once_with(self.installed)

    def test_identity_rejects_group_writable_empty_non_cache_directory(self):
        self.forward()
        empty_dir = self.installed / 'empty_extra'
        empty_dir.mkdir()
        os.chmod(empty_dir, 0o775)
        with self.assertRaisesRegex(lane.Unreadable, 'unsafe_kit'):
            lane.identity(self.installed)




    def test_record_reader_refuses_unsafe_malformed_and_oversized(self):
        self.forward()
        raw = lane.RECORD.read_bytes()
        lane.RECORD.chmod(0o644)
        self.assertIsNone(lane.load())
        lane.RECORD.chmod(0o600)
        lane.RECORD.write_text('x' * (lane.MAX_RECORD_BYTES + 1))
        self.assertIsNone(lane.load())
        lane.RECORD.write_bytes(raw)
        with patch.object(lane, 'ROOT_UID', os.getuid() + 1000):
            self.assertIsNone(lane.load())




    def interrupt_after_exchange(self):
        self.forward()
        original = self.fake_exchange
        def exchanged(left, right):
            original(left, right)
            raise Interrupted()
        with patch.object(lane, '_exchange', side_effect=exchanged):
            with self.assertRaises(Interrupted):
                self.settle_fail()
        self.assertEqual(lane.recovery_step(lane.load()), 'restored_unaccepted')
        self.assertEqual(lane.load()['restore']['state'], 'restore_intent_recorded')
        return lane.load()

    def test_recover_root_record_transaction_and_path_refusals(self):
        record = self.interrupt_after_exchange()
        before = lane.RECORD.read_bytes()
        with patch.object(os, 'geteuid', return_value=1000), patch.object(lane, 'load') as load:
            self.assertEqual(lane.recover(self.tx.id, self.snapshot)['code'], 'recovery_root_required')
        load.assert_not_called()
        with patch.object(os, 'geteuid', return_value=0):
            with patch.object(lane, 'load', return_value=None):
                self.assertEqual(lane.recover(self.tx.id, self.snapshot)['code'], 'recovery_record_unreadable')
            self.assertEqual(lane.recover('f' * 32, self.snapshot)['code'], 'recovery_transaction_mismatch')
            self.assertEqual(lane.recover(self.tx.id, self.root / 'foreign')['code'], 'recovery_runner_path_mismatch')
        self.assertEqual(lane.RECORD.read_bytes(), before)







    def test_disabled_prepare_refuses_without_observations(self):
        with patch.object(lane, 'INSTALL_LANE_ENABLED', False), patch.object(lane, 'identity') as identity:
            with self.assertRaisesRegex(lane.LaneHold, 'lane_disabled'):
                lane.prepare(self.tx)
        identity.assert_not_called()
        self.assertFalse(lane.RECORD.exists())

    def test_enabled_apply_hooks_prepare_then_bind_exact_promoted_snapshot(self):
        plan = a_plan([SOURCE_CHANGE])
        plan.from_version, plan.to_version, plan.source_sha = '1', '2', 'b' * 12
        snapshot = self.rollback / 'kit-678'
        def promote(*args, **kwargs):
            self.assertEqual(lane.load()['status'], 'FORWARD')
            self.installed.rename(snapshot)
            self.kit(self.installed, '2', 'b')
        with Harness(plan) as harness, contextlib.redirect_stdout(io.StringIO()):
            harness.mocks['sync_source'].side_effect = promote
            om_release.apply('dev')
            record = lane.load()
            self.assertEqual(record['transaction_id'], json.loads(harness.record.read_text())['id'])
            self.assertEqual(record['snapshot'], str(snapshot))
            self.assertEqual(record['prior']['version'], '1')
            self.assertEqual(record['candidate']['version'], '2')







    def test_prepare_settles_failed_forward_but_never_an_active_restore(self):
        record = self.forward();self.tx.status = 'failed';self.tx.save()
        lane.check_previous()
        self.assertEqual(lane.load()['reason'], 'transaction_unknown')
        lane.save({**record, 'status': 'RESTORE'})
        before = lane.RECORD.read_bytes()
        with self.assertRaisesRegex(lane.LaneHold, 'previous_lane_unsettled'):
            lane.check_previous()
        self.assertEqual(lane.RECORD.read_bytes(), before)

    def test_unreadable_lane_has_distinct_refusal_and_is_preserved(self):
        lane.RECORD.write_text('{');lane.RECORD.chmod(0o600)
        with self.assertRaisesRegex(lane.LaneHold, 'previous_lane_unsettled'):
            self.prepared()
        self.assertEqual(lane.RECORD.read_text(), '{')

    def test_candidate_identity_failure_has_its_own_code(self):
        prepared = self.prepared()
        self.installed.rename(self.rollback / 'kit-9')
        self.kit(self.installed, '2', 'b')
        (self.installed / 'VERSION').write_text('drift')
        with self.assertRaisesRegex(lane.LaneHold, 'candidate_unverifiable'):
            lane.bind(prepared)
        self.assertEqual(lane.load()['reason'], 'candidate_unverifiable')

    def no_op_reports(self, harness):
        def noop(*args, effect=None, **kwargs):
            if effect is not None:
                effect.update(known=True, changed=False, change_count=0, restarted_units=[])
        om_release.retired_preflight.side_effect = noop
        harness.mocks['pm_migrate'].side_effect = noop
        harness.mocks['guard_migrate'].side_effect = noop
        def config_noop(*args, effect=None, **kwargs):
            if effect is not None:
                effect.update(known=True, changed=False)
            return []
        harness.mocks['reconcile_config'].side_effect = config_noop
        harness.mocks['stage_hermes'].return_value['managed_changed'] = False

    def test_missing_unknown_or_changed_migration_effect_always_holds(self):
        bad_effects = (None, {}, [], {'known': False, 'changed': False}, {'known': True},
                       {'known': 1, 'changed': False}, {'known': True, 'changed': 0},
                       {'known': True, 'changed': True})
        for status in ('done', 'warning', 'skipped'):
            for effect in bad_effects:
                with self.subTest(status=status, effect=effect):
                    self.tx.phases = [{'name': 'admin-migrate', 'status': status, 'effect': effect}]
                    self.assertEqual(lane._irreversible(self.tx), 'admin-migrate')
        self.tx.phases = []
        self.assertEqual(lane._irreversible(self.tx), 'admin-migrate')
        for status in ('done', 'skipped'):
            self.tx.phases = [{'name': 'admin-migrate', 'status': status,
                               'effect': {'known': True, 'changed': False}}]
            self.assertIsNone(lane._irreversible(self.tx))
        self.tx.phases.append({'name': 'admin-migrate', 'status': 'skipped'})
        self.assertEqual(lane._irreversible(self.tx), 'admin-migrate')

    def test_warning_or_exception_migration_effect_is_unknown_and_changed(self):
        import om_admin_setup
        for answer in (['warning: catalog unreadable'], ['store setup', 'warning: policy unreadable'],
                       ['warning:unspaced'], PermissionError('synthetic migration failure')):
            with self.subTest(answer=answer):
                effect = {'known': True, 'changed': False, 'change_count': 0}
                kwargs = {'side_effect': answer} if isinstance(answer, Exception) else {'return_value': answer}
                with patch.object(om_admin_setup, 'migrate', **kwargs):
                    status, _ = om_release.migrate_admin(effect=effect)
                self.assertEqual(status, 'warning')
                self.assertEqual(effect, {'known': False, 'changed': True, 'change_count': None,
                                          'restarted_units': []})





    def test_migration_reports_prove_only_known_no_change(self):
        import om_admin_setup
        for answer, known, changed in (([], True, False), (['store'], True, True), (None, False, True)):
            effect = {}
            with patch.object(om_admin_setup, 'migrate', return_value=answer):
                om_release.migrate_admin(effect=effect)
            self.assertEqual((effect['known'], effect['changed']), (known, changed))
        for effect in ({'known': True, 'changed': True}, {}, None):
            self.tx.phases = [{'name': 'admin-migrate', 'status': 'done', 'effect': effect}]
            self.assertEqual(lane._irreversible(self.tx), 'admin-migrate')

    def test_restart_guard_uses_installer_inventory_and_ignores_advice(self):
        self.tx.relay = {'state': 'restarted'}
        self.assertIsNone(lane._irreversible(self.tx))
        self.assertEqual(lane._restarted_kit_units(self.tx), {om_release.RELAY_UNIT})
        self.tx.relay = None
        self.tx.browsers = {'example': {'state': 'pending', 'units': [om_release.RELAY_UNIT]}}
        self.assertEqual(lane._restarted_kit_units(self.tx), set())
        self.assertIsNone(lane._irreversible(self.tx))
        self.tx.phases.append({'name': 'example', 'restarted_units': ['zextra@instance.service']})
        self.assertEqual(lane._restarted_kit_units(self.tx), {'zextra@instance.service'})
        self.assertIsNone(lane._irreversible(self.tx))
        documents = {'/etc/systemd/system/new.service': 'ExecStart=' + str(self.installed / 'bin/command'),
                     '/etc/systemd/system/package.service': 'ExecStart=/usr/bin/package'}
        with patch.object(om_release, 'generated_documents', return_value=documents):
            self.assertEqual(self.actual_inventory(), {'new.service'})
        self.tx.phases[-1]['restarted_units'] = ['package.service']
        self.assertEqual(lane._restarted_kit_units(self.tx), set())
        self.assertIsNone(lane._irreversible(self.tx))

    actual_inventory = staticmethod(lane._kit_backed_units)





    def test_main_argv_bootstraps_retained_library_before_root_refusal(self):
        self.forward();script = self.installed / 'lib/om_release_lane.py'
        with patch.object(sys, 'argv', [str(script), 'recover', '--transaction', self.tx.id, '--json']), \
                patch.object(sys, 'path', list(sys.path)), patch.object(os, 'geteuid', return_value=1000), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(SystemExit) as ended:runpy.run_path(str(script), run_name='__main__')
            self.assertEqual(ended.exception.code, 1)
            self.assertEqual(sys.path[0], str(script.parent))
        self.assertEqual(json.loads(output.getvalue())['code'], 'recovery_root_required')



    def test_real_migration_wrappers_report_noop_and_unit_restart_separately(self):
        effect = {}
        with patch.object(om_release, 'capture', return_value=(1, 'disabled')):
            self.assertIsNone(om_release.migrate_password_manager(catalog={}, store=MagicMock(), effect=effect))
        self.assertEqual((effect['known'], effect['changed'], effect['change_count']), (True, False, 0))
        with patch.object(om_release, 'capture', return_value=(0, '')):
            om_release.migrate_cert_window_guard(effect=effect)
        self.assertEqual((effect['known'], effect['changed']), (True, False))
        self.assertEqual(effect['restarted_units'], [om_release.CERT_WINDOW_GUARD])

    def test_active_restore_refuses_new_apply_before_release_record_replacement(self):
        record = self.forward();record['status'] = 'RESTORE';lane.save(record)
        with Harness(a_plan([SOURCE_CHANGE])) as harness, contextlib.redirect_stdout(io.StringIO()):
            harness.record.write_text(json.dumps({'marker': 'keep original release record'}))
            before = harness.record.read_bytes()
            with self.assertRaisesRegex(lane.LaneHold, 'previous_lane_unsettled'):
                om_release.apply('dev')
            self.assertEqual(harness.record.read_bytes(), before)
            harness.mocks['sync_source'].assert_not_called()
        self.assertEqual(lane.load()['status'], 'RESTORE')

    def test_malformed_restore_state_is_typed_and_read_only(self):
        record = self.interrupt_after_exchange();record['restore'] = ['malformed'];lane.save(record)
        before = lane.RECORD.read_bytes()
        self.assertEqual(lane.recover(self.tx.id, self.snapshot)['code'], 'recovery_state_unreadable')
        self.assertEqual(lane.RECORD.read_bytes(), before)











    def temporary_admin_store(self):
        import om_admin_store
        store = om_admin_store.Store(self.root / 'admin', self.root / 'etc/admin-instance')
        store.init()
        return store

    def test_nonempty_maintenance_holds_instead_of_restoring_only_kit(self):
        for scope in ('system', 'orca', 'all'):
            with self.subTest(scope=scope), tempfile.TemporaryDirectory() as directory, \
                    self.subfixture(pathlib.Path(directory)):
                record = self.forward()
                self.tx.maintenance_scope = scope
                self.tx.maintenance = 'accepted'
                self.tx.phases.append({'name': 'maintenance', 'status': 'done'})
                self.tx.save()
                result = self.settle_fail()
                self.assertEqual((result['status'], result['code']), ('HOLD', 'irreversible_effect:maintenance'))
                self.assertEqual(lane.identity(self.installed), record['candidate'])
                self.exchange.assert_not_called()
        self.tx.maintenance = self.tx.maintenance_scope = None
        self.assertEqual(lane._irreversible(self.tx), 'maintenance')

    def test_real_rendered_unit_inventory_contains_relay_and_certificate_guard(self):
        original_open = pathlib.Path.open
        def repository_only(path, *args, **kwargs):
            self.assertFalse(path.is_relative_to(om_core.INSTALLED) or path.is_relative_to(om_core.VAR),
                             'real rendered inventory must not read installed or runtime state')
            return original_open(path, *args, **kwargs)
        with patch.object(om_release, 'visible_memory_gib', return_value=16), \
                patch.object(om_install, 'visible_memory_gib', return_value=16), \
                patch.object(om_install, 'hermes_admin_state', return_value=None), \
                patch.object(pathlib.Path, 'open', new=repository_only), \
                patch.object(lane, 'INSTALLED', om_core.INSTALLED):
            # Only compare the installed-path string in repository-rendered Exec lines.
            units = self.actual_inventory()
        self.assertIn(om_release.RELAY_UNIT, units)
        self.assertIn(om_release.CERT_WINDOW_GUARD, units)
















    def test_real_rendered_inventory_excludes_orca_service(self):
        original_open = pathlib.Path.open
        def repository_only(path, *args, **kwargs):
            self.assertFalse(path.is_relative_to(om_core.INSTALLED) or path.is_relative_to(om_core.VAR))
            return original_open(path, *args, **kwargs)
        with patch.object(om_release, 'visible_memory_gib', return_value=16), \
                patch.object(om_install, 'visible_memory_gib', return_value=16), \
                patch.object(om_install, 'hermes_admin_state', return_value=None), \
                patch.object(pathlib.Path, 'open', new=repository_only), \
                patch.object(lane, 'INSTALLED', om_core.INSTALLED):
            inventory = self.actual_inventory()
            self.assertTrue(inventory)
            self.assertIn(om_release.RELAY_UNIT, inventory)
            self.assertIn(om_release.CERT_WINDOW_GUARD, inventory)
            self.assertNotIn('orca-serve.service', inventory)





    def test_empty_restore_unit_list_skips_units_step(self):
        self.forward()
        with patch.object(lane, '_checkpoint', wraps=lane._checkpoint) as checkpoint, \
                patch.object(lane.subprocess, 'run') as run:
            result = self.settle_fail()
        self.assertEqual(result['status'], 'FAILED_RESTORED')
        self.assertEqual(result['record']['restore']['units'], [])
        self.assertEqual(result['record']['restore']['unit_progress'], {})
        self.assertNotIn('units', [call.args[1] for call in checkpoint.call_args_list])
        run.assert_not_called()


    def test_inventory_becoming_unreadable_before_intent_holds_without_exchange(self):
        self.forward()
        with patch.object(lane, '_restarted_kit_units', side_effect=ValueError('unmappable')), \
                patch.object(lane.subprocess, 'run') as run:
            result = self.settle_fail()
        self.assertEqual((result['status'], result['code']), ('HOLD', 'irreversible_effect:units'))
        self.assertIsNone(result['record']['restore'])
        self.exchange.assert_not_called()
        run.assert_not_called()





    def test_prepare_records_all_inventory_states_and_boot_bound_monotonic_start(self):
        self.unit_state.side_effect = lambda unit: 'inactive' if unit == om_release.CERT_WINDOW_GUARD else 'active'
        record = self.prepared()[0]
        facts = record['unit_baseline']
        self.assertEqual(facts['boot_id'], 'a' * 32)
        self.assertEqual(facts['monotonic_us'], 1000000)
        self.assertEqual(set(facts['states']), set(lane._observed_units(lane._kit_backed_units())))
        self.assertEqual(facts['states'][om_release.CERT_WINDOW_GUARD], 'inactive')
        self.assertIn('zextra@instance.service', facts['states'])
        self.assertLessEqual(len(facts['states']), lane.MAX_UNITS)
        self.exchange.assert_not_called()

    def test_unreadable_prepare_state_or_boot_holds_before_any_forward_or_exchange(self):
        for name, reason in (('_active_state', 'unit_state_unreadable'), ('_boot_id', 'boot_id_unreadable')):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory, self.subfixture(pathlib.Path(directory)):
                with patch.object(lane, name, side_effect=OSError('private probe text')):
                    with self.assertRaisesRegex(lane.LaneHold, reason):
                        self.prepared()
                self.assertEqual(lane.load()['reason'], reason)
                self.assertEqual(lane.identity(self.installed)['version'], '1')
                self.assertNotIn(b'private probe text', lane.RECORD.read_bytes())
                self.exchange.assert_not_called()

    def test_missing_or_unreadable_preforward_state_holds_before_exchange(self):
        for states in (None, {om_release.RELAY_UNIT: 'unreadable'}, {}):
            with self.subTest(states=states), tempfile.TemporaryDirectory() as directory, self.subfixture(pathlib.Path(directory)):
                record = self.forward()
                record['unit_baseline']['states'] = states
                lane.save(record)
                with patch.object(lane.subprocess, 'run') as run:
                    result = self.settle_fail()
                self.assertEqual((result['status'], result['code']), ('HOLD', 'unit_state_unreadable'))
                self.assertIsNone(result['record']['restore'])
                self.exchange.assert_not_called()
                run.assert_not_called()

    def test_only_selected_preforward_active_units_restart_and_other_states_are_named(self):
        inactive, failed, untouched = om_release.CERT_WINDOW_GUARD, 'zextra@one.service', 'zextra@a.service'
        self.unit_state.side_effect = lambda unit: {inactive: 'inactive', failed: 'failed'}.get(unit, 'active')
        self.forward()
        self.tx.relay = {'state': 'failed'}  # Candidate failed a restart of a previously active relay.
        self.tx.phases.append({'name': 'example', 'restarted_units': [inactive, failed]})
        self.tx.save()
        with patch.object(lane.subprocess, 'run', return_value=lane.subprocess.CompletedProcess([], 0)) as run:
            result = self.settle_fail()
        self.assertEqual(result['status'], 'FAILED_RESTORED')
        restore = result['record']['restore']
        self.assertEqual(restore['units'], [om_release.RELAY_UNIT])
        self.assertEqual(restore['left_as_before'], {inactive: 'inactive', failed: 'failed'})
        self.assertNotIn(untouched, restore['units'])
        self.assertNotIn(untouched, restore['left_as_before'])
        self.assertEqual([call.args[0] for call in run.call_args_list], [['systemctl', 'restart', om_release.RELAY_UNIT]])






    def test_bad_restart_names_hold_before_exchange_probe_p1(self):
        for unit in ('zextra@.service', 'zextra@bad!.service', 'zextra@a@b.service',
                     'zextra@bad\\escape.service', 'zextra@' + 'x' * 250 + '.service'):
            with self.subTest(unit=unit), tempfile.TemporaryDirectory() as directory, self.subfixture(pathlib.Path(directory)):
                record = self.forward()
                self.tx.phases = [{'name': 'admin-migrate', 'status': 'skipped',
                                   'effect': {'known': True, 'changed': False}},
                                  {'name': 'example', 'restarted_units': [unit]}]
                self.tx.save()
                with patch.object(lane.subprocess, 'run') as run:
                    result = self.settle_fail()
                self.assertEqual((result['status'], result['code']), ('HOLD', 'unit_name_invalid'))
                self.assertIsNone(result['record']['restore'])
                self.assertEqual(lane.identity(self.installed), record['candidate'])
                self.exchange.assert_not_called()
                run.assert_not_called()

    def test_restart_name_must_match_inventory_even_if_grammar_is_valid(self):
        self.forward()
        with patch.object(lane, '_restarted_kit_units', return_value={'foreign.service'}), \
                patch.object(lane.subprocess, 'run') as run:
            result = self.settle_fail()
        self.assertEqual((result['status'], result['code']), ('HOLD', 'unit_name_invalid'))
        self.exchange.assert_not_called()
        run.assert_not_called()

    def test_systemd_unit_name_grammar_accepts_hex_escape_and_rejects_options_and_templates(self):
        self.assertTrue(lane._unit_name_valid(r'extra@one\x2dtwo.service'))
        for unit in ('-option.service', '@one.service', 'extra@.service', 'extra@one/two.service',
                     r'extra@one\q.service', 'extra@one@two.service', '.service', 'x' * 256 + '.service'):
            with self.subTest(unit=unit):
                self.assertFalse(lane._unit_name_valid(unit))

    def test_restart_receipts_with_generated_config_hold_before_restore(self):
        instance = om_release.instances.MAIN
        automatic = {instance.unit('-controller'), instance.unit('-display')}
        with patch.object(lane, '_kit_backed_units', return_value={om_release.RELAY_UNIT, *automatic}):
            self.forward()
            self.tx.changes = {'GENERATED_CONFIG': ['/etc/systemd/system/' + instance.unit('-controller')]}
            self.tx.phases.append({'name': 'browser-engine', 'restarted_units': sorted(automatic)})
            self.tx.save()
            self.assertEqual(lane._restarted_kit_units(self.tx), automatic)
            with patch.object(lane.subprocess, 'run') as run:
                result = self.settle_fail()
        self.assertEqual((result['status'], result['code']), ('HOLD', 'irreversible_effect:GENERATED_CONFIG'))
        self.assertIsNone(result['record']['restore'])
        self.exchange.assert_not_called()
        run.assert_not_called()





    actual_active_state = staticmethod(lane._active_state)
    actual_unit_start = staticmethod(lane._unit_start)
    actual_boot_id = staticmethod(lane._boot_id)
    actual_loaded_units = staticmethod(lane._loaded_unit_names)

    def test_state_start_and_loaded_inventory_probes_are_bounded_and_validate_output(self):
        unit = om_release.RELAY_UNIT
        for method, output, expected in ((self.actual_active_state, 'active\n', 'active'),
                                          (self.actual_unit_start, '1234\n', 1234),
                                          (self.actual_loaded_units, unit + ' loaded active running description\n', {unit})):
            with self.subTest(method=method.__name__), \
                    patch.object(lane.subprocess, 'run', return_value=lane.subprocess.CompletedProcess([], 0, output)) as run:
                self.assertEqual(method() if method == self.actual_loaded_units else method(unit), expected)
            self.assertEqual(run.call_args.kwargs['timeout'], lane.UNIT_OBSERVATION_TIMEOUT)
            self.assertEqual(run.call_args.kwargs['stdin'], lane.subprocess.DEVNULL)
        for method, output in ((self.actual_active_state, 'unknown'), (self.actual_active_state, 'active\ninactive'),
                               (self.actual_unit_start, '-1'), (self.actual_unit_start, '1.0'),
                               (self.actual_unit_start, '9' * 21), (self.actual_active_state, 'a' * 65)):
            with self.subTest(output=output), \
                    patch.object(lane.subprocess, 'run', return_value=lane.subprocess.CompletedProcess([], 0, output)):
                with self.assertRaises(lane.Unreadable):
                    method(unit)
        with patch.object(lane.subprocess, 'run', side_effect=lane.subprocess.TimeoutExpired('systemctl', 10)):
            with self.assertRaises(lane.Unreadable):
                self.actual_active_state(unit)
        with patch.object(lane.subprocess, 'run', return_value=lane.subprocess.CompletedProcess([], 0, 'x' * 1048577)):
            with self.assertRaises(lane.Unreadable):
                self.actual_loaded_units()
        with patch.object(pathlib.Path, 'open', return_value=io.StringIO('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa\n')):
            self.assertEqual(self.actual_boot_id(), 'a' * 32)
        with patch.object(pathlib.Path, 'open', return_value=io.StringIO('bad')):
            with self.assertRaisesRegex(lane.Unreadable, 'boot_id_unreadable'):
                self.actual_boot_id()

    def test_inventory_state_capture_has_a_unit_count_bound(self):
        units = {'zextra@' + str(i) + '.service' for i in range(lane.MAX_UNITS + 1)}
        with patch.object(lane, '_loaded_unit_names', return_value=units):
            with self.assertRaisesRegex(lane.LaneHold, 'unit_state_unreadable'):
                self.prepared()
        self.assertLessEqual(len(lane.RECORD.read_bytes()), lane.MAX_RECORD_BYTES)
        self.exchange.assert_not_called()


    actual_unit_health = staticmethod(lane._unit_health)

    @staticmethod
    def health_output(**changes):
        values = {'ActiveState': 'active', 'SubState': 'running', 'NRestarts': '0',
                  'ExecMainStartTimestampMonotonic': '1000001'}
        values.update(changes)
        return ''.join(name + '=' + value + '\n' for name, value in values.items())





    def test_selected_inactive_or_failed_unit_changed_at_intent_holds_before_exchange(self):
        for before in ('inactive', 'failed'):
            for current in ('active', 'activating', 'reloading'):
                with self.subTest(before=before, current=current), tempfile.TemporaryDirectory() as directory, \
                        self.subfixture(pathlib.Path(directory)):
                    unit = om_release.CERT_WINDOW_GUARD
                    self.unit_state.side_effect = lambda name: before if name == unit else 'active'
                    record = self.forward()
                    self.unit_start.side_effect = lambda name: 1000001 if name == unit else 0
                    with patch.object(lane, '_active_state', return_value=current) as state, \
                            patch.object(lane.subprocess, 'run') as run:
                        result = self.settle_fail()
                    self.assertEqual((result['status'], result['code']), ('HOLD', 'unit_state_changed'))
                    state.assert_called_once_with(unit)
                    self.assertEqual(lane.identity(self.installed), record['candidate'])
                    self.assertIsNone(result['record']['restore'])
                    self.assertEqual(lane.load()['reason'], 'unit_state_changed')
                    self.exchange.assert_not_called()
                    run.assert_not_called()



    def test_external_engine_and_hermes_effects_hold_before_exchange(self):
        cases = [('browser_engine', value, 'browser-engine') for value in
                 (None, {}, [], 'unreadable', {'state': 'install'}, {'state': 'installed'},
                  {'state': 'failed'}, {'state': 'unknown'}, {'state': None})]
        cases += [('hermes', value, 'hermes') for value in
                  (None, {}, [], 'unreadable', {'state': 'current'},
                   *({'state': 'current', 'managed_changed': value} for value in (None, True, 0, 1)),
                   *({'state': state, 'managed_changed': False} for state in
                     ('staged', 'failed', 'blocked', 'not-installed', 'newer-installed', None)))]
        for field, value, reason in cases:
            with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as directory, \
                    self.subfixture(pathlib.Path(directory)):
                self.tx.browser_engine = {'state': 'absent'}
                self.tx.hermes = {'state': 'current', 'managed_changed': False}
                setattr(self.tx, field, value)
                self.forward()
                self.exchange.reset_mock()
                with patch.object(lane.subprocess, 'run') as run:
                    result = self.settle_fail()
                self.assertEqual((result['status'], result['code']), ('HOLD', 'irreversible_effect:' + reason))
                self.assertIsNone(result['record']['restore'])
                self.assertEqual(lane.identity(self.installed), result['record']['candidate'])
                self.exchange.assert_not_called()
                run.assert_not_called()

    def test_known_engine_and_provably_unchanged_hermes_allow_restore(self):
        for engine in ('absent', 'current'):
            with self.subTest(engine=engine), tempfile.TemporaryDirectory() as directory, \
                    self.subfixture(pathlib.Path(directory)):
                managed = self.root / 'managed.yaml'
                managed.write_text('unchanged\n')
                with patch.object(om_kit, 'INSTALLED', support.ROOT / 'kit'), \
                        patch.object(om_hermes_update, 'stage', return_value={'state': 'current', 'pending': False}), \
                        patch.object(om_hermes_update, 'account', return_value=object()), \
                        patch.object(om_hermes_paths, 'MANAGED', managed), \
                        patch.object(om_hermes_paths, 'read_admin_state', return_value=None), \
                        patch.object(om_hermes, 'ensure_settings', return_value={}), \
                        patch.object(om_hermes, 'write_managed', return_value=False) as write:
                    self.tx.hermes = om_release.stage_hermes([])
                write.assert_called_once_with({}, None)
                self.assertIs(self.tx.hermes['managed_changed'], False)
                self.tx.browser_engine = {'state': engine}
                self.forward()
                self.exchange.reset_mock()
                result = self.settle_fail()
                self.assertEqual(result['status'], 'FAILED_RESTORED')
                self.exchange.assert_called_once_with(self.installed, self.snapshot)
                self.assertEqual(lane.identity(self.installed), result['record']['prior'])

    def test_reconcile_config_requires_a_strict_no_change_report(self):
        for effect in (None, {}, [], {'known': False, 'changed': False}, {'known': True},
                       {'known': 1, 'changed': False}, {'known': True, 'changed': 0},
                       {'known': True, 'changed': True}):
            for status in ('done', 'warning', 'skipped'):
                with self.subTest(effect=effect, status=status):
                    self.tx.phases = [self.tx.phases[0], {'name': 'reconcile-config', 'status': status,
                                                         'effect': effect}]
                    self.assertEqual(lane._irreversible(self.tx), 'reconcile-config')
        self.tx.phases[-1]['effect'] = {'known': True, 'changed': False}
        self.assertIsNone(lane._irreversible(self.tx))
        self.tx.phases.append({'name': 'reconcile-config', 'status': 'done'})
        self.assertEqual(lane._irreversible(self.tx), 'reconcile-config')




class UnreadableFixture(lane.Unreadable):
    def __init__(self):
        super().__init__('fixture unverifiable')




class RecordAndHoldA3Tests(unittest.TestCase):
    """A3 Record and hold (#168): frozen worker, plain JSON record, highest attempted, hold, Stop check."""

    def _make_kit(self, root: pathlib.Path, version: str, commit_char: str) -> pathlib.Path:
        import hashlib
        (root / 'lib').mkdir(parents=True, exist_ok=True)
        (root / 'bin').mkdir(parents=True, exist_ok=True)
        (root / 'VERSION').write_text(version + '\n')
        (root / 'bin/omctl').write_text('#!/bin/sh\necho ok\n')
        (root / 'bin/omctl').chmod(0o755)
        (root / 'lib/om_install.py').write_text('DOCKER_FREE_DEV_KIT = True\n')
        (root / 'lib/om_core.py').write_text('# kit ' + version + '\n')
        (root / lane.RELEASE_FILE).write_text(json.dumps({
            'version': version, 'source_commit': commit_char * 40,
        }) + '\n')
        manifest = {
            str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*') if p.is_file()
        }
        (root / lane.MANIFEST_FILE).write_text(json.dumps(manifest, sort_keys=True) + '\n')
        return root

    def test_frozen_worker_verdict_hold_and_mail_with_unusable_installed_folder(self):
        import subprocess
        import om_release_jobs as jobs
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            pyz = base / 'worker.pyz'
            jobs._snapshot(pyz)
            unusable = base / 'installed'
            unusable.mkdir()
            (unusable / 'lib').mkdir()
            (unusable / 'lib/om_release_lane.py').write_text('raise RuntimeError("must never load new code")\n')
            os.chmod(unusable, 0o000)
            try:
                var_dir = base / 'var'
                var_dir.mkdir()
                rec = var_dir / 'release-lane.json'
                rec.write_text(json.dumps({
                    'schema': 1, 'transaction_id': 'a' * 32, 'status': 'FORWARD', 'phase': 'FORWARD',
                    'prior': None, 'candidate': None, 'snapshot': None, 'baseline': None,
                    'checks': {}, 'reason': '', 'restore': None,
                }) + '\n')
                os.chmod(rec, 0o600)
                job_dir = var_dir / 'jobs'
                job_dir.mkdir()
                log = job_dir / ('1' * 40 + '-' + '2' * 32 + '.log')
                log.write_text('FAIL: simulated candidate failure\n')
                job_file = log.with_suffix('.json')
                job = {
                    'id': '1' * 40 + '-' + '2' * 32, 'kind': 'install', 'commit': '1' * 40,
                    'run': 'run_deadbeef0001', 'log': str(log), 'created': 1.0,
                    'state': 'failed', 'step': 'verdict',
                }
                job_file.write_text(json.dumps(job) + '\n')

                probe = (
                    "import json, os, pathlib, sys, zipfile\n"
                    "pyz = pathlib.Path(sys.argv[1])\n"
                    "rec = pathlib.Path(sys.argv[2])\n"
                    "job_file = pathlib.Path(sys.argv[3])\n"
                    "sys.path = [str(pyz)] + [p for p in sys.path if 'kit/lib' not in p and '/usr/local/lib/om' not in p]\n"
                    "import om_release_lane as rl\n"
                    "import om_release_jobs as rj\n"
                    "rl.RECORD = rec\n"
                    "rl.ROOT_UID = os.getuid()\n"
                    "rl.INSTALLED = pathlib.Path(sys.argv[4])\n"
                    "notices = []\n"
                    "held = rl.reconcile_interrupted(notify=notices.append)\n"
                    "assert held is not None and held['status'] == 'HOLD' and held.get('interrupted') is True, held\n"
                    "assert len(notices) == 1, notices\n"
                    "rj._directory = lambda kind: job_file.parent\n"
                    "rj.core.uidgid = lambda: (os.getuid(), os.getgid())\n"
                    "rj.os.chown = lambda *a, **kw: None\n"
                    "class FakeOrca:\n"
                    "    def __init__(self, timeout=30): pass\n"
                    "    def orca(self, *words, write=False):\n"
                    "        return {'ok': True, 'result': {'message': {'id': 'msg_frozen_ok'}}}\n"
                    "rj.LocalOrca = FakeOrca\n"
                    "job = json.loads(job_file.read_text())\n"
                    "rc = rj._finish(job)\n"
                    "assert rc == 0, rc\n"
                    "saved = json.loads(job_file.read_text())\n"
                    "assert saved['mail'] == 'msg_frozen_ok', saved\n"
                    "prefixes = tuple(str(pathlib.Path(p).resolve()) for p in (pyz, sys.base_prefix, sys.prefix, sys.exec_prefix, sys.base_exec_prefix))\n"
                    "bad = []\n"
                    "for name, mod in list(sys.modules.items()):\n"
                    "    f = getattr(mod, '__file__', None)\n"
                    "    if not f:\n"
                    "        continue\n"
                    "    rp = str(pathlib.Path(f).resolve()) if os.path.exists(f) else f\n"
                    "    if not any(rp.startswith(px) for px in prefixes):\n"
                    "        bad.append((name, f))\n"
                    "assert not bad, f'Loaded outside frozen .pyz/stdlib: {bad}'\n"
                    "print('FROZEN_OK')\n"
                )
                proc = subprocess.run(
                    [sys.executable, '-I', '-c', probe, str(pyz), str(rec), str(job_file), str(unusable)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + '\n' + proc.stderr)
                self.assertIn('FROZEN_OK', proc.stdout)
            finally:
                os.chmod(unusable, 0o700)

    def test_record_written_before_exchange_and_highest_attempted_survives_archiving(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            installed = self._make_kit(base / 'installed', '4.1.635', 'a')
            cand636 = self._make_kit(base / 'cand-636', '4.1.636', 'b')
            rollback = base / 'rollback'
            rollback.mkdir()
            rec = base / 'release-lane.json'
            with patch.object(lane, 'INSTALLED', installed), patch.object(lane, 'ROLLBACK', rollback), \
                    patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROOT_UID', os.getuid()), \
                    patch.object(lane, 'INSTALL_LANE_ENABLED', True), \
                    patch.object(lane, '_prepare_units', return_value={}):
                tx = om_release.Transaction('1' * 32, 'dev', 'now', from_version='4.1.635', to_version='4.1.636', source_commit='b' * 40)
                lane.prepare(tx, candidate=cand636)
                on_disk = json.loads(rec.read_text())
                self.assertEqual(on_disk['prior']['version'], '4.1.635')
                self.assertEqual(on_disk['candidate']['version'], '4.1.636')
                self.assertEqual(on_disk['highest_attempted_version'], '4.1.636')
                # Settle by hand (FAILED) and archive: 4.1.636 stays blocked, 4.1.637 is allowed
                lane._finish(on_disk, 'FAILED', 'candidate_failed')
                lane._archive_previous()
                rec.unlink()
                self.assertEqual(lane.highest_attempted(), '4.1.636')
                self.assertTrue(lane.version_blocked('4.1.636'))
                self.assertFalse(lane.version_blocked('4.1.637'))

    def test_power_cut_unreadable_record_and_leftover_old_dir_hold_and_call(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            installed = self._make_kit(base / 'installed', '4.1.635', 'a')
            rollback = base / 'rollback'
            rollback.mkdir()
            rec = base / 'release-lane.json'
            with patch.object(lane, 'INSTALLED', installed), patch.object(lane, 'ROLLBACK', rollback), \
                    patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROOT_UID', os.getuid()), \
                    patch.object(lane, 'INSTALL_LANE_ENABLED', True):
                # 1. Missing record
                self.assertEqual(lane.read_record(), ('missing', None))
                # 2. Unreadable / unknown status -> NEVER missing; holds and notifies
                rec.write_text('{bad json')
                os.chmod(rec, 0o600)
                status, _ = lane.read_record()
                self.assertEqual(status, 'unreadable')
                calls = []
                held = lane.reconcile_interrupted(notify=calls.append)
                self.assertEqual(held['status'], 'HOLD')
                self.assertEqual(len(calls), 1)
                # 3. Power cut during FORWARD -> marks HOLD + interrupted=True and calls once
                lane.save({'schema': 1, 'transaction_id': 'c' * 32, 'status': 'FORWARD', 'phase': 'FORWARD',
                           'prior': None, 'candidate': None, 'snapshot': None, 'baseline': None,
                           'checks': {}, 'reason': '', 'restore': None})
                calls.clear()
                held = lane.reconcile_interrupted(notify=calls.append)
                self.assertEqual(held['status'], 'HOLD')
                self.assertTrue(held['interrupted'])
                self.assertEqual(len(calls), 1)
                # 4. Leftover .om-old-* blocks start and notifies
                rec.unlink()
                leftover = installed.parent / '.om-old-12345'
                leftover.mkdir()
                calls.clear()
                held = lane.reconcile_interrupted(notify=calls.append)
                self.assertEqual(held['status'], 'HOLD')
                self.assertIn('.om-old-12345', held['reason'])
                self.assertEqual(len(calls), 1)

    def test_stop_mode_and_epoch_change_inside_lock_stops_before_exchange(self):
        import om_admin_setup, om_admin_store
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            store = om_admin_store.Store(base / 'admin')
            installed = self._make_kit(base / 'installed', '4.1.635', 'a')
            rollback = base / 'rollback'
            rollback.mkdir()
            rec = base / 'release-lane.json'

            # a1.3: With INSTALL_LANE_ENABLED=False, BOTH manual and detached apply ignore Stop (same as main)
            for detached in (False, True):
                env_patch = patch.dict(os.environ, {'OM_DETACHED_RELEASE': '1'} if detached else {}, clear=False)
                with env_patch, patch.object(lane, 'INSTALL_LANE_ENABLED', False), \
                        patch.object(om_admin_setup, 'store', return_value=store), \
                        patch.object(store, 'state', return_value={'mode': 'stopped', 'epoch': 9}), \
                        Harness(a_plan([SOURCE_CHANGE])) as h, contextlib.redirect_stdout(io.StringIO()):
                    if not detached:
                        os.environ.pop('OM_DETACHED_RELEASE', None)
                    self.assertEqual(om_release.apply('dev'), 0)
                    self.assertEqual(h.tx()['status'], 'complete')
                    h.mocks['sync_source'].assert_called_once()

            # a1.1: With INSTALL_LANE_ENABLED=True, epoch bump during baseline stops BOTH full and identity-only
            # promotion before exchange without advancing highest_attempted_version
            for identity_only in (False, True):
                rec.unlink(missing_ok=True)
                for p in rollback.glob('release-lane-*'):
                    p.unlink()
                state_box = {'epoch': 1}

                def read_state():
                    return {'mode': 'normal', 'epoch': state_box['epoch']}

                def bump_during_baseline(*a, **kw):
                    state_box['epoch'] = 2
                    return {'failing': [], 'coverage': [], 'observed': [], 'excluded': {},
                            'excluded_pass_count': 0, 'hermes': 'pass', 'digest': '0' * 64}

                plan = a_plan([] if identity_only else [SOURCE_CHANGE])
                plan.from_version, plan.to_version = '4.1.635', '4.1.636'
                with patch.object(lane, 'INSTALL_LANE_ENABLED', True), \
                        patch.object(lane, 'INSTALLED', installed), \
                        patch.object(lane, 'ROLLBACK', rollback), \
                        patch.object(lane, 'RECORD', rec), \
                        patch.object(lane, 'ROOT_UID', os.getuid()), \
                        patch.object(lane, '_prepare_units', side_effect=bump_during_baseline), \
                        patch.object(om_release, 'preflight_apply', return_value={'ok': True, 'refusals': []}), \
                        patch.object(om_admin_setup, 'store', return_value=store), \
                        patch.object(store, 'state', side_effect=read_state), \
                        Harness(plan) as h, contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(om_release.ControlStopError):
                        om_release.apply('dev')
                    h.mocks['sync_source'].assert_not_called()
                    h.mocks['sync_release_identity'].assert_not_called()
                    self.assertEqual(h.tx()['status'], 'stopped')
                    self.assertIsNone(lane.highest_attempted())

            # a1.2: Control file disappearing between first and second read refuses when INSTALL_LANE_ENABLED=True
            rec.unlink(missing_ok=True)
            calls = {'n': 0}

            def disappear_on_second():
                calls['n'] += 1
                if calls['n'] >= 2:
                    raise FileNotFoundError('/var/lib/om/admin/state.json')
                return {'mode': 'normal', 'epoch': 1}

            with patch.object(lane, 'INSTALL_LANE_ENABLED', True), \
                    patch.object(lane, 'INSTALLED', installed), \
                    patch.object(lane, 'ROLLBACK', rollback), \
                    patch.object(lane, 'RECORD', rec), \
                    patch.object(lane, 'ROOT_UID', os.getuid()), \
                    patch.object(lane, '_prepare_units', return_value={}), \
                    patch.object(om_release, 'preflight_apply', return_value={'ok': True, 'refusals': []}), \
                    patch.object(om_admin_setup, 'store', return_value=store), \
                    patch.object(store, 'state', side_effect=disappear_on_second), \
                    Harness(a_plan([SOURCE_CHANGE])) as h, contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(om_release.ControlStopError):
                    om_release.apply('dev')
                h.mocks['sync_source'].assert_not_called()

    def test_manual_install_with_install_lane_off_keeps_working_unchanged(self):
        with patch.object(lane, 'INSTALL_LANE_ENABLED', False):
            with Harness(a_plan([SOURCE_CHANGE])) as h, contextlib.redirect_stdout(io.StringIO()):
                rc = om_release.apply('dev')
                self.assertEqual(rc, 0)
                self.assertEqual(h.tx()['status'], 'complete')
                h.mocks['sync_source'].assert_called_once()

    def test_frozen_modules_closed_over_top_level_imports(self):
        import ast
        import om_release_jobs as jobs
        lib = support.ROOT / 'kit/lib'
        frozen = set(jobs.FROZEN_MODULES) | {'om_release_jobs'}
        missing = []
        for mod in sorted(frozen):
            tree = ast.parse((lib / (mod + '.py')).read_text(encoding='utf-8'))
            for node in tree.body:
                if isinstance(node, ast.Import):
                    names = [a.name.split('.')[0] for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module.split('.')[0]]
                else:
                    continue
                for name in names:
                    if (name.startswith('om_') or name == 'omctl') and name not in frozen:
                        missing.append((mod, name))
        self.assertEqual(missing, [], f'Unfrozen top-level imports: {missing}')

    def test_frozen_pyz_install_broken_after_swap_and_retry_paths(self):
        import subprocess
        import om_release_jobs as jobs
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            pyz = base / 'worker.pyz'
            jobs._snapshot(pyz)
            # (a) Real .pyz + fallback kit/lib: _install reaches stubbed omctl and reads receipt
            probe_install = (
                "import json, os, pathlib, sys\n"
                "pyz, kit_lib, tmp = sys.argv[1], sys.argv[2], pathlib.Path(sys.argv[3])\n"
                "sys.path = [pyz] + [p for p in sys.path if 'kit/lib' not in p and '/usr/local/lib/om' not in p] + [kit_lib]\n"
                "import om_release_jobs as rj\n"
                "rj._directory = lambda kind: tmp\n"
                "rj.core.uidgid = lambda: (os.getuid(), os.getgid())\n"
                "rj.os.chown = lambda *a, **kw: None\n"
                "called = []\n"
                "receipt = {'id': 'a'*32, 'to_version': '0.6.637', 'services': {}, 'hermes': {'pending': False}, 'browser_controllers': {}}\n"
                "rj._installed_transaction = lambda commit: receipt if called else None\n"
                "def fake_exec(job, step, argv, env=None):\n"
                "    called.append(argv)\n"
                "    return 0\n"
                "rj._execute = fake_exec\n"
                "rj._check_projects = lambda job: 0\n"
                "rj._check_capabilities = lambda job: 0\n"
                "job = {'id': '1'*40 + '-' + '2'*32, 'kind': 'install', 'commit': '1'*40, 'run': 'run_lead',\n"
                "       'log': str(tmp / 'j.log'), 'created': 1.0, 'state': 'running', 'step': 'unit start'}\n"
                "(tmp / (job['id'] + '.json')).write_text(json.dumps(job))\n"
                "rc = rj._install(job)\n"
                "assert rc == 0 and len(called) == 1 and called[0][:4] == [rj.INSTALL, 'host', 'update', 'apply'], (rc, called)\n"
                "print('INSTALL_OK')\n"
            )
            p_a = subprocess.run([sys.executable, '-I', '-c', probe_install, str(pyz), str(support.ROOT / 'kit/lib'), str(base)],
                                 capture_output=True, text=True, check=False)
            self.assertEqual(p_a.returncode, 0, p_a.stdout + '\n' + p_a.stderr)
            self.assertIn('INSTALL_OK', p_a.stdout)

            # (b) Broken installed folder at import -> _run holds (state='held') and _finish mails from frozen .pyz
            broken_lib = base / 'broken_lib'
            broken_lib.mkdir()
            (broken_lib / 'om_release.py').write_text('def broken(:\n')
            probe_broken = (
                "import json, os, pathlib, sys\n"
                "pyz, broken, tmp = sys.argv[1], sys.argv[2], pathlib.Path(sys.argv[3])\n"
                "sys.path = [pyz] + [p for p in sys.path if 'kit/lib' not in p and '/usr/local/lib/om' not in p] + [broken]\n"
                "import om_release_jobs as rj\n"
                "rj._directory = lambda kind: tmp\n"
                "rj.core.uidgid = lambda: (os.getuid(), os.getgid())\n"
                "rj.os.chown = lambda *a, **kw: None\n"
                "class FakeOrca:\n"
                "    def __init__(self, timeout=30): pass\n"
                "    def orca(self, *words, write=False):\n"
                "        return {'ok': True, 'result': {'message': {'id': 'msg_held_ok'}}}\n"
                "rj.LocalOrca = FakeOrca\n"
                "log = tmp / 'broken.log'; log.write_text('starting\\n')\n"
                "job = {'id': '3'*40 + '-' + '4'*32, 'kind': 'install', 'commit': '3'*40, 'run': 'run_lead',\n"
                "       'log': str(log), 'created': 1.0, 'state': 'queued', 'step': 'unit start'}\n"
                "jf = tmp / (job['id'] + '.json'); jf.write_text(json.dumps(job))\n"
                "rc = rj._run(job)\n"
                "assert rc == 1, rc\n"
                "saved = json.loads(jf.read_text())\n"
                "assert saved['state'] == 'held', saved\n"
                "assert rj._finish(saved) == 0\n"
                "mailed = json.loads(jf.read_text())\n"
                "assert mailed['mail'] == 'msg_held_ok', mailed\n"
                "print('BROKEN_HELD_MAILED_OK')\n"
            )
            p_b = subprocess.run([sys.executable, '-I', '-c', probe_broken, str(pyz), str(broken_lib), str(base)],
                                 capture_output=True, text=True, check=False)
            self.assertEqual(p_b.returncode, 0, p_b.stdout + '\n' + p_b.stderr)
            self.assertIn('BROKEN_HELD_MAILED_OK', p_b.stdout)

            # (c) Retry path from .pyz reaches activate_changed_services (stub)
            probe_retry = (
                "import contextlib, json, os, pathlib, sys\n"
                "pyz, kit_lib, tmp = sys.argv[1], sys.argv[2], pathlib.Path(sys.argv[3])\n"
                "sys.path = [pyz] + [p for p in sys.path if 'kit/lib' not in p and '/usr/local/lib/om' not in p] + [kit_lib]\n"
                "import om_release_jobs as rj, om_release, om_hold\n"
                "rj.management_lock = contextlib.nullcontext\n"
                "om_hold.assert_no_hold = lambda *a, **kw: None\n"
                "tx = om_release.Transaction('b'*32, 'dev', 'now', services={'om-browser.service': {'state': 'pending'}})\n"
                "tx.save = lambda *a, **kw: None\n"
                "om_release.Transaction.load = classmethod(lambda cls, path=None: tx)\n"
                "rj._installed_transaction = lambda commit: {'id': 'b'*32}\n"
                "activated = []\n"
                "om_release.activate_changed_services = lambda t, ch, res, only=None: activated.append(set(only or ()))\n"
                "om_release.browser_controller_restarts = lambda: {}\n"
                "om_release._record_controller_activation = lambda t, only=None: None\n"
                "job = {'id': '5'*40 + '-' + '6'*32, 'kind': 'install', 'commit': '5'*40, 'transaction': 'b'*32,\n"
                "       'resumes': 'prior', 'controller_units': ['om-browser.service']}\n"
                "rj._retry_controllers(job)\n"
                "assert activated == [{'om-browser.service'}], activated\n"
                "print('RETRY_OK')\n"
            )
            p_c = subprocess.run([sys.executable, '-I', '-c', probe_retry, str(pyz), str(support.ROOT / 'kit/lib'), str(base)],
                                 capture_output=True, text=True, check=False)
            self.assertEqual(p_c.returncode, 0, p_c.stdout + '\n' + p_c.stderr)
            self.assertIn('RETRY_OK', p_c.stdout)

    def test_hold_record_manual_apply_clears_while_automatic_start_stays_held(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            installed = self._make_kit(base / 'installed', '4.1.635', 'a')
            rollback = base / 'rollback'
            rollback.mkdir()
            rec = base / 'release-lane.json'
            with patch.object(lane, 'INSTALLED', installed), patch.object(lane, 'ROLLBACK', rollback), \
                    patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROOT_UID', os.getuid()), \
                    patch.object(lane, 'INSTALL_LANE_ENABLED', True), \
                    patch.object(lane, '_prepare_units', return_value={}):
                lane.save({'schema': 1, 'transaction_id': 'd' * 32, 'status': 'HOLD', 'phase': 'HOLD',
                           'prior': None, 'candidate': None, 'highest_attempted_version': '4.1.636',
                           'interrupted': True, 'snapshot': None, 'baseline': None,
                           'checks': {}, 'reason': 'interrupted_forward', 'restore': None})
                # Automatic start stays held
                held = lane.reconcile_interrupted()
                self.assertIsNotNone(held)
                self.assertEqual(held['status'], 'HOLD')
                # Manual apply archives the HOLD record and goes through
                tx = om_release.Transaction('e' * 32, 'dev', 'now', from_version='4.1.635', to_version='4.1.637', source_commit='c' * 40)
                lane.prepare(tx)
                self.assertTrue((rollback / ('release-lane-' + 'd' * 32 + '.json')).is_file())
                self.assertEqual(lane.load()['transaction_id'], 'e' * 32)
                self.assertEqual(lane.load()['highest_attempted_version'], '4.1.637')

    def test_a3_corrections_recursion_oversize_unreadable_archives_and_pre_exchange_digest(self):
        import subprocess
        import om_release_jobs as jobs
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            installed = self._make_kit(base / 'installed', '4.1.635', 'a')
            rollback = base / 'rollback'
            rollback.mkdir()
            rec = base / 'release-lane.json'
            with patch.object(lane, 'INSTALLED', installed), patch.object(lane, 'ROLLBACK', rollback), \
                    patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROOT_UID', os.getuid()), \
                    patch.object(lane, 'INSTALL_LANE_ENABLED', True), \
                    patch.object(lane, '_prepare_units', return_value={}):
                # a1.6: deeply nested JSON (<64 KiB) classified as unreadable (no RecursionError)
                rec.write_text('[' * 5000 + ']' * 5000)
                os.chmod(rec, 0o600)
                status, _ = lane.read_record()
                self.assertEqual(status, 'unreadable')

                # a1.6: near-64KiB FORWARD record exceeding bound on _finish still notifies HOLD & preserves record
                pad = 'x' * (lane.MAX_RECORD_BYTES - 300)
                lane.save({'schema': 1, 'transaction_id': 'f' * 32, 'status': 'FORWARD', 'phase': 'FORWARD',
                           'prior': None, 'candidate': None, 'snapshot': None, 'baseline': None,
                           'checks': {'pad': pad}, 'reason': '', 'restore': None})
                before_raw = rec.read_bytes()
                notified = []
                held = lane.reconcile_interrupted(notify=notified.append)
                self.assertEqual(held['status'], 'HOLD')
                self.assertEqual(len(notified), 1)
                self.assertEqual(rec.read_bytes(), before_raw)

                # a1.7: release-lane-unreadable-* evidence file is skipped; corrupt 32-hex archive raises LaneHold;
                # prepare() seeds highest_attempted_version from archive when live RECORD is missing
                rec.unlink()
                unreadable_ev = rollback / 'release-lane-unreadable-20261228T000000Z.json'
                unreadable_ev.write_text('{corrupt evidence')
                os.chmod(unreadable_ev, 0o600)
                lane.save({'schema': 1, 'transaction_id': '1' * 32, 'status': 'FAILED', 'phase': 'FAILED',
                           'prior': None, 'candidate': None, 'highest_attempted_version': '4.1.636',
                           'interrupted': False, 'snapshot': None, 'baseline': None,
                           'checks': {}, 'reason': 'failed', 'restore': None})
                lane._archive_previous()
                rec.unlink()
                self.assertEqual(lane.highest_attempted(), '4.1.636')
                # Lower manual attempt (4.1.635) cannot lower recorded max 4.1.636
                tx_low = om_release.Transaction('2' * 32, 'dev', 'now', from_version='4.1.635', to_version='4.1.635', source_commit='a' * 40)
                lane.prepare(tx_low)
                self.assertEqual(lane.load()['highest_attempted_version'], '4.1.636')
                # Corrupt 32-hex archive raises explicit LaneHold
                bad_arch = rollback / ('release-lane-' + '9' * 32 + '.json')
                bad_arch.write_text('{corrupt')
                os.chmod(bad_arch, 0o600)
                with self.assertRaisesRegex(lane.LaneHold, 'previous_lane_unsettled'):
                    lane.highest_attempted()
                bad_arch.unlink()

                # a1.8: unreadable record guide names stat/mv procedure, not ordinary apply
                self.assertIn('mv --no-clobber', lane.UNREADABLE_CLEAR_GUIDE)
                self.assertNotIn('host update apply', lane.UNREADABLE_CLEAR_GUIDE)

            # a1.4: .pyz pre-imports om_orca_update before swap so _check_capabilities survives broken fallback
            pyz = base / 'worker.pyz'
            jobs._snapshot(pyz)
            fallback = base / 'fallback_lib'
            fallback.mkdir()
            for p in (support.ROOT / 'kit/lib').glob('*.py'):
                (fallback / p.name).write_bytes(p.read_bytes())
            if (support.ROOT / 'kit/lib/omctl').is_dir():
                import shutil
                shutil.copytree(support.ROOT / 'kit/lib/omctl', fallback / 'omctl')
            probe_cap = (
                "import contextlib, json, os, pathlib, sys\n"
                "pyz, fb, tmp = sys.argv[1], pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3])\n"
                "sys.path = [pyz] + [p for p in sys.path if 'kit/lib' not in p and '/usr/local/lib/om' not in p] + [str(fb)]\n"
                "import om_release_jobs as rj\n"
                "rj._directory = lambda kind: tmp\n"
                "rj.core.uidgid = lambda: (os.getuid(), os.getgid())\n"
                "rj.os.chown = lambda *a, **kw: None\n"
                "receipt = {'id': 'a'*32, 'to_version': '0.6.637', 'services': {}, 'hermes': {'pending': False}, 'browser_controllers': {}}\n"
                "ran = []\n"
                "def fake_exec(job, step, argv, env=None):\n"
                "    ran.append(True)\n"
                "    (fb / 'om_orca_update.py').write_text('def broken(:\\n')\n"
                "    return 0\n"
                "rj._execute = fake_exec\n"
                "rj._installed_transaction = lambda commit: receipt if ran else None\n"
                "rj._check_projects = lambda job: 0\n"
                "import om_release, om_telegram_relay\n"
                "tx_file = tmp / 'tx.json'\n"
                "tx_file.write_text(json.dumps({'id': 'a'*32}) + '\\n')\n"
                "om_release.RECORD = tx_file\n"
                "om_release.read_release_receipt = lambda *a, **kw: json.loads(tx_file.read_text())\n"
                "om_release._seat_admission_peer = lambda pid: {'pid': pid}\n"
                "om_telegram_relay.exchange = lambda *a, **kw: {'ok': True, 'capabilities': ['a']}\n"
                "rj.management_lock = lambda: (importlib.import_module('om_orca_update'), contextlib.nullcontext())[1]\n"
                "import importlib\n"
                "job = {'id': '7'*40 + '-' + '8'*32, 'kind': 'install', 'commit': '7'*40, 'run': 'run_lead',\n"
                "       'log': str(tmp / 'cap.log'), 'created': 1.0, 'state': 'running', 'step': 'unit start'}\n"
                "(tmp / (job['id'] + '.json')).write_text(json.dumps(job))\n"
                "rc = rj._install(job)\n"
                "assert rc == 0, rc\n"
                "print('CAP_PREIMPORT_OK')\n"
            )
            p_cap = subprocess.run([sys.executable, '-I', '-c', probe_cap, str(pyz), str(fallback), str(base)],
                                   capture_output=True, text=True, check=False)
            self.assertEqual(p_cap.returncode, 0, p_cap.stdout + '\n' + p_cap.stderr)
            self.assertIn('CAP_PREIMPORT_OK', p_cap.stdout)

            # a1.5: production apply() records candidate manifest_sha256 matching claimed_identity(INSTALLED) before exchange
            rec.unlink(missing_ok=True)
            for p in rollback.glob('release-lane-*'):
                p.unlink()
            seen_before_exchange = {}

            def fake_exchange(stage, dest):
                seen_before_exchange['record'] = json.loads(rec.read_text())
                seen_before_exchange['stage_id'] = lane.claimed_identity(stage)
                tmp_swap = dest.with_name('.tmp-swap')
                dest.rename(tmp_swap)
                stage.rename(dest)
                tmp_swap.rename(stage)

            kit_src = base / 'kit_src'
            (kit_src / 'lib').mkdir(parents=True)
            (kit_src / 'bin').mkdir(parents=True)
            (kit_src / 'lib/om_install.py').write_text('DOCKER_FREE_DEV_KIT = True\n')
            (kit_src / 'bin/omctl').write_text('#!/bin/sh\necho ok\n')
            (kit_src / 'bin/omctl').chmod(0o755)
            store = __import__('om_admin_store').Store(base / 'admin2')
            import om_admin_setup
            with contextlib.ExitStack() as stack:
                for target, attr, val in (
                    (lane, 'INSTALL_LANE_ENABLED', True), (lane, 'INSTALLED', installed),
                    (lane, 'ROLLBACK', rollback), (lane, 'RECORD', rec),
                    (lane, 'ROOT_UID', os.getuid()),
                    (om_install, 'KIT', kit_src), (om_install, 'DEST', installed),
                    (om_install, 'ROLLBACK', rollback), (om_install, 'BINDIR', base / 'bin'),
                ):
                    stack.enter_context(patch.object(target, attr, val))
                stack.enter_context(patch.object(lane, '_prepare_units', return_value={}))
                stack.enter_context(patch.object(om_release, 'preflight_apply', return_value={'ok': True, 'refusals': []}))
                stack.enter_context(patch.object(om_admin_setup, 'store', return_value=store))
                stack.enter_context(patch.object(store, 'state', return_value={'mode': 'normal', 'epoch': 1}))
                stack.enter_context(patch.object(om_install, 'release_document', return_value={
                    'schema_version': 1, 'version': '4.1.636', 'source_commit': 'b' * 40, 'manifest_digest': '2' * 64,
                }))
                stack.enter_context(patch.object(om_install, 'exchange_dirs', side_effect=fake_exchange))
                stack.enter_context(patch.object(om_install, 'policy_sources', return_value={}))
                stack.enter_context(patch.object(om_install, 'confirm'))
                stack.enter_context(patch.object(om_install, '_precompile_stage'))
                stack.enter_context(patch.object(om_install, 'fsync_tree'))
                stack.enter_context(patch.object(om_install, 'fsync_directory'))
                h = stack.enter_context(Harness(a_plan([SOURCE_CHANGE])))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                (base / 'bin').mkdir(exist_ok=True)
                h.mocks['sync_source'].side_effect = lambda role, orca_recovery=False, **kw: om_install._sync_source(role, **kw)
                om_release.apply('dev')
                self.assertIn('record', seen_before_exchange)
                self.assertEqual(
                    seen_before_exchange['record']['candidate']['manifest_sha256'],
                    seen_before_exchange['stage_id']['manifest_sha256'],
                )
                self.assertEqual(
                    seen_before_exchange['record']['candidate']['manifest_sha256'],
                    lane.claimed_identity(installed)['manifest_sha256'],
                )

    def test_a2_corrections_stop_after_record_candidate_corrupt_metadata_and_rollback_deps(self):
        import om_admin_setup, om_admin_store
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            installed = self._make_kit(base / 'installed', '4.1.635', 'a')
            rollback = base / 'rollback'
            rollback.mkdir()
            rec = base / 'release-lane.json'
            with patch.object(lane, 'INSTALLED', installed), patch.object(lane, 'ROLLBACK', rollback), \
                    patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROOT_UID', os.getuid()), \
                    patch.object(lane, 'INSTALL_LANE_ENABLED', True):
                # a2.2: corrupt highest_attempted_version ([]) in live record or archive is unreadable / LaneHold
                bad_arch = rollback / ('release-lane-' + 'a' * 32 + '.json')
                bad_arch.write_text(json.dumps({
                    'schema': 1, 'transaction_id': 'a' * 32, 'status': 'FAILED',
                    'highest_attempted_version': [], 'interrupted': False,
                }) + '\n')
                os.chmod(bad_arch, 0o600)
                with self.assertRaisesRegex(lane.LaneHold, 'previous_lane_unsettled'):
                    lane.version_blocked('4.1.636')
                bad_arch.unlink()

                rec.write_text(json.dumps({
                    'schema': 1, 'transaction_id': 'b' * 32, 'status': 'HOLD',
                    'highest_attempted_version': '4.1.636', 'interrupted': 'yes',
                }) + '\n')
                os.chmod(rec, 0o600)
                self.assertEqual(lane.read_record()[0], 'unreadable')
                # Numeric 32-digit transaction_id must be rejected as unreadable
                rec.write_text(json.dumps({
                    'schema': 1, 'transaction_id': 10 ** 31, 'status': 'HOLD',
                }) + '\n')
                os.chmod(rec, 0o600)
                self.assertEqual(lane.read_record()[0], 'unreadable')
                rec.unlink()

                # a2.3: archived stopped_before_exchange HOLD with snapshot=None has no rollback dependency
                stopped_arch = rollback / ('release-lane-' + 'c' * 32 + '.json')
                stopped_arch.write_text(json.dumps({
                    'schema': 1, 'transaction_id': 'c' * 32, 'status': 'HOLD',
                    'reason': 'stopped_before_exchange', 'snapshot': None, 'restore': None,
                }) + '\n')
                os.chmod(stopped_arch, 0o600)
                self.assertEqual(lane.rollback_dependencies(rollback), set())
                stopped_arch.unlink()

                # a2.4: UNREADABLE_CLEAR_GUIDE references MAINTAIN.md before mv --no-clobber
                self.assertIn('MAINTAIN.md', lane.UNREADABLE_CLEAR_GUIDE)

            # a2.1: epoch change during record_candidate stops BOTH full and identity-only promotion before exchange
            kit_src = base / 'kit_src'
            (kit_src / 'lib').mkdir(parents=True)
            (kit_src / 'bin').mkdir(parents=True)
            (kit_src / 'lib/om_install.py').write_text('DOCKER_FREE_DEV_KIT = True\n')
            (kit_src / 'bin/omctl').write_text('#!/bin/sh\necho ok\n')
            (kit_src / 'bin/omctl').chmod(0o755)
            (base / 'bin').mkdir(exist_ok=True)
            store = om_admin_store.Store(base / 'admin3')
            for identity_only in (False, True):
                rec.unlink(missing_ok=True)
                for p in rollback.glob('release-lane-*'):
                    p.unlink()
                epoch_box = {'epoch': 1}
                real_record_candidate = lane.record_candidate

                def record_then_bump(prepared, stage):
                    real_record_candidate(prepared, stage)
                    epoch_box['epoch'] = 2

                plan = a_plan([] if identity_only else [SOURCE_CHANGE])
                plan.from_version, plan.to_version = '4.1.635', '4.1.636'
                with contextlib.ExitStack() as stack:
                    for target, attr, val in (
                        (lane, 'INSTALL_LANE_ENABLED', True), (lane, 'INSTALLED', installed),
                        (lane, 'ROLLBACK', rollback), (lane, 'RECORD', rec),
                        (lane, 'ROOT_UID', os.getuid()),
                        (om_install, 'KIT', kit_src), (om_install, 'DEST', installed),
                        (om_install, 'ROLLBACK', rollback), (om_install, 'BINDIR', base / 'bin'),
                    ):
                        stack.enter_context(patch.object(target, attr, val))
                    stack.enter_context(patch.object(lane, '_prepare_units', return_value={}))
                    stack.enter_context(patch.object(lane, 'record_candidate', side_effect=record_then_bump))
                    stack.enter_context(patch.object(om_admin_setup, 'store', return_value=store))
                    stack.enter_context(patch.object(store, 'state', side_effect=lambda: {'mode': 'normal', 'epoch': epoch_box['epoch']}))
                    stack.enter_context(patch.object(om_install, 'release_document', return_value={
                        'schema_version': 1, 'version': '4.1.636', 'source_commit': 'b' * 40, 'manifest_digest': '2' * 64,
                    }))
                    ex = stack.enter_context(patch.object(om_install, 'exchange_dirs'))
                    stack.enter_context(patch.object(om_install, 'policy_sources', return_value={}))
                    stack.enter_context(patch.object(om_install, 'confirm'))
                    stack.enter_context(patch.object(om_install, '_precompile_stage'))
                    stack.enter_context(patch.object(om_install, 'fsync_tree'))
                    stack.enter_context(patch.object(om_install, 'fsync_directory'))
                    stack.enter_context(patch.object(om_install, 'changed_paths', return_value={}))
                    stack.enter_context(patch('om_kit.integrity', return_value=([], False)))
                    h = stack.enter_context(Harness(plan))
                    stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                    h.mocks['sync_source'].side_effect = lambda role, orca_recovery=False, **kw: om_install._sync_source(role, **kw)
                    h.mocks['sync_release_identity'].side_effect = lambda role, orca_recovery=False, **kw: (om_install._sync_source(role, identity_only=True, **kw), True)[1]
                    with self.assertRaises(om_release.ControlStopError):
                        om_release.apply('dev')
                    ex.assert_not_called()
                    self.assertEqual(h.tx()['status'], 'stopped')
                    self.assertEqual(lane.load()['reason'], 'stopped_before_exchange')
                    self.assertIsNone(lane.highest_attempted())

            # Maintenance hold (StageDHoldError) at first and second before_exchange call (full & identity-only)
            import om_hold
            for hold_call in (1, 2):
                for identity_only in (False, True):
                    rec.unlink(missing_ok=True)
                    for p in rollback.glob('release-lane-*'):
                        p.unlink()
                    promote_calls = {'n': 0}

                    def arm_hold(boundary=''):
                        if boundary == 'release.promote':
                            promote_calls['n'] += 1
                            if promote_calls['n'] >= hold_call + 1:
                                raise om_hold.StageDHoldError('Maintenance hold active')

                    plan = a_plan([] if identity_only else [SOURCE_CHANGE])
                    plan.from_version, plan.to_version = '4.1.635', '4.1.636'
                    with contextlib.ExitStack() as stack:
                        for target, attr, val in (
                            (lane, 'INSTALL_LANE_ENABLED', True), (lane, 'INSTALLED', installed),
                            (lane, 'ROLLBACK', rollback), (lane, 'RECORD', rec),
                            (lane, 'ROOT_UID', os.getuid()),
                            (om_install, 'KIT', kit_src), (om_install, 'DEST', installed),
                            (om_install, 'ROLLBACK', rollback), (om_install, 'BINDIR', base / 'bin'),
                        ):
                            stack.enter_context(patch.object(target, attr, val))
                        stack.enter_context(patch.object(lane, '_prepare_units', return_value={}))
                        stack.enter_context(patch.object(om_admin_setup, 'store', return_value=store))
                        stack.enter_context(patch.object(store, 'state', return_value={'mode': 'normal', 'epoch': 1}))
                        stack.enter_context(patch.object(om_install, 'release_document', return_value={
                            'schema_version': 1, 'version': '4.1.636', 'source_commit': 'b' * 40, 'manifest_digest': '2' * 64,
                        }))
                        ex = stack.enter_context(patch.object(om_install, 'exchange_dirs'))
                        stack.enter_context(patch.object(om_install, 'policy_sources', return_value={}))
                        stack.enter_context(patch.object(om_install, 'confirm'))
                        stack.enter_context(patch.object(om_install, '_precompile_stage'))
                        stack.enter_context(patch.object(om_install, 'fsync_tree'))
                        stack.enter_context(patch.object(om_install, 'fsync_directory'))
                        stack.enter_context(patch.object(om_install, 'changed_paths', return_value={}))
                        stack.enter_context(patch('om_kit.integrity', return_value=([], False)))
                        stack.enter_context(patch('om_hold.assert_no_hold', side_effect=arm_hold))
                        h = stack.enter_context(Harness(plan))
                        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                        h.mocks['sync_source'].side_effect = lambda role, orca_recovery=False, **kw: om_install._sync_source(role, **kw)
                        h.mocks['sync_release_identity'].side_effect = lambda role, orca_recovery=False, **kw: (om_install._sync_source(role, identity_only=True, **kw), True)[1]
                        with self.assertRaises(om_hold.StageDHoldError):
                            om_release.apply('dev')
                        ex.assert_not_called()
                        self.assertEqual(lane.load()['status'], 'HOLD')
                        self.assertEqual(lane.load()['reason'], 'stopped_before_exchange')
                        self.assertIsNone(lane.highest_attempted())


class UnifiedVerdictAndReturnA4Tests(unittest.TestCase):
    """Red-first tests for #168 A4: unified verdict, bounded auto-return (switch OFF), a3.1/a3.2, accept removal."""

    def _make_kit(self, root: pathlib.Path, version: str, commit: str, *, prior_protocol: bool = True):
        import hashlib
        (root / 'lib').mkdir(parents=True, exist_ok=True)
        (root / 'bin').mkdir(parents=True, exist_ok=True)
        (root / 'VERSION').write_text(version + '\n')
        (root / 'release.json').write_text(json.dumps({
            'schema_version': 1, 'version': version, 'source_commit': commit,
        }))
        lane_src = 'PRIOR_RECOVER_PROTOCOL = 2\n' if prior_protocol else '# legacy lane without prior recover\n'
        (root / 'lib/om_release_lane.py').write_text(lane_src)
        (root / 'bin/omctl').write_text('#!/usr/bin/env python3\nprint("omctl")\n')
        (root / 'bin/omctl').chmod(0o755)
        manifest = {rel: hashlib.sha256((root / rel).read_bytes()).hexdigest()
                    for rel in sorted(('VERSION', 'release.json', 'lib/om_release_lane.py', 'bin/omctl'))}
        (root / om_core.MANIFEST_FILE).write_text(json.dumps(manifest))
        return root

    def test_a3_1_abort_before_exchange_drops_unit_baseline_on_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec = pathlib.Path(tmp) / 'release-lane.json'
            record = {
                'schema': 1, 'transaction_id': 'a' * 32, 'status': 'FORWARD', 'phase': 'FORWARD',
                'highest_attempted_version': '5.0.2', 'interrupted': False, 'reason': '',
                'unit_baseline': {'boot_id': '0' * 32, 'monotonic_us': 1, 'states': {f'u{i}.service': 'active' for i in range(3500)}},
            }
            with patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROOT_UID', os.getuid()):
                lane.abort_before_exchange((record, set()), '5.0.1')
                saved = lane.load()
                self.assertEqual(saved['status'], 'HOLD')
                self.assertEqual(saved['reason'], 'stopped_before_exchange')
                self.assertEqual(saved['highest_attempted_version'], '5.0.1')
                self.assertNotIn('unit_baseline', saved)

    def test_a3_2_highest_attempted_rejects_archive_filename_id_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            rec = base / 'release-lane.json'
            rollback = base / 'rollback'
            rollback.mkdir()
            bad_archive = rollback / ('release-lane-' + 'a' * 32 + '.json')
            bad_archive.write_text(json.dumps({
                'schema': 1, 'transaction_id': 'b' * 32, 'status': 'COMPLETE',
                'highest_attempted_version': '5.0.9', 'interrupted': False, 'reason': '',
            }) + '\n')
            bad_archive.chmod(0o600)
            with (patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROLLBACK', rollback),
                  patch.object(lane, 'ROOT_UID', os.getuid())):
                with self.assertRaises(lane.LaneHold) as ctx:
                    lane.highest_attempted()
                self.assertEqual(str(ctx.exception), 'previous_lane_unsettled')

    def test_auto_return_switch_off_by_default_holds_and_records_highest(self):
        self.assertTrue(lane.INSTALL_LANE_ENABLED)
        self.assertFalse(lane.AUTO_RETURN_ENABLED)
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            installed = self._make_kit(base / 'installed', '5.0.2', 'b' * 40)
            snapshot = self._make_kit(base / 'rollback/kit-1', '5.0.1', 'a' * 40, prior_protocol=True)
            rec = base / 'release-lane.json'
            with (patch.object(lane, 'INSTALLED', installed), patch.object(lane, 'ROLLBACK', base / 'rollback'),
                  patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROOT_UID', os.getuid())):
                record = {
                    'schema': 1, 'transaction_id': 'c' * 32, 'status': 'FORWARD', 'phase': 'FORWARD',
                    'prior': lane.claimed_identity(snapshot),
                    'candidate': lane.claimed_identity(installed),
                    'highest_attempted_version': '5.0.2', 'interrupted': False,
                    'snapshot': str(snapshot), 'restorable': True,
                    'snapshot_manifest_sha256': lane.claimed_identity(snapshot)['manifest_sha256'],
                    'prior_runner_sha256': lane.digest((snapshot / 'lib/om_release_lane.py').read_bytes()),
                    'prior_recover_capable': True,
                    'unit_baseline': {'boot_id': '0' * 32, 'monotonic_us': 1, 'states': {}},
                    'reason': '', 'restore': None,
                }
                lane.save(record)
                tx = SimpleNamespace(
                    id='c' * 32, role='dev', status='complete', to_version='5.0.2', source_sha='b' * 40,
                    changes={}, runtime_policy_staged=False, maintenance=None, maintenance_scope='',
                    pending_activation=[], pending_activation_unknown=False,
                    relay=None, browser=None, browsers={},
                    browser_engine={'state': 'current'}, hermes={'state': 'current', 'managed_changed': False},
                    phases=[{'name': 'admin-migrate', 'effect': {'known': True, 'changed': False}}],
                )
                with (patch.object(lane, 'verdict', return_value={
                          'outcome': 'fail', 'reason': 'command_startup_failed', 'checks': {}, 'unrelated_failed_units': [],
                      }),
                      patch.object(lane, '_exchange') as ex,
                      patch('subprocess.run') as sub):
                    result = lane.evaluate_and_settle(record, tx=tx)
                self.assertEqual(result['status'], 'HOLD')
                self.assertEqual(result['reason'], 'auto_return_disabled')
                self.assertEqual(lane.load()['highest_attempted_version'], '5.0.2')
                ex.assert_not_called()
                sub.assert_not_called()

    def test_unified_verdict_five_definite_failure_classes_and_unknown_holds(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            installed = self._make_kit(base / 'installed', '5.0.2', 'b' * 40)
            with patch.object(lane, 'INSTALLED', installed), patch.object(lane, 'ROOT_UID', os.getuid()):
                cand = lane.claimed_identity(installed)
                record = {
                    'schema': 1, 'transaction_id': 'd' * 32, 'status': 'FORWARD',
                    'candidate': cand, 'unit_baseline': {
                        'boot_id': '0' * 32, 'monotonic_us': 10,
                        'states': {om_release.RELAY_UNIT: 'active', 'unrelated-pre.service': 'failed',
                                   'unrelated-new.service': 'active'},
                    },
                }
                tx = SimpleNamespace(
                    id='d' * 32, relay={'state': 'restarted'}, browser=None, browsers={}, phases=[],
                )
                # 1. Definite failure: candidate identity mismatch
                bad_rec = {**record, 'candidate': {**cand, 'version': '5.0.9'}}
                with (patch('om_kit.integrity', return_value=([], False)),
                      patch.object(lane.time, 'sleep'),
                      patch.object(lane, '_kit_backed_units', return_value={om_release.RELAY_UNIT}),
                      patch.object(lane, '_loaded_unit_names', return_value={om_release.RELAY_UNIT, 'unrelated-pre.service', 'unrelated-new.service'}),
                      patch.object(lane, '_unit_state_and_result', return_value=('simple', 'active', 'running', 'success', 0, 20)),
                      patch.object(lane, '_active_state', side_effect=lambda u: 'failed' if u.startswith('unrelated-') else 'active')):
                    v = lane.verdict(bad_rec, tx=tx, check_command=lambda: ('pass', 'ok'), check_admission=lambda: ('pass', 'ok'))
                    self.assertEqual(v['outcome'], 'fail')
                    self.assertEqual(v['checks']['identity']['status'], 'fail')
                # 2. Definite failure: command startup failed
                with (patch('om_kit.integrity', return_value=([], False)),
                      patch.object(lane.time, 'sleep'),
                      patch.object(lane, '_kit_backed_units', return_value={om_release.RELAY_UNIT}),
                      patch.object(lane, '_loaded_unit_names', return_value={om_release.RELAY_UNIT}),
                      patch.object(lane, '_unit_state_and_result', return_value=('simple', 'active', 'running', 'success', 0, 20))):
                    v = lane.verdict(record, tx=tx, check_command=lambda: ('fail', 'command_startup_failed'), check_admission=lambda: ('pass', 'ok'))
                    self.assertEqual(v['outcome'], 'fail')
                    self.assertEqual(v['checks']['command']['status'], 'fail')
                # 3. Definite failure: local admission failed
                with (patch('om_kit.integrity', return_value=([], False)),
                      patch.object(lane.time, 'sleep'),
                      patch.object(lane, '_kit_backed_units', return_value={om_release.RELAY_UNIT}),
                      patch.object(lane, '_loaded_unit_names', return_value={om_release.RELAY_UNIT}),
                      patch.object(lane, '_unit_state_and_result', return_value=('simple', 'active', 'running', 'success', 0, 20))):
                    v = lane.verdict(record, tx=tx, check_command=lambda: ('pass', 'ok'), check_admission=lambda: ('fail', 'admission_failed'))
                    self.assertEqual(v['outcome'], 'fail')
                    self.assertEqual(v['checks']['admission']['status'], 'fail')
                # 4. Definite failure: touched active service failed
                with (patch('om_kit.integrity', return_value=([], False)),
                      patch.object(lane.time, 'sleep'),
                      patch.object(lane, '_kit_backed_units', return_value={om_release.RELAY_UNIT}),
                      patch.object(lane, '_loaded_unit_names', return_value={om_release.RELAY_UNIT}),
                      patch.object(lane, '_unit_state_and_result', return_value=('simple', 'failed', 'failed', 'exit-code', 1, 20))):
                    v = lane.verdict(record, tx=tx, check_command=lambda: ('pass', 'ok'), check_admission=lambda: ('pass', 'ok'))
                    self.assertEqual(v['outcome'], 'fail')
                    self.assertEqual(v['checks']['services']['status'], 'fail')
                # 5. Child nonzero exit after exchange -> definite fail
                with (patch('om_kit.integrity', return_value=([], False)),
                      patch.object(lane.time, 'sleep'),
                      patch.object(lane, '_kit_backed_units', return_value=set()),
                      patch.object(lane, '_loaded_unit_names', return_value=set())):
                    v_exit = lane.verdict(record, tx=tx, child_exit=1,
                                          check_command=lambda: ('pass', 'ok'), check_admission=lambda: ('pass', 'ok'))
                    self.assertEqual(v_exit['outcome'], 'fail')
                    self.assertEqual(v_exit['checks']['child']['status'], 'fail')
                # 6. Partial integrity -> unknown (HOLD)
                with (patch('om_kit.integrity', return_value=([], True)),
                      patch.object(lane.time, 'sleep'),
                      patch.object(lane, '_kit_backed_units', return_value=set()),
                      patch.object(lane, '_loaded_unit_names', return_value=set())):
                    v_part = lane.verdict(record, tx=tx, check_command=lambda: ('pass', 'ok'), check_admission=lambda: ('pass', 'ok'))
                    self.assertEqual(v_part['outcome'], 'unknown')
                # 7. Pre-existing failed unit is no failure; newly failed untouched unit is named in unrelated_failed_units
                with (patch('om_kit.integrity', return_value=([], False)),
                      patch.object(lane.time, 'sleep'),
                      patch.object(lane, '_kit_backed_units', return_value={om_release.RELAY_UNIT}),
                      patch.object(lane, '_loaded_unit_names', return_value={om_release.RELAY_UNIT, 'unrelated-pre.service', 'unrelated-new.service'}),
                      patch.object(lane, '_unit_state_and_result', return_value=('simple', 'active', 'running', 'success', 0, 20)),
                      patch.object(lane, '_active_state', side_effect=lambda u: 'failed' if u.startswith('unrelated-') else 'active')):
                    v_ok = lane.verdict(record, tx=tx, check_command=lambda: ('pass', 'ok'), check_admission=lambda: ('pass', 'ok'))
                    self.assertEqual(v_ok['outcome'], 'pass')
                    self.assertEqual(v_ok['unrelated_failed_units'], ['unrelated-new.service'])

    def test_first_install_after_a4_old_prior_copy_without_recover_holds(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            installed = self._make_kit(base / 'installed', '5.0.2', 'b' * 40, prior_protocol=True)
            old_prior = self._make_kit(base / 'rollback/kit-1', '5.0.1', 'a' * 40, prior_protocol=False)
            rec = base / 'release-lane.json'
            with (patch.object(lane, 'INSTALLED', installed), patch.object(lane, 'ROLLBACK', base / 'rollback'),
                  patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROOT_UID', os.getuid()),
                  patch.object(lane, 'AUTO_RETURN_ENABLED', True)):
                self.assertFalse(lane.prior_supports_recover(old_prior))
                self.assertTrue(lane.prior_supports_recover(installed))
                record = {
                    'schema': 1, 'transaction_id': 'e' * 32, 'status': 'FORWARD', 'phase': 'FORWARD',
                    'prior': lane.claimed_identity(old_prior),
                    'candidate': lane.claimed_identity(installed),
                    'highest_attempted_version': '5.0.2', 'interrupted': False,
                    'snapshot': str(old_prior), 'restorable': True,
                    'snapshot_manifest_sha256': lane.claimed_identity(old_prior)['manifest_sha256'],
                    'prior_runner_sha256': lane.digest((old_prior / 'lib/om_release_lane.py').read_bytes()),
                    'prior_recover_capable': False,
                    'unit_baseline': {'boot_id': '0' * 32, 'monotonic_us': 1, 'states': {}},
                    'reason': '', 'restore': None,
                }
                lane.save(record)
                tx = SimpleNamespace(
                    id='e' * 32, role='dev', status='complete', to_version='5.0.2', source_sha='b' * 40,
                    changes={}, runtime_policy_staged=False, maintenance=None, maintenance_scope='',
                    pending_activation=[], pending_activation_unknown=False,
                    relay=None, browser=None, browsers={},
                    browser_engine={'state': 'current'}, hermes={'state': 'current', 'managed_changed': False},
                    phases=[{'name': 'admin-migrate', 'effect': {'known': True, 'changed': False}}],
                )
                with (patch.object(lane, 'verdict', return_value={
                          'outcome': 'fail', 'reason': 'command_startup_failed', 'checks': {}, 'unrelated_failed_units': [],
                      }),
                      patch('subprocess.run') as sub):
                    result = lane.evaluate_and_settle(record, tx=tx)
                self.assertEqual(result['status'], 'HOLD')
                self.assertEqual(result['reason'], 'prior_recover_unsupported')
                sub.assert_not_called()

    def test_hold_only_boundaries_never_auto_return(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            installed = self._make_kit(base / 'installed', '5.0.2', 'b' * 40)
            snapshot = self._make_kit(base / 'rollback/kit-1', '5.0.1', 'a' * 40, prior_protocol=True)
            rec = base / 'release-lane.json'
            with (patch.object(lane, 'INSTALLED', installed), patch.object(lane, 'ROLLBACK', base / 'rollback'),
                  patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROOT_UID', os.getuid()),
                  patch.object(lane, 'AUTO_RETURN_ENABLED', True)):
                base_rec = {
                    'schema': 1, 'transaction_id': 'f' * 32, 'status': 'FORWARD', 'phase': 'FORWARD',
                    'prior': lane.claimed_identity(snapshot), 'candidate': lane.claimed_identity(installed),
                    'highest_attempted_version': '5.0.2', 'interrupted': False,
                    'snapshot': str(snapshot), 'restorable': True,
                    'snapshot_manifest_sha256': lane.claimed_identity(snapshot)['manifest_sha256'],
                    'prior_runner_sha256': lane.digest((snapshot / 'lib/om_release_lane.py').read_bytes()),
                    'prior_recover_capable': True,
                    'unit_baseline': {'boot_id': '0' * 32, 'monotonic_us': 1, 'states': {}},
                    'reason': '', 'restore': None,
                }
                base_tx = dict(
                    id='f' * 32, role='dev', status='complete', to_version='5.0.2', source_sha='b' * 40,
                    changes={}, runtime_policy_staged=False, maintenance=None, maintenance_scope='',
                    pending_activation=[], pending_activation_unknown=False,
                    relay=None, browser=None, browsers={},
                    browser_engine={'state': 'current'}, hermes={'state': 'current', 'managed_changed': False},
                    phases=[{'name': 'admin-migrate', 'effect': {'known': True, 'changed': False}}],
                )
                cases = [
                    ('orca_pending', {}, {'pending_activation': ['orca-serve.service']}),
                    ('runtime_policy', {}, {'runtime_policy_staged': True}),
                    ('maintenance', {}, {'maintenance': 'requested', 'maintenance_scope': 'system'}),
                    ('one_way_migration', {}, {'phases': [{'name': 'admin-migrate', 'effect': {'known': True, 'changed': True}}]}),
                    ('active_restore', {'status': 'RESTORE'}, {}),
                ]
                for label, rec_patch, tx_patch in cases:
                    with self.subTest(case=label):
                        reason = lane.hold_reason_for_return({**base_rec, **rec_patch}, SimpleNamespace(**{**base_tx, **tx_patch}))
                        self.assertTrue(reason, f'expected HOLD reason for {label}')

    def test_host_update_accept_removed_from_registry_and_om_kit(self):
        import om_kit
        from omctl.registry import REGISTRY
        self.assertFalse(hasattr(om_kit, 'host_update_accept'))
        paths = {spec.path for spec in REGISTRY}
        self.assertNotIn(('host', 'update', 'accept'), paths)
        self.assertNotIn(('host', 'update', 'accept', 'plan'), paths)

    def test_prior_copy_recover_runs_flushed_exchange_and_restores_prior(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            installed = self._make_kit(base / 'installed', '5.0.2', 'b' * 40, prior_protocol=True)
            snapshot = self._make_kit(base / 'rollback/kit-1', '5.0.1', 'a' * 40, prior_protocol=True)
            rec = base / 'release-lane.json'
            with (patch.object(lane, 'INSTALLED', installed), patch.object(lane, 'ROLLBACK', base / 'rollback'),
                  patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROOT_UID', os.getuid()),
                  patch.object(lane, 'BINDIR', base / 'bin'), patch.object(os, 'geteuid', return_value=0)):
                (base / 'bin').mkdir()
                prior_id = lane.claimed_identity(snapshot)
                cand_id = lane.claimed_identity(installed)
                runner_sha = lane.digest((snapshot / 'lib/om_release_lane.py').read_bytes())
                record = {
                    'schema': 1, 'transaction_id': '9' * 32, 'status': 'RESTORE', 'phase': 'RESTORE',
                    'prior': prior_id, 'candidate': cand_id, 'highest_attempted_version': '5.0.2',
                    'interrupted': False, 'snapshot': str(snapshot), 'restorable': True,
                    'snapshot_manifest_sha256': prior_id['manifest_sha256'],
                    'prior_runner_sha256': runner_sha, 'prior_recover_capable': True, 'reason': '',
                    'restore': {
                        'state': 'restore_intent_recorded', 'step': 'exchange',
                        'installed_path': str(installed), 'snapshot_path': str(snapshot),
                        'failed_path': str(snapshot), 'runner_path': str(snapshot),
                        'runner_sha256': runner_sha, 'runner_manifest_sha256': prior_id['manifest_sha256'],
                        'prior_inode': lane._inode(snapshot), 'candidate_inode': lane._inode(installed),
                        'prior_manifest_sha256': prior_id['manifest_sha256'],
                        'failed_manifest_sha256': cand_id['manifest_sha256'],
                        'checks': {}, 'units': [], 'left_as_before': {}, 'unit_progress': {},
                    },
                }
                lane.save(record)

                def fake_exchange(left, right):
                    tmp_swap = base / '.swap'
                    os.rename(left, tmp_swap)
                    os.rename(right, left)
                    os.rename(tmp_swap, right)

                with (patch('om_core.require_host'),
                      patch.object(lane, '_require_live_settings', return_value=True),
                      patch('om_release.transaction_lock', return_value=contextlib.nullcontext()),
                      patch('om_install.require_docker_free_kit'),
                      patch.object(lane, '_exchange', side_effect=fake_exchange),
                      patch.object(lane, '_aliases'),
                      patch('om_kit.integrity', return_value=([], False))):
                    result = lane.recover('9' * 32, kit=snapshot)
                self.assertEqual(result['status'], 'FAILED_RESTORED')
                self.assertEqual(lane.claimed_identity(installed), prior_id)

    def test_point3_lock_release_reentrant_refusal_two_process_lock_busy_and_reconcile_restore(self):
        import fcntl
        import subprocess as sp
        import om_orca_update

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            installed = self._make_kit(base / 'installed', '5.0.2', 'b' * 40, prior_protocol=True)
            snapshot = self._make_kit(base / 'rollback/kit-1', '5.0.1', 'a' * 40, prior_protocol=True)
            rec = base / 'release-lane.json'
            lock_file = base / 'management.lock'
            with (patch.object(lane, 'INSTALLED', installed), patch.object(lane, 'ROLLBACK', base / 'rollback'),
                  patch.object(lane, 'RECORD', rec), patch.object(lane, 'ROOT_UID', os.getuid()),
                  patch.object(lane, 'INSTALL_LANE_ENABLED', True)):
                prior_id = lane.claimed_identity(snapshot)
                cand_id = lane.claimed_identity(installed)
                runner_sha = lane.digest((snapshot / 'lib/om_release_lane.py').read_bytes())
                cmd = f'sudo python3 -I {snapshot}/lib/om_release_lane.py recover --transaction ' + '8' * 32
                record = {
                    'schema': 1, 'transaction_id': '8' * 32, 'status': 'RESTORE', 'phase': 'RESTORE',
                    'prior': prior_id, 'candidate': cand_id, 'highest_attempted_version': '5.0.2',
                    'interrupted': False, 'snapshot': str(snapshot), 'restorable': True,
                    'snapshot_manifest_sha256': prior_id['manifest_sha256'],
                    'prior_runner_sha256': runner_sha, 'prior_recover_capable': True, 'reason': '',
                    'restore': {
                        'state': 'restore_intent_recorded', 'step': 'exchange',
                        'installed_path': str(installed), 'snapshot_path': str(snapshot),
                        'failed_path': str(snapshot), 'runner_path': str(snapshot),
                        'runner_sha256': runner_sha, 'runner_manifest_sha256': prior_id['manifest_sha256'],
                        'recovery_command': cmd,
                        'prior_inode': lane._inode(snapshot), 'candidate_inode': lane._inode(installed),
                        'prior_manifest_sha256': prior_id['manifest_sha256'],
                        'failed_manifest_sha256': cand_id['manifest_sha256'],
                        'checks': {}, 'units': [], 'left_as_before': {}, 'unit_progress': {},
                    },
                }
                lane.save(record)
                # 3a: reentrant management lock still held refuses run_pending_recover
                with patch.object(om_orca_update, '_MANAGEMENT_DEPTH', 1):
                    with self.assertRaisesRegex(lane.LaneHold, 'management_lock_still_held'):
                        lane.run_pending_recover({'recovery': 'restore_intent_recorded', 'record': record})
                # 3b: check_previous refuses new install while RESTORE record exists
                with self.assertRaisesRegex(lane.LaneHold, 'previous_lane_unsettled'):
                    lane.check_previous()
                # 3c: reconcile_interrupted reports RESTORE with recovery_command and mutates nothing
                before_bytes = rec.read_bytes()
                rep = lane.reconcile_interrupted()
                self.assertEqual(rep['status'], 'RESTORE')
                self.assertEqual(rep['recovery_command'], cmd)
                self.assertEqual(rec.read_bytes(), before_bytes)
                # 3b two-process real flock: child holds flock -> run_pending_recover gets lock_busy and leaves RESTORE
                holder = sp.Popen(
                    [sys.executable, '-c',
                     f'import fcntl, sys, time; f = open({str(lock_file)!r}, "w"); fcntl.flock(f, fcntl.LOCK_EX); print("LOCKED", flush=True); sys.stdin.read()'],
                    stdin=sp.PIPE, stdout=sp.PIPE, text=True,
                )
                try:
                    self.assertEqual(holder.stdout.readline().strip(), 'LOCKED')
                    def real_lock_recover(snap, tx_id):
                        with open(lock_file, 'r+') as f:
                            try:
                                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                fcntl.flock(f, fcntl.LOCK_UN)
                                return sp.CompletedProcess([], 0, '{"status":"FAILED_RESTORED"}', '')
                            except BlockingIOError:
                                return sp.CompletedProcess([], 1, '{"status":"RESTORE","code":"lock_busy"}', '')
                    with patch.object(lane, '_invoke_prior_recover', side_effect=real_lock_recover):
                        res = lane.run_pending_recover({'recovery': 'restore_intent_recorded', 'record': record})
                    self.assertEqual(res['status'], 'RESTORE')
                    self.assertEqual(res['code'], 'lock_busy')
                    self.assertEqual(res['recovery_command'], cmd)
                    self.assertEqual(lane.load()['status'], 'RESTORE')
                finally:
                    holder.stdin.close()
                    holder.wait(timeout=10)

    def test_point5_services_settle_delay_crash_activating_and_oneshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            installed = self._make_kit(base / 'installed', '5.0.2', 'b' * 40)
            with patch.object(lane, 'INSTALLED', installed), patch.object(lane, 'ROOT_UID', os.getuid()):
                cand = lane.claimed_identity(installed)
                record = {'schema': 1, 'transaction_id': '7' * 32, 'status': 'FORWARD', 'candidate': cand, 'unit_baseline': None}
                tx_long = SimpleNamespace(id='7' * 32, relay={'state': 'restarted'}, browser=None, browsers={}, phases=[])
                # Long-running unit crashes/restarts during settle delay -> definite fail
                with (patch('om_kit.integrity', return_value=([], False)),
                      patch.object(lane.time, 'sleep') as slp,
                      patch.object(lane, '_kit_backed_units', return_value={om_release.RELAY_UNIT}),
                      patch.object(lane, '_loaded_unit_names', return_value={om_release.RELAY_UNIT}),
                      patch.object(lane, '_unit_state_and_result', side_effect=[
                          ('simple', 'active', 'running', 'success', 0, 100),
                          ('simple', 'active', 'running', 'success', 1, 200),
                      ])):
                    v = lane.verdict(record, tx=tx_long, check_command=lambda: ('pass', 'ok'), check_admission=lambda: ('pass', 'ok'))
                    self.assertEqual(v['outcome'], 'fail')
                    self.assertIn('affected_service_restarted', v['reason'])
                    slp.assert_called_once_with(lane.UNIT_SETTLE_SECONDS)
                # Oneshot unit (real template: om-monitor.service): inactive+success passes; activating/reloading/deactivating at 2nd read -> unknown HOLD; failed -> fail
                tx_one = SimpleNamespace(id='7' * 32, relay=None, browser=None, browsers={},
                                         phases=[{'name': 'reconcile', 'restarted_units': ['om-monitor.service']}])
                for reads, expected_outcome in (
                    ([('oneshot', 'activating', 'start', 'success', 0, 100), ('oneshot', 'inactive', 'dead', 'success', 0, 100)], 'pass'),
                    ([('oneshot', 'activating', 'start', 'success', 0, 100), ('oneshot', 'activating', 'start', 'success', 0, 100)], 'unknown'),
                    ([('oneshot', 'activating', 'start', 'success', 0, 100), ('oneshot', 'reloading', 'reload', 'success', 0, 100)], 'unknown'),
                    ([('oneshot', 'activating', 'start', 'success', 0, 100), ('oneshot', 'deactivating', 'stop', 'success', 0, 100)], 'unknown'),
                    ([('oneshot', 'activating', 'start', 'success', 0, 100), ('oneshot', 'inactive', 'dead', 'exit-code', 0, 100)], 'fail'),
                ):
                    with (self.subTest(expected=expected_outcome),
                          patch('om_kit.integrity', return_value=([], False)),
                          patch.object(lane.time, 'sleep'),
                          patch.object(lane, '_kit_backed_units', return_value={'om-monitor.service'}),
                          patch.object(lane, '_loaded_unit_names', return_value={'om-monitor.service'}),
                          patch.object(lane, '_unit_state_and_result', side_effect=reads)):
                        v = lane.verdict(record, tx=tx_one, check_command=lambda: ('pass', 'ok'), check_admission=lambda: ('pass', 'ok'))
                        self.assertEqual(v['outcome'], expected_outcome)
                        if expected_outcome == 'unknown':
                            self.assertIn('om-monitor.service', v['reason'])

    def test_a1_fixes_real_cli_seat_admission_om_comms_unknown_precedence_and_bool_pending(self):
        # a1.2 (Rule E): real bin/omctl command startup check passes unpatched
        with patch.object(lane, 'INSTALLED', support.ROOT / 'kit'):
            self.assertEqual(lane._default_command_check(), ('pass', 'command_ok'))
        # a1.3 (Rule D): manual apply seat_admission_check distinguishes pass / fail / unknown
        self.assertEqual(lane.seat_admission_check(SimpleNamespace(seat_admission={'inventory_complete': True, 'seats': [{'seat': 'os-lead', 'passed': True}]})), ('pass', 'seat_admission_ok'))
        self.assertEqual(lane.seat_admission_check(SimpleNamespace(seat_admission={'inventory_complete': True, 'seats': [{'seat': 'os-lead', 'passed': False, 'reason': 'expired'}]})), ('fail', 'seat_admission_failed:os-lead'))
        self.assertEqual(lane.seat_admission_check(SimpleNamespace(seat_admission={'inventory_complete': False, 'seats': []})), ('unknown', 'seat_admission_unavailable'))
        # a1.18: malformed socket reply (ValueError) is unknown, not definite fail
        with patch('om_telegram_relay.exchange', side_effect=ValueError('bad json')):
            self.assertEqual(lane._default_admission_check(), ('unknown', 'capabilities_admission_unreadable'))
        # a1.8 (Rule G): tx.om_comms restarted/failed is included in touched services and crashed om-comms fails verdict
        tx_comms = SimpleNamespace(id='7' * 32, relay=None, om_comms={'state': 'restarted'}, browser=None, browsers={}, phases=[])
        self.assertIn(om_release.OM_COMMS_UNIT, lane._restarted_kit_units(tx_comms, {om_release.OM_COMMS_UNIT}))
        # a1.17: collect all second reads so a later unknown overrides an earlier definite fail
        tx_two = SimpleNamespace(id='7' * 32, relay={'state': 'restarted'}, om_comms={'state': 'restarted'}, browser=None, browsers={}, phases=[])
        rec_two = {'schema': 1, 'transaction_id': '7' * 32, 'status': 'FORWARD', 'candidate': None, 'unit_baseline': None}
        with (patch.object(lane.time, 'sleep'),
              patch.object(lane, '_kit_backed_units', return_value={om_release.RELAY_UNIT, om_release.OM_COMMS_UNIT}),
              patch.object(lane, '_loaded_unit_names', return_value={om_release.RELAY_UNIT, om_release.OM_COMMS_UNIT}),
              patch.object(lane, '_unit_state_and_result', side_effect=[
                  ('simple', 'active', 'running', 'success', 0, 10),
                  ('simple', 'active', 'running', 'success', 0, 10),
                  ('simple', 'failed', 'failed', 'exit-code', 1, 10),
                  ('simple', 'activating', 'start', 'success', 0, 10),
              ])):
            chk, _ = lane._check_services(rec_two, tx_two)
            self.assertEqual(chk['status'], 'unknown')
        # a1.13: pending_activation as bool True triggers orca_restart_required without TypeError,
        # and evaluate_and_settle refuses RESTORE before overwriting status with ACCEPT
        self.assertTrue(lane._touches_orca(SimpleNamespace(pending_activation=True)))
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = pathlib.Path(tmp) / 'release-lane.json'
            restore_rec = {'schema': 1, 'transaction_id': '7' * 32, 'status': 'RESTORE', 'phase': 'RESTORE',
                           'restore': {'recovery_command': 'cmd'}}
            with patch.object(lane, 'RECORD', rec_path), patch.object(lane, 'ROOT_UID', os.getuid()):
                lane.save(restore_rec)
                res = lane.evaluate_and_settle(restore_rec)
                self.assertEqual((res['status'], res['code']), ('RESTORE', 'active_restore'))
                self.assertEqual(lane.load()['status'], 'RESTORE')

    def test_a3_rule1_check_previous_settles_nonrunning_forward_and_refuses_active_job(self):
        import subprocess as sp
        import om_release_jobs as jobs

        own_id = 'b' * 40 + '-' + '1' * 32
        other_id = 'b' * 40 + '-' + '2' * 32
        cases = (
            ('own_job_id', {'OM_RELEASE_JOB_ID': own_id},
             sp.CompletedProcess([], 0, f'LoadState=loaded\nActiveState=active\nJob=\nDescription=OS release job {own_id}\n', ''),
             True),
            ('other_job_id', {'OM_RELEASE_JOB_ID': own_id},
             sp.CompletedProcess([], 0, f'LoadState=loaded\nActiveState=active\nJob=\nDescription=OS release job {other_id}\n', ''),
             False),
            ('unit_not_found', {},
             sp.CompletedProcess([], 0, 'LoadState=not-found\nActiveState=inactive\nJob=\nDescription=\n', ''),
             True),
            ('unreadable_systemctl', {},
             sp.CompletedProcess([], 1, '', 'Failed to connect to bus'),
             False),
        )
        for name, env_patch, ctl_reply, should_clear in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                base = pathlib.Path(tmp)
                rec_path = base / 'release-lane.json'
                rollback = base / 'rollback'
                rollback.mkdir()
                tx_path = base / 'tx.json'
                tx_id = '8' * 32
                tx = om_release.Transaction(tx_id, 'dev', '2026-12-28T10:00:00+00:00',
                                            to_version='5.0.2', source_commit='b' * 40,
                                            status='complete', completed_at='2026-12-28T10:00:01+00:00')
                forward_rec = {
                    'schema': 1, 'transaction_id': tx_id, 'status': 'FORWARD', 'phase': 'FORWARD',
                    'highest_attempted_version': '5.0.2', 'interrupted': False, 'reason': '',
                }
                with (patch.object(lane, 'RECORD', rec_path), patch.object(lane, 'ROLLBACK', rollback),
                      patch.object(lane, 'ROOT_UID', os.getuid()), patch.object(lane, 'INSTALL_LANE_ENABLED', True),
                      patch.object(om_release, 'RECORD', tx_path),
                      patch.object(jobs.subprocess, 'run', return_value=ctl_reply),
                      patch.dict(os.environ, env_patch, clear=False)):
                    if 'OM_RELEASE_JOB_ID' not in env_patch:
                        os.environ.pop('OM_RELEASE_JOB_ID', None)
                    tx.save()
                    lane.save(dict(forward_rec))
                    if should_clear:
                        lane.check_previous()
                        loaded = lane.load()
                        self.assertEqual((loaded['status'], loaded['reason'], loaded['interrupted']),
                                         ('HOLD', 'interrupted_forward', True))
                        self.assertTrue((rollback / f'release-lane-{tx_id}.json').is_file())
                    else:
                        with self.assertRaisesRegex(lane.LaneHold, 'previous_lane_unsettled'):
                            lane.check_previous()
                        self.assertEqual(lane.load()['status'], 'FORWARD')

    def test_recover_subprocess_broken_candidate_never_imported_after_exchange(self):
        """Review a1.1 (1): post-exchange recover() never imports om_kit/omctl from swapped-out candidate."""
        import hashlib
        import shutil
        import subprocess as sp

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            installed = base / 'installed'
            rollback = base / 'rollback'
            snapshot = rollback / 'kit-1'
            bindir = base / 'bin'
            var = base / 'var'
            for d in (installed / 'lib/omctl', installed / 'bin', snapshot / 'lib/omctl', snapshot / 'bin', bindir, var):
                d.mkdir(parents=True, exist_ok=True)

            # Kept prior copy at snapshot: real om_release_lane.py + minimal prior kit modules
            shutil.copyfile(pathlib.Path(lane.__file__), snapshot / 'lib/om_release_lane.py')
            (snapshot / 'VERSION').write_text('5.0.1\n')
            (snapshot / 'bin/omctl').write_text('#!/bin/sh\necho prior\n')
            (snapshot / 'bin/omctl').chmod(0o755)
            (snapshot / 'release.json').write_text(json.dumps({
                'schema_version': 1, 'version': '5.0.1', 'source_commit': 'a' * 40,
            }))
            (snapshot / 'lib/om_core.py').write_text(
                'import contextlib, datetime, os, pathlib\n'
                f'BINDIR = pathlib.Path({str(bindir)!r})\n'
                f'INSTALLED = pathlib.Path({str(installed)!r})\n'
                f'MANIFEST_FILE = {lane.MANIFEST_FILE!r}\n'
                'RELEASE_FILE = "release.json"\n'
                f'ROLLBACK = pathlib.Path({str(rollback)!r})\n'
                f'VAR = pathlib.Path({str(var)!r})\n'
                'HOSTS = {"dev": "dev"}\n'
                'def require_host(*a, **k): return None\n'
                'def fsync_directory(p): return None\n'
                'def iso_now(): return datetime.datetime(2027, 1, 2, tzinfo=datetime.timezone.utc)\n'
                'def os_version_key(v): return tuple(int(x) for x in str(v).split("."))\n'
                'def atomic(path, data, mode=0o600):\n'
                '    p = pathlib.Path(path)\n'
                '    p.parent.mkdir(parents=True, exist_ok=True)\n'
                '    t = p.with_name(p.name + ".tmp")\n'
                '    t.write_bytes(data if isinstance(data, bytes) else data.encode())\n'
                '    os.chmod(t, mode)\n'
                '    os.replace(t, p)\n'
            )
            (snapshot / 'lib/om_install.py').write_text(
                'import json, os, pathlib\n'
                'ALIASES = ("omctl",)\n'
                'def require_docker_free_kit(*a, **k): return None\n'
                'def _raise_walk_error(error): raise error\n'
                'def verify_kit_manifest(root):\n'
                '    return json.loads((pathlib.Path(root) / "source-manifest.json").read_text())\n'
                'def exchange_dirs(a, b):\n'
                '    a, b = pathlib.Path(a), pathlib.Path(b)\n'
                '    tmp = a.parent / (a.name + ".swap-tmp")\n'
                '    os.rename(a, tmp)\n'
                '    os.rename(b, a)\n'
                '    os.rename(tmp, b)\n'
            )
            (snapshot / 'lib/om_release.py').write_text(
                'import contextlib\n'
                'RELAY_RESTART_TIMEOUT = 10\n'
                '@contextlib.contextmanager\n'
                'def transaction_lock(*a, **k): yield\n'
            )
            (snapshot / 'lib/omctl/__init__.py').write_text('')
            (snapshot / 'lib/omctl/cli.py').write_text('def detect_role():\n    return "dev"\n')
            (snapshot / 'lib/om_kit.py').write_text(
                'def integrity(root):\n'
                '    from omctl.cli import detect_role\n'
                '    assert detect_role() == "dev"\n'
                '    return [], False\n'
            )
            snap_manifest = {
                str(p.relative_to(snapshot)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(snapshot.rglob('*')) if p.is_file()
            }
            (snapshot / lane.MANIFEST_FILE).write_text(json.dumps(snap_manifest, sort_keys=True))

            # Failed candidate at installed: broken om_kit.py and omctl/cli.py that blow up if imported
            (installed / 'VERSION').write_text('5.0.2\n')
            (installed / 'bin/omctl').write_text('#!/bin/sh\necho broken\n')
            (installed / 'bin/omctl').chmod(0o755)
            (installed / 'release.json').write_text(json.dumps({
                'schema_version': 1, 'version': '5.0.2', 'source_commit': 'b' * 40,
            }))
            (installed / 'lib/om_release_lane.py').write_text('# broken candidate lane\n')
            (installed / 'lib/om_kit.py').write_text('raise RuntimeError("broken candidate om_kit imported")\n')
            (installed / 'lib/omctl/__init__.py').write_text('raise RuntimeError("broken candidate omctl imported")\n')
            (installed / 'lib/omctl/cli.py').write_text('raise RuntimeError("broken candidate omctl.cli imported")\n')
            cand_manifest = {
                str(p.relative_to(installed)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(installed.rglob('*')) if p.is_file()
            }
            (installed / lane.MANIFEST_FILE).write_text(json.dumps(cand_manifest, sort_keys=True))
            for tree in (snapshot, installed):
                tree.chmod(0o755)
                for p in tree.rglob('*'):
                    if p.is_dir():
                        p.chmod(0o755)
                    elif p.name != 'omctl':
                        p.chmod(0o644)

            tx_id = 'd' * 32
            with patch.object(lane, 'ROOT_UID', os.getuid()):
                prior_id = lane.claimed_identity(snapshot)
                cand_id = lane.claimed_identity(installed)
            runner_sha = lane.digest((snapshot / 'lib/om_release_lane.py').read_bytes())
            rec_path = var / 'release-lane.json'
            record = {
                'schema': 1, 'transaction_id': tx_id, 'status': 'RESTORE', 'phase': 'RESTORE',
                'prior': prior_id, 'candidate': cand_id,
                'highest_attempted_version': '5.0.2', 'interrupted': False,
                'snapshot': str(snapshot), 'restorable': True,
                'snapshot_manifest_sha256': prior_id['manifest_sha256'],
                'prior_runner_sha256': runner_sha, 'prior_recover_capable': True,
                'reason': '',
                'restore': {
                    'state': 'restore_intent_recorded', 'step': 'exchange',
                    'installed_path': str(installed), 'snapshot_path': str(snapshot),
                    'failed_path': str(snapshot), 'runner_path': str(snapshot),
                    'runner_sha256': runner_sha,
                    'runner_manifest_sha256': prior_id['manifest_sha256'],
                    'recovery_command': f'sudo python3 -I {snapshot}/lib/om_release_lane.py recover --transaction {tx_id}',
                    'prior_inode': lane._inode(snapshot), 'candidate_inode': lane._inode(installed),
                    'prior_manifest_sha256': prior_id['manifest_sha256'],
                    'failed_manifest_sha256': cand_id['manifest_sha256'],
                    'checks': {}, 'units': [], 'left_as_before': [], 'unit_progress': {},
                },
            }
            rec_path.write_text(json.dumps(record, sort_keys=True))
            rec_path.chmod(0o600)
            rollback.chmod(0o755)
            bindir.chmod(0o755)

            # Run in an isolated python3 -I subprocess with snapshot/lib at sys.path[0]
            script = (
                'import json, os, pathlib, sys\n'
                f'sys.path.insert(0, {str(snapshot / "lib")!r})\n'
                'import om_release_lane as lane\n'
                'lane.ROOT_UID = os.getuid()\n'
                'lane._require_live_settings = lambda: True\n'
                'os.geteuid = lambda: 0\n'
                f'res = lane.recover({tx_id!r}, kit=pathlib.Path({str(snapshot)!r}))\n'
                'print(json.dumps({"status": res["status"], "code": res["code"], '
                '"runner_path": (res["record"] or {}).get("restore", {}).get("runner_path"), '
                '"recovery_command": res.get("recovery_command"), "sys_path0": sys.path[0]}))\n'
            )
            proc = sp.run([sys.executable, '-I', '-c', script], capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
            out = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertEqual((out['status'], out['code']), ('FAILED_RESTORED', ''))
            self.assertEqual(out['runner_path'], str(installed))
            self.assertEqual(out['sys_path0'], str(installed / 'lib'))
            self.assertIn(str(installed / 'lib/om_release_lane.py'), out['recovery_command'] or '')
            self.assertEqual((installed / 'VERSION').read_text().strip(), '5.0.1')
            self.assertEqual((snapshot / 'VERSION').read_text().strip(), '5.0.2')

    def test_recover_post_exchange_resume_uses_installed_and_rejects_snapshot(self):
        """Review a1.1 (2): after exchange (restored_unaccepted), snapshot is rejected and INSTALLED resumes cleanly."""
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            # Simulate post-exchange on-disk state: prior is now at installed, failed candidate is at snapshot
            installed = self._make_kit(base / 'installed', '5.0.1', 'a' * 40, prior_protocol=True)
            snapshot = self._make_kit(base / 'rollback/kit-1', '5.0.2', 'b' * 40, prior_protocol=False)
            bindir = base / 'bin'
            bindir.mkdir()
            rec_path = base / 'release-lane.json'
            tx_id = 'e' * 32
            with patch.object(lane, 'ROOT_UID', os.getuid()):
                prior_id = lane.claimed_identity(installed)
                cand_id = lane.claimed_identity(snapshot)
            prior_sha = lane.digest((installed / 'lib/om_release_lane.py').read_bytes())
            # Journal still has pre-handoff state/runner_path=snapshot (crash right after _exchange)
            record = {
                'schema': 1, 'transaction_id': tx_id, 'status': 'RESTORE', 'phase': 'RESTORE',
                'prior': prior_id, 'candidate': cand_id,
                'highest_attempted_version': '5.0.2', 'interrupted': False,
                'snapshot': str(snapshot), 'restorable': True,
                'snapshot_manifest_sha256': prior_id['manifest_sha256'],
                'prior_runner_sha256': prior_sha, 'prior_recover_capable': True,
                'reason': '',
                'restore': {
                    'state': 'restore_intent_recorded', 'step': 'exchange',
                    'installed_path': str(installed), 'snapshot_path': str(snapshot),
                    'failed_path': str(snapshot), 'runner_path': str(snapshot),
                    'runner_sha256': prior_sha,
                    'runner_manifest_sha256': prior_id['manifest_sha256'],
                    'recovery_command': f'sudo python3 -I {snapshot}/lib/om_release_lane.py recover --transaction {tx_id}',
                    'prior_inode': lane._inode(installed), 'candidate_inode': lane._inode(snapshot),
                    'prior_manifest_sha256': prior_id['manifest_sha256'],
                    'failed_manifest_sha256': cand_id['manifest_sha256'],
                    'checks': {}, 'units': [], 'left_as_before': [], 'unit_progress': {},
                },
            }
            with (patch.object(lane, 'INSTALLED', installed), patch.object(lane, 'ROLLBACK', base / 'rollback'),
                  patch.object(lane, 'RECORD', rec_path), patch.object(lane, 'BINDIR', bindir),
                  patch.object(lane, 'ROOT_UID', os.getuid()), patch('os.geteuid', return_value=0),
                  patch('om_core.require_host'), patch('om_release.transaction_lock'),
                  patch.object(lane, '_require_live_settings', return_value=True),
                  patch('om_kit.integrity', return_value=([], False))):
                lane.save(record)
                # 1. Re-running from snapshot (now the failed candidate) is refused without settling FAILED
                bad = lane.recover(tx_id, kit=snapshot)
                self.assertEqual((bad['status'], bad['code']), ('RESTORE', 'recovery_runner_path_mismatch'))
                self.assertIn(str(installed / 'lib/om_release_lane.py'), bad['recovery_command'] or '')
                self.assertEqual(lane.load()['status'], 'RESTORE')
                # Review a4.1/a2.2: _result() falls back to _effective_recovery_command() on recover() errors
                # such as recovery_transaction_mismatch in the pre-handoff crash window
                mismatch = lane.recover('f' * 32, kit=snapshot)
                self.assertEqual((mismatch['status'], mismatch['code']), ('RESTORE', 'recovery_transaction_mismatch'))
                self.assertIn(str(installed / 'lib/om_release_lane.py'), mismatch['recovery_command'] or '')
                self.assertNotIn(str(snapshot / 'lib/om_release_lane.py'), mismatch['recovery_command'] or '')

                # 1a. Review a2.2: pre-handoff crash window still emits INSTALLED recovery_command
                # from reconcile_interrupted() and run_pending_recover() on lock_busy/recovery_incomplete
                interrupted = lane.reconcile_interrupted()
                self.assertIn(str(installed / 'lib/om_release_lane.py'), interrupted['recovery_command'] or '')
                with patch.object(lane, '_invoke_prior_recover',
                                  return_value=SimpleNamespace(returncode=1, stdout='lock_busy', stderr='')):
                    busy = lane.run_pending_recover({'recovery': 'restore_intent_recorded', 'record': lane.load()})
                self.assertEqual((busy['status'], busy['code']), ('RESTORE', 'lock_busy'))
                self.assertIn(str(installed / 'lib/om_release_lane.py'), busy['recovery_command'] or '')

                # 1b. Review a2.2: direct resume via _finish_restored() updates runner_path & recovery_command
                # even when journal still had pre-handoff snapshot runner_path
                called_with = []
                def _capture_invoke(runner_kit, tid):
                    called_with.append((runner_kit, tid))
                    lane.recover(tid, kit=runner_kit)
                    return SimpleNamespace(returncode=0, stdout='', stderr='')
                with patch.object(lane, '_invoke_prior_recover', side_effect=_capture_invoke):
                    done = lane.run_pending_recover({'recovery': 'restore_intent_recorded', 'record': lane.load()})
                self.assertEqual(called_with, [(installed, tx_id)])
                self.assertEqual(done['status'], 'FAILED_RESTORED')
                settled = lane.load()
                self.assertEqual(settled['status'], 'FAILED_RESTORED')
                self.assertEqual(settled['restore']['runner_path'], str(installed))
                self.assertIn(str(installed / 'lib/om_release_lane.py'), settled['restore']['recovery_command'])

                # 2. Review a2.1/a3.2: rollback_dependencies() accepts runner_path == INSTALLED on both live
                # settled record and archived release-lane-<tx_id>.json, while rejecting foreign runner_path
                self.assertEqual(lane.rollback_dependencies(base=base / 'rollback'), {str(snapshot)})
                # Archive-only (live RECORD absent) also passes with runner_path == INSTALLED
                archive_path = base / 'rollback' / f'release-lane-{tx_id}.json'
                archive_path.write_text(json.dumps(settled, sort_keys=True))
                archive_path.chmod(0o600)
                rec_path.unlink()
                self.assertEqual(lane.rollback_dependencies(base=base / 'rollback'), {str(snapshot)})
                # Also verify recovery_step accepts runner_path == INSTALLED on post-handoff RESTORE
                post_handoff = dict(settled, status='RESTORE', phase='RESTORE')
                lane.save(post_handoff)
                self.assertEqual(lane.recovery_step(lane.load()), 'restored_unaccepted')
                self.assertEqual(lane.rollback_dependencies(base=base / 'rollback'), {str(snapshot)})
                foreign = dict(post_handoff, restore={**post_handoff['restore'], 'runner_path': str(base / 'foreign')})
                lane.save(foreign)
                with self.assertRaisesRegex(lane.Unreadable, 'unresolved_lane_restore'):
                    lane.rollback_dependencies(base=base / 'rollback')

    def test_a1_3_integrity_runs_without_omctl_or_om_install_and_a1_4_unrestorable_hold_skipped(self):
        import hashlib
        import om_kit

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            installed = self._make_kit(base / 'installed', '5.0.2', 'b' * 40)
            managed = base / 'managed.conf'
            managed.write_text('ok=1\n')
            install_files = base / 'install-files.json'
            install_files.write_text(json.dumps({str(managed): hashlib.sha256(managed.read_bytes()).hexdigest()}))
            # a1.3: om_kit.integrity() succeeds even if omctl.cli and om_install are unusable
            with (patch.object(om_kit, 'INSTALLED_OWNER', os.getuid()),
                  patch.object(om_kit, 'INSTALL_FILES', install_files),
                  patch.dict(sys.modules, {'omctl.cli': None, 'om_install': None})):
                failures, partial = om_kit.integrity(installed)
            self.assertEqual((failures, partial), ([], False))

            # a1.4: rollback_dependencies() skips HOLD records with snapshot=None and restorable=False
            rollback = base / 'rollback'
            rollback.mkdir()
            rec_path = base / 'release-lane.json'
            tx_id = 'f' * 32
            hold_rec = {
                'schema': 1, 'transaction_id': tx_id, 'status': 'HOLD', 'phase': 'PREPARE',
                'highest_attempted_version': '5.0.2', 'interrupted': False, 'reason': 'same_version_retry',
                'snapshot': None, 'restorable': False, 'restore': None,
            }
            with patch.object(lane, 'RECORD', rec_path), patch.object(lane, 'ROOT_UID', os.getuid()):
                lane.save(hold_rec)
                self.assertEqual(lane.rollback_dependencies(base=rollback), set())
                archive = rollback / f'release-lane-{tx_id}.json'
                archive.write_text(json.dumps(hold_rec))
                archive.chmod(0o600)
                rec_path.unlink()
                self.assertEqual(lane.rollback_dependencies(base=rollback), set())

    def test_boot_resume_defaults_off_is_noop_and_bounded_one_try_when_enabled(self):
        import contextlib
        import io
        # 1. BOOT_RESUME_ENABLED must default False on disk.
        self.assertFalse(lane.BOOT_RESUME_ENABLED)
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            rec_path = base / 'release-lane.json'
            tx_id = 'd' * 32
            snap_path = base / 'rollback/kit-1'
            restore_rec = {
                'schema': 1, 'transaction_id': tx_id, 'status': 'RESTORE', 'phase': 'RESTORE',
                'highest_attempted_version': '5.0.2', 'interrupted': False, 'reason': '',
                'snapshot': str(snap_path), 'restorable': True,
                'restore': {
                    'state': 'restore_intent_recorded', 'step': 'exchange',
                    'runner_path': str(snap_path),
                    'recovery_command': f'sudo python3 -I {snap_path}/lib/om_release_lane.py recover --transaction {tx_id}',
                },
            }
            with (patch.object(lane, 'RECORD', rec_path),
                  patch.object(lane, 'ROOT_UID', os.getuid()),
                  patch('os.geteuid', return_value=0)):
                lane.save(dict(restore_rec))
                before_text = rec_path.read_text()
                # 2. Switch OFF -> manual boot-resume is a clean no-op (exit 0, zero disk mutation).
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = lane.main(['boot-resume', '--json'])
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(buf.getvalue())['code'], 'boot_resume_disabled')
                self.assertEqual(rec_path.read_text(), before_text)

                # 3. Switch ON: non-RESTORE records (missing, FORWARD, HOLD, COMPLETE) are clean no-ops
                # even when settings are unreadable (a1.3 precedence: journal check precedes live settings check).
                with (patch.object(lane, 'BOOT_RESUME_ENABLED', True),
                      patch.object(lane, '_SETTINGS_ERROR', 'Missing /etc/om/settings.toml')):
                    rec_path.unlink()
                    self.assertEqual(lane.boot_resume()['code'], 'no_active_restore')
                    for st in ('FORWARD', 'HOLD', 'COMPLETE'):
                        lane.save({**restore_rec, 'status': st, 'phase': st})
                        self.assertEqual(lane.boot_resume()['code'], 'no_active_restore')

                with (patch.object(lane, 'BOOT_RESUME_ENABLED', True),
                      patch.object(lane, '_require_live_settings', return_value=True)):
                    # 4. Switch ON + RESTORE: persists boot_resume_attempts=1 BEFORE invoking run_pending_recover.
                    lane.save(dict(restore_rec))
                    seen_attempts = []

                    def fake_pending(res):
                        seen_attempts.append(lane.load().get('boot_resume_attempts'))
                        return {'status': 'RESTORE', 'code': 'recovery_incomplete', 'recovery': 'restore_intent_recorded'}

                    with (patch('om_core.require_host'),
                          patch('om_release.transaction_lock', return_value=contextlib.nullcontext()),
                          patch.object(lane, 'run_pending_recover', side_effect=fake_pending) as run_mock):
                        first = lane.boot_resume()
                        self.assertEqual(seen_attempts, [1])
                        self.assertEqual(run_mock.call_count, 1)
                        self.assertEqual(first['status'], 'RESTORE')
                        # 5. Second boot after incomplete resume -> strict one-try bound settles HOLD without retrying
                        # and omits any actionable recovery_command (a2.1 / a3.1 / a3.2).
                        second = lane.boot_resume()
                        self.assertEqual(run_mock.call_count, 1)
                        self.assertEqual((second['status'], second['reason']), ('HOLD', 'boot_resume_exhausted'))
                        self.assertIsNone(second['recovery_command'])
                        self.assertEqual(lane.load()['status'], 'HOLD')
                        # Retrying recover from INSTALLED against that exhausted HOLD returns already_settled
                        # and never prints the stale snapshot recovery command.
                        retry_hold = lane.recover(tx_id, kit=base / 'installed')
                        self.assertEqual((retry_hold['status'], retry_hold['code']), ('HOLD', 'already_settled'))
                        self.assertIsNone(retry_hold['recovery_command'])

                # 6. Missing/broken live settings (a1.1 / a2.1 / a2.2): both boot-resume and retained recover
                # refuse cleanly with settings_unreadable, omit any stale recovery_command even after an
                # interrupted exchange, and exit nonzero even if a COMPLETE journal exists.
                import om_settings
                stale_restore = {
                    **restore_rec,
                    'restore': {
                        'state': 'restore_intent_recorded', 'step': 'exchange',
                        'recovery_command': f'sudo python3 -I {base}/rollback/kit-1/lib/om_release_lane.py recover --transaction {tx_id}',
                    },
                }
                lane.save(stale_restore)
                before_err = rec_path.read_text()
                missing_settings = base / 'no-settings.toml'
                with (patch.object(om_settings, 'SETTINGS_PATH', missing_settings),
                      patch.object(lane, 'BOOT_RESUME_ENABLED', True)):
                    buf2 = io.StringIO()
                    with contextlib.redirect_stdout(buf2):
                        rc_err = lane.main(['boot-resume', '--json'])
                    self.assertEqual(rc_err, 1)
                    out2 = json.loads(buf2.getvalue())
                    self.assertEqual((out2['status'], out2['code']), ('RESTORE', 'settings_unreadable'))
                    self.assertIsNone(out2['recovery_command'])
                    self.assertEqual(rec_path.read_text(), before_err)
                # Also exercise recover() directly with missing live SETTINGS_PATH (non-installed runner path).
                snap = base / 'rollback/kit-1'
                snap.mkdir(parents=True)
                with (patch.object(om_settings, 'SETTINGS_PATH', missing_settings),
                      patch.object(lane, '_runner_record', return_value=(lane.load(), '', None))):
                    rec_res = lane.recover(tx_id, kit=snap)
                self.assertEqual((rec_res['status'], rec_res['code']), ('RESTORE', 'settings_unreadable'))
                self.assertIsNone(rec_res['recovery_command'])
                self.assertEqual(rec_path.read_text(), before_err)
                # a2.2: main(['recover', ...]) with _SETTINGS_ERROR exits 1 even when journal is COMPLETE.
                lane.save({**stale_restore, 'status': 'COMPLETE', 'phase': 'COMPLETE'})
                with patch.object(lane, '_SETTINGS_ERROR', 'Broken /etc/om/settings.toml'):
                    buf3 = io.StringIO()
                    with contextlib.redirect_stdout(buf3):
                        rc_comp = lane.main(['recover', '--transaction', tx_id, '--json'])
                    self.assertEqual(rc_comp, 1)
                    out3 = json.loads(buf3.getvalue())
                    self.assertEqual(out3['code'], 'settings_unreadable')
                    self.assertIsNone(out3['recovery_command'])


class ReleaseLanePodReturnA2Tests(unittest.TestCase):
    """#494 PR A2: release lane Pod transaction, busy deferral, 300 s escalation, late retries, and unfinished recovery."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.installed = self.root / 'installed'
        self.rollback = self.root / 'rollback'
        self.bindir = self.root / 'bin'
        self.home = self.root / 'home'
        self.rollback.mkdir()
        self.bindir.mkdir()
        self.home.mkdir()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        p = self.stack.enter_context
        for name, value in (('INSTALLED', self.installed), ('ROLLBACK', self.rollback),
                            ('BINDIR', self.bindir), ('RECORD', self.root / 'release-lane.json'),
                            ('ROOT_UID', os.getuid())):
            p(patch.object(lane, name, value))
        p(patch.object(om_release, 'transaction_lock', return_value=contextlib.nullcontext()))

    def _base_record(self, tx_id: str, *, status: str = 'ACCEPT') -> dict:
        return {
            'schema': 1, 'transaction_id': tx_id, 'status': status, 'phase': status,
            'prior': None, 'candidate': None, 'highest_attempted_version': '0.6.901',
            'interrupted': False, 'snapshot': None, 'restorable': False,
            'prior_runner_sha256': None, 'prior_recover_capable': False,
            'checks': {}, 'reason': '', 'restore': None,
        }

    def test_defaults_168_constants_context_refusal_and_rollback_protection(self):
        import importlib.util
        from test_pod_install import _place_standalone_v1, _scrubbed_env
        self.assertTrue(lane.POD_PLACE_ENABLED)
        self.assertEqual(lane.POD_WAIT_REPORT_SECONDS, 300)
        # #168 carry-over fallback constants must match source-manifest.json and release.json.
        src = (support.ROOT / 'kit/lib/om_release_lane.py').read_text(encoding='utf-8')
        self.assertNotIn("'MANIFEST.json'", src)
        self.assertNotIn("'RELEASE.json'", src)
        self.assertIn("MANIFEST_FILE = 'source-manifest.json'", src)
        self.assertIn("RELEASE_FILE = 'release.json'", src)

        tx_id = 'a' * 32
        rec = self._base_record(tx_id, status='COMPLETE')
        lane.save(rec)
        # Dormant when POD_PLACE_ENABLED is False.
        with patch.object(lane, 'POD_PLACE_ENABLED', False):
            with self.assertRaisesRegex(lane.LaneHold, 'pod_place_disabled'):
                lane.snapshot_pod_prior(rec, home=self.home, current_release_root=self.installed, env={})
            self.assertEqual(lane.resume_pod()['code'], 'pod_place_disabled')

        # Explicit home, current_release_root, and env are required (refuse when any is missing or relative).
        with patch.object(lane, 'POD_PLACE_ENABLED', True):
            for bad in (
                {'home': None, 'current_release_root': self.installed, 'env': {}},
                {'home': self.home, 'current_release_root': None, 'env': {}},
                {'home': self.home, 'current_release_root': self.installed, 'env': None},
                {'home': pathlib.Path('rel/home'), 'current_release_root': self.installed, 'env': {}},
            ):
                with self.assertRaisesRegex(lane.LaneHold, 'pod_context_missing'):
                    lane.snapshot_pod_prior(rec, **bad)
            _place_standalone_v1(self.home, version='0.23.115')
            env = _scrubbed_env(self.home, {'SECRET_TOKEN': 'never-store-me'})
            snap = lane.snapshot_pod_prior(rec, home=self.home, current_release_root=self.installed, env=env)
            self.assertNotIn('SECRET_TOKEN', lane.load()['pod']['env'])
            self.assertIn(snap['snapshot_path'], lane.rollback_dependencies(self.rollback))

            # Tampered pod snapshot_path outside ROLLBACK/pod-<tx> is refused by rollback_dependencies.
            bad_rec = lane.load()
            bad_rec['pod']['snapshot_path'] = str(self.rollback / 'pod-wrong')
            lane.save(bad_rec)
            with self.assertRaisesRegex(lane.Unreadable, 'unresolved_lane_pod_snapshot'):
                lane.rollback_dependencies(self.rollback)

        # try-release-return.py watches om_pod_install.py and exposes pod-return case.
        spec = importlib.util.spec_from_file_location('try_release_return_a2', support.ROOT / 'tools/try-release-return.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertTrue(mod.needed(['kit/lib/om_pod_install.py']))
        self.assertIn('pod-return', mod.CASES)

    def test_old_new_old_same_new_late_retry_twice_and_busy_boot_resume_no_burn(self):
        from datetime import datetime, timedelta
        import shutil
        import subprocess
        import om_pod_install
        from test_pod_install import _build_verified_installed_release, _place_standalone_v1, _scrubbed_env, _snapshot_tree

        old = _place_standalone_v1(self.home, version='0.23.115')
        env = _scrubbed_env(self.home)
        cfg = self.home / '.config/pod/config.yaml'
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text('schema: pod/v2\n', encoding='utf-8')
        rel_old = _build_verified_installed_release(
            self.root / 'rel-old', version='0.6.900', commit='a' * 40, tree='1' * 40, manifest_digest='2' * 64,
            pod_edits={'VERSION': b'0.6.900\n'},
        )
        rel_new = _build_verified_installed_release(
            self.root / 'rel-new', version='0.6.901', commit='b' * 40, tree='3' * 40, manifest_digest='4' * 64,
            pod_edits={'VERSION': b'0.6.901\n'},
        )
        shutil.copytree(rel_new, self.installed)
        tx1 = 'b' * 32
        rec1 = self._base_record(tx1, status='ACCEPT')
        lane.save(rec1)

        with patch.object(lane, 'POD_PLACE_ENABLED', True):
            lane.snapshot_pod_prior(rec1, home=self.home, current_release_root=self.installed, env=env, machine_lock_version='0.23.115')
            placed = lane.place_pod(rec1, self.installed)
            self.assertEqual((placed['pod']['state'], placed['pod_result']['action']), ('placed', 'upgraded'))
            stale_place_att = {
                'transaction_id': tx1, 'attempt_id': rec1['pod']['attempt_id'], 'phase': 'place',
                'current_release_root': str(self.installed),
                'expected_os_release': om_pod_install._read_installed_os_release(rel_new),
            }
            cfg.write_text('schema: pod/v2\n# edited-on-new\n', encoding='utf-8')

            # OS returns immediately to rel_old while a busy Pod caller holds Pod dir -> Pod waits without killing caller.
            shutil.rmtree(self.installed)
            shutil.copytree(rel_old, self.installed)
            rec1.update(status='RESTORE', phase='RESTORE', restore={'state': 'restored_unaccepted', 'step': 'pod_restore'})
            lane.save(rec1)
            holder = subprocess.Popen(
                [sys.executable, '-IB', '-c', 'import sys; print("LIVE", flush=True); sys.stdin.readline()'],
                cwd=self.home / '.agents/skills/pod', env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(holder.stdout.readline().strip(), 'LIVE')
                wait_res = lane.restore_pod(rec1)
                self.assertEqual((wait_res['pod']['state'], wait_res['pod']['status_text']), ('waiting_restore', 'OS is back, Pod not yet'))
                self.assertEqual(wait_res['pod']['blocker']['pid'], holder.pid)
                self.assertIsNone(holder.poll())
                first_def = wait_res['pod']['first_deferred_at']
                self.assertTrue(first_def)

                # New OS install is blocked while Pod waits; reconcile_interrupted keeps pending Pod instead of HOLD.
                with self.assertRaisesRegex(lane.LaneHold, 'pod_placement_pending'):
                    lane._archive_previous()
                reconciled = lane.reconcile_interrupted()
                self.assertEqual(reconciled['pod_status']['state'], 'waiting_restore')

                # Stored first_deferred_at survives repeated retries and escalates at >= 300 s.
                again = lane.resume_pod()
                self.assertEqual((again['pod']['state'], again['pod']['first_deferred_at']), ('waiting_restore', first_def))
                dt0 = datetime.fromisoformat(first_def)
                self.assertFalse(lane.pod_status(now=dt0 + timedelta(seconds=299))['escalate_to_lead'])
                self.assertTrue(lane.pod_status(now=dt0 + timedelta(seconds=300))['escalate_to_lead'])

                # boot_resume() while Pod is busy MUST NOT burn boot_resume_attempts or settle HOLD.
                with (patch.object(lane, 'BOOT_RESUME_ENABLED', True),
                      patch.object(os, 'geteuid', return_value=0),
                      patch.object(om_core, 'as_owner', side_effect=lambda cmd: cmd),
                      patch.object(lane, '_require_live_settings', return_value=True),
                      patch.object(om_core, 'require_host', return_value=None),
                      patch.object(om_release, 'transaction_lock', return_value=contextlib.nullcontext())):
                    br = lane.boot_resume()
                self.assertEqual(br['status'], 'RESTORE')
                self.assertEqual(lane.load().get('boot_resume_attempts', 0), 0)

                # Late forward retry delivered TWICE after return -> superseded with zero writes both times.
                snap_home = _snapshot_tree(self.home)
                snap_rec = lane.RECORD.read_bytes()
                for _ in range(2):
                    sup = lane.place_pod(lane.load(), rel_new, attempt=stale_place_att)
                    self.assertEqual((sup['pod_result']['action'], sup['pod_result']['written']), ('superseded', False))
                    self.assertEqual(_snapshot_tree(self.home), snap_home)
                    self.assertEqual(lane.RECORD.read_bytes(), snap_rec)
            finally:
                holder.stdin.write('EXIT\n')
                holder.stdin.flush()
                holder.communicate(timeout=10)

            # Once busy caller exits, idempotent resume_pod restores prior Pod and settles FAILED_RESTORED.
            resumed = lane.resume_pod()
            self.assertEqual((resumed['status'], resumed['pod']['state']), ('FAILED_RESTORED', 'restored'))
            self.assertEqual(om_pod_install.read_receipt(old['receipt'])['schema'], 'pod-install/v1')
            self.assertIn('# edited-on-new', cfg.read_text(encoding='utf-8'))

            # Forward again: old -> new -> old -> same new succeeds cleanly in tx2.
            shutil.rmtree(self.installed)
            shutil.copytree(rel_new, self.installed)
            tx2 = 'c' * 32
            lane._archive_previous()
            rec2 = self._base_record(tx2, status='ACCEPT')
            lane.save(rec2)
            lane.snapshot_pod_prior(rec2, home=self.home, current_release_root=self.installed, env=env, machine_lock_version='0.23.115')
            placed2 = lane.place_pod(rec2, self.installed)
            self.assertEqual((placed2['pod']['state'], placed2['pod_result']['version']), ('placed', '0.6.901'))

    def test_helper_timeout_or_kill_after_proceed_marks_unfinished_and_retry_finishes(self):
        import shutil
        import om_pod_install
        from test_pod_install import _build_verified_installed_release, _place_standalone_v1, _scrubbed_env

        _place_standalone_v1(self.home, version='0.23.115')
        env = _scrubbed_env(self.home)
        rel_new = _build_verified_installed_release(
            self.root / 'rel-new', version='0.6.902', commit='d' * 40, tree='5' * 40, manifest_digest='6' * 64,
            pod_edits={'VERSION': b'0.6.902\n'},
        )
        shutil.copytree(rel_new, self.installed)
        rec = self._base_record('d' * 32, status='ACCEPT')
        lane.save(rec)

        with patch.object(lane, 'POD_PLACE_ENABLED', True):
            lane.snapshot_pod_prior(rec, home=self.home, current_release_root=self.installed, env=env)

            def _die_after_proceed(*args, guard_check=None, attempt=None, **kwargs):
                self.assertIsNone(guard_check(attempt))
                raise om_pod_install.PodInstallError('Timed out waiting for owner Pod helper')

            with patch.object(om_pod_install, 'place_as_owner', side_effect=_die_after_proceed):
                res = lane.place_pod(rec, self.installed)
            self.assertEqual((res['code'], res['pod']['state'], res['pod']['status_text']), ('unfinished', 'unfinished', 'unfinished'))
            self.assertNotEqual(res['pod']['state'], 'failed')
            # New install blocked while unfinished; next resume_pod finishes cleanly and settles COMPLETE.
            with self.assertRaisesRegex(lane.LaneHold, 'pod_placement_pending'):
                lane._archive_previous()
            finished = lane.resume_pod()
            self.assertEqual((finished['status'], finished['pod']['state']), ('COMPLETE', 'placed'))
            self.assertEqual(om_pod_install.read_receipt(self.home / '.local/share/pod/install.json')['target']['version'], '0.6.902')

    def test_a1_1_clean_prewrite_refusal_and_superseded_clear_in_flight_and_settle_failed(self):
        import shutil
        import om_pod_install
        from test_pod_install import _build_verified_installed_release, _place_standalone_v1, _scrubbed_env

        _place_standalone_v1(self.home, version='0.23.115')
        env = _scrubbed_env(self.home)
        rel_old = _build_verified_installed_release(self.root / 'rel-old', version='0.6.903', commit='a' * 40, tree='1' * 40, manifest_digest='2' * 64)
        rel_new = _build_verified_installed_release(self.root / 'rel-new', version='0.6.904', commit='b' * 40, tree='3' * 40, manifest_digest='4' * 64)
        shutil.copytree(rel_new, self.installed)
        rec = self._base_record('e' * 32, status='ACCEPT')
        lane.save(rec)
        with patch.object(lane, 'POD_PLACE_ENABLED', True):
            lane.snapshot_pod_prior(rec, home=self.home, current_release_root=self.installed, env=env)
            lane.place_pod(rec, self.installed)

            # 1. Clean pre-write refusal (Later edit in Pod bundle) must classify as failed (not unfinished) and settle FAILED.
            (self.home / '.agents/skills/pod/SKILL.md').write_bytes(b'# manual owner edit\n')
            shutil.rmtree(self.installed)
            shutil.copytree(rel_old, self.installed)
            rec.update(status='RESTORE', phase='RESTORE', restore={'state': 'restored_unaccepted', 'step': 'pod_restore'})
            lane.save(rec)
            res_refused = lane.resume_pod()
            self.assertEqual((res_refused['status'], res_refused['code']), ('FAILED', 'pod_restore_failed'))
            self.assertEqual(res_refused['pod']['state'], 'failed')
            self.assertIsNone(lane.load()['pod']['in_flight_attempt_id'])

            # 2. Child-side superseded after _pod_guard persisted in_flight_attempt_id clears in_flight_attempt_id cleanly.
            prior_pod = dict(lane.load()['pod'])
            rec2 = self._base_record('f' * 32, status='ACCEPT')
            rec2['pod'] = {**prior_pod, 'state': 'snapshot_taken', 'phase': 'snapshot', 'in_flight_attempt_id': None}
            lane.save(rec2)

            def _superseded_after_guard(*args, guard_check=None, attempt=None, **kwargs):
                self.assertIsNone(guard_check(attempt))
                return {'action': 'superseded', 'written': False, 'reason': 'installed OS release changed'}

            with patch.object(om_pod_install, 'place_as_owner', side_effect=_superseded_after_guard):
                sup = lane.place_pod(rec2, self.installed)
            self.assertEqual((sup['code'], sup['pod_result']['action']), ('pod_superseded', 'superseded'))
            self.assertIsNone(lane.load()['pod']['in_flight_attempt_id'])
            self.assertNotEqual(sup['pod']['state'], 'unfinished')

            # 3. Post-swap error (e.g. Refuse redirected owned path after guard) stays unfinished, never failed.
            def _post_swap_refuse(*args, guard_check=None, attempt=None, **kwargs):
                self.assertIsNone(guard_check(attempt))
                raise om_pod_install.PodInstallError('Owner Pod helper failed: Refuse redirected owned path: /x')

            with patch.object(om_pod_install, 'place_as_owner', side_effect=_post_swap_refuse):
                unf = lane.place_pod(rec2, self.installed)
            self.assertEqual((unf['code'], unf['pod']['state']), ('unfinished', 'unfinished'))
            self.assertIsNotNone(lane.load()['pod']['in_flight_attempt_id'])

    def test_a1_2_resume_pod_lock_busy_and_unconditional_staleness_guard_no_keyerror(self):
        import shutil
        import om_pod_install
        from test_pod_install import _build_verified_installed_release, _place_standalone_v1, _scrubbed_env

        _place_standalone_v1(self.home, version='0.23.115')
        env = _scrubbed_env(self.home)
        rel_new = _build_verified_installed_release(self.root / 'rel-new', version='0.6.905', commit='c' * 40, tree='5' * 40, manifest_digest='6' * 64)
        shutil.copytree(rel_new, self.installed)
        rec = self._base_record('1' * 32, status='ACCEPT')
        lane.save(rec)
        with patch.object(lane, 'POD_PLACE_ENABLED', True):
            lane.snapshot_pod_prior(rec, home=self.home, current_release_root=self.installed, env=env)
            # 1. Contended transaction_lock -> resume_pod returns lock_busy without mutating record.
            rec['pod']['state'] = 'waiting_place'
            lane.save(rec)
            before = lane.RECORD.read_bytes()
            with patch.object(om_release, 'transaction_lock', side_effect=BlockingIOError('busy')):
                busy = lane.resume_pod()
            self.assertEqual(busy['code'], 'lock_busy')
            self.assertEqual(lane.RECORD.read_bytes(), before)

            # 2. If live moves to a new tx2 WITHOUT a 'pod' key during place_as_owner (defer/error/success), no KeyError and no overwrite.
            for mode in ('defer', 'error', 'success'):
                rec_m = self._base_record('1' * 32, status='ACCEPT')
                rec_m['pod'] = dict(rec['pod'])
                lane.save(rec_m)
                tx2_rec = self._base_record('2' * 32, status='FORWARD')

                def _swap_to_tx2(*args, _mode=mode, **kwargs):
                    lane.save(tx2_rec)
                    if _mode == 'defer':
                        raise om_pod_install.PodInstallDeferred('Busy')
                    if _mode == 'error':
                        raise om_pod_install.PodInstallError('boom')
                    return {'action': 'upgraded', 'bundle_digest': 'a' * 64, 'launcher_digest': 'b' * 64}

                with patch.object(om_pod_install, 'place_as_owner', side_effect=_swap_to_tx2):
                    out = lane.place_pod(rec_m, self.installed)
                self.assertEqual(out['code'], 'pod_superseded', mode)
                self.assertEqual(lane.load()['transaction_id'], '2' * 32, mode)
                self.assertNotIn('pod', lane.load(), mode)

    def test_a1_3_finish_restored_at_pod_restore_skips_aliases_and_restart_units(self):
        import shutil
        from test_pod_install import _build_verified_installed_release, _place_standalone_v1, _scrubbed_env

        _place_standalone_v1(self.home, version='0.23.115')
        env = _scrubbed_env(self.home)
        rel_old = _build_verified_installed_release(self.root / 'rel-old', version='0.6.906', commit='a' * 40, tree='1' * 40, manifest_digest='2' * 64)
        rel_new = _build_verified_installed_release(self.root / 'rel-new', version='0.6.907', commit='b' * 40, tree='3' * 40, manifest_digest='4' * 64)
        shutil.copytree(rel_new, self.installed)
        rec = self._base_record('3' * 32, status='ACCEPT')
        lane.save(rec)
        with patch.object(lane, 'POD_PLACE_ENABLED', True):
            lane.snapshot_pod_prior(rec, home=self.home, current_release_root=self.installed, env=env)
            lane.place_pod(rec, self.installed)
            shutil.rmtree(self.installed)
            shutil.copytree(rel_old, self.installed)
            prior_id = lane.claimed_identity(self.installed)
            rec.update(
                status='RESTORE', phase='RESTORE', prior=prior_id,
                restore={'state': 'restored_unaccepted', 'step': 'pod_restore', 'installed_path': str(self.installed),
                         'runner_path': str(self.installed), 'units': ['om-monitor.service'],
                         'unit_progress': {'om-monitor.service': 'done'},
                         'unit_observations': {'om-monitor.service': ['active', 'running', 0, 99999]}},
            )
            lane.save(rec)
            with (patch.object(lane, '_aliases', side_effect=AssertionError('must skip _aliases')) as m_alias,
                  patch.object(lane, '_restart_units', side_effect=AssertionError('must skip _restart_units')) as m_units,
                  patch.object(lane, 'identity', return_value=prior_id),
                  patch.object(om_kit, 'integrity', return_value=([], False))):
                done = lane._finish_restored(rec, observed=True)
            self.assertEqual(done['status'], 'FAILED_RESTORED')
            m_alias.assert_not_called()
            m_units.assert_not_called()

    def test_a1_4_to_a1_7_advisories_first_deferred_clear_unfinished_escalation_and_strict_types(self):
        from datetime import datetime, timedelta
        import shutil
        from test_pod_install import _build_verified_installed_release, _place_standalone_v1, _scrubbed_env

        _place_standalone_v1(self.home, version='0.23.115')
        env = _scrubbed_env(self.home)
        rel_new = _build_verified_installed_release(self.root / 'rel-new', version='0.6.908', commit='e' * 40, tree='7' * 40, manifest_digest='8' * 64)
        shutil.copytree(rel_new, self.installed)
        rec = self._base_record('4' * 32, status='ACCEPT')
        lane.save(rec)
        with patch.object(lane, 'POD_PLACE_ENABLED', True):
            lane.snapshot_pod_prior(rec, home=self.home, current_release_root=self.installed, env=env)
            # a1.6: SIGKILL after proceed on first attempt (first_deferred_at=None) escalates at >=300s using updated_at.
            rec['pod']['in_flight_attempt_id'] = 'a' * 32
            rec['pod']['attempt_id'] = 'a' * 32
            rec['pod']['first_deferred_at'] = None
            lane.save(rec)
            t0 = datetime.fromisoformat(lane.load()['updated_at'])
            self.assertTrue(lane.pod_status(now=t0 + timedelta(seconds=301))['escalate_to_lead'])

            # a1.5: Successful place clears first_deferred_at so later restore wait starts fresh.
            rec['pod']['first_deferred_at'] = '2026-01-01T00:00:00+00:00'
            lane.save(rec)
            lane.place_pod(rec, self.installed)
            self.assertIsNone(lane.load()['pod']['first_deferred_at'])

            # a1.7: Non-string attempt_id in record is rejected as unreadable.
            raw = json.loads(lane.RECORD.read_text(encoding='utf-8'))
            raw['pod']['attempt_id'] = 123456
            lane.RECORD.write_text(json.dumps(raw), encoding='utf-8')
            self.assertEqual(lane.read_record()[0], 'unreadable')

    def test_519_switches_all_off_and_resume_pod_cheap_prelock_read(self):
        # Install lane and Pod placement are active; automatic return and boot resume stay False.
        self.assertTrue(lane.INSTALL_LANE_ENABLED)
        self.assertFalse(lane.AUTO_RETURN_ENABLED)
        self.assertFalse(lane.BOOT_RESUME_ENABLED)
        self.assertTrue(lane.POD_PLACE_ENABLED)

        # With POD_PLACE_ENABLED on and nothing waiting (missing or settled record),
        # resume_pod returns after one cheap read without taking transaction_lock.
        with (patch.object(lane, 'POD_PLACE_ENABLED', True),
              patch.object(om_release, 'transaction_lock', side_effect=AssertionError('must not lock when idle'))):
            self.assertEqual(lane.resume_pod()['code'], 'no_pending_pod')
            rec = self._base_record('5' * 32, status='COMPLETE')
            lane.save(rec)
            self.assertEqual(lane.resume_pod()['code'], 'no_pending_pod')

    def test_519_prewrite_refusal_by_class_not_sentence_and_postwrite_counter_test(self):
        import shutil
        import om_pod_install
        from test_pod_install import _build_verified_installed_release, _place_standalone_v1, _scrubbed_env

        _place_standalone_v1(self.home, version='0.23.115')
        env = _scrubbed_env(self.home)
        rel_new = _build_verified_installed_release(
            self.root / 'rel-new', version='0.6.911', commit='a' * 40, tree='1' * 40, manifest_digest='2' * 64,
        )
        shutil.copytree(rel_new, self.installed)
        rec = self._base_record('6' * 32, status='ACCEPT')
        lane.save(rec)

        with patch.object(lane, 'POD_PLACE_ENABLED', True):
            lane.snapshot_pod_prior(rec, home=self.home, current_release_root=self.installed, env=env)

            # 1. Changing the refusal sentence completely keeps clean pre-write classification by class + code.
            def _altered_sentence_prewrite(*args, guard_check=None, attempt=None, **kwargs):
                self.assertIsNone(guard_check(attempt))
                raise om_pod_install.PodInstallPrewriteRefusal('entirely different message wording', code='later_edit')

            with patch.object(om_pod_install, 'place_as_owner', side_effect=_altered_sentence_prewrite):
                res_pre = lane.place_pod(rec, self.installed)
            self.assertEqual((res_pre['code'], res_pre['pod']['state']), ('pod_failed', 'failed'))
            self.assertIsNone(lane.load()['pod']['in_flight_attempt_id'])

            # 2. Plain PodInstallError carrying old refusal words is NOT treated as clean pre-write refusal.
            rec['pod'].update(state='snapshot_taken', phase='snapshot', in_flight_attempt_id=None)
            lane.save(rec)

            def _plain_error_old_words(*args, guard_check=None, attempt=None, **kwargs):
                self.assertIsNone(guard_check(attempt))
                raise om_pod_install.PodInstallError('Later edit detected in Pod bundle; holding for reconciliation')

            with patch.object(om_pod_install, 'place_as_owner', side_effect=_plain_error_old_words):
                res_plain = lane.place_pod(rec, self.installed)
            self.assertEqual((res_plain['code'], res_plain['pod']['state']), ('unfinished', 'unfinished'))
            self.assertIsNotNone(lane.load()['pod']['in_flight_attempt_id'])

            # 3. Counter-test: the exact same PodInstallPrewriteRefusal raised AFTER the first live write
            # (inside _commit_placement after interim receipt write) is downgraded and ends as unfinished.
            rec['pod'].update(state='snapshot_taken', phase='snapshot', in_flight_attempt_id=None)
            lane.save(rec)

            def _same_refusal_after_first_write(*args, guard_check=None, attempt=None, **kwargs):
                def _after_first_write(step: str) -> None:
                    if step == 'after_installing_receipt':
                        raise om_pod_install.PodInstallPrewriteRefusal(
                            'Later edit detected in Pod bundle; holding for reconciliation',
                            code='later_edit',
                        )
                return om_pod_install.place(
                    args[0], home=kwargs['home'], env=kwargs['env'],
                    attempt=attempt, guard_check=guard_check, interrupt_hook=_after_first_write,
                )

            with patch.object(om_pod_install, 'place_as_owner', side_effect=_same_refusal_after_first_write):
                res_post = lane.place_pod(rec, self.installed)
            self.assertEqual((res_post['code'], res_post['pod']['state']), ('unfinished', 'unfinished'))
            self.assertIsNotNone(lane.load()['pod']['in_flight_attempt_id'])

    def test_519_defer_pod_waiting_restore_urgent_install_and_no_further_pod_touches(self):
        import shutil
        import subprocess
        import om_pod_install
        from test_pod_install import _build_verified_installed_release, _place_standalone_v1, _scrubbed_env

        def _chmod_dirs(tree: pathlib.Path) -> None:
            for item in (tree, *[p for p in tree.rglob('*') if p.is_dir()]):
                os.chmod(item, 0o755)

        _place_standalone_v1(self.home, version='0.23.115')
        env = _scrubbed_env(self.home)
        rel_old = _build_verified_installed_release(
            self.root / 'rel-old', version='0.6.900', commit='a' * 40, tree='1' * 40, manifest_digest='2' * 64,
            pod_edits={'VERSION': b'0.6.900\n'},
        )
        rel_new = _build_verified_installed_release(
            self.root / 'rel-new', version='0.6.901', commit='b' * 40, tree='3' * 40, manifest_digest='4' * 64,
            pod_edits={'VERSION': b'0.6.901\n'},
        )
        shutil.copytree(rel_new, self.installed)
        _chmod_dirs(self.installed)
        kit1 = self.rollback / 'kit-1'
        shutil.copytree(rel_old, kit1)
        _chmod_dirs(kit1)

        tx1 = '7' * 32
        rec1 = self._base_record(tx1, status='ACCEPT')
        rec1.update(snapshot=str(kit1), restorable=True, prior=lane.claimed_identity(kit1))
        lane.save(rec1)

        def _root_ctx():
            stack = contextlib.ExitStack()
            stack.enter_context(patch.object(os, 'geteuid', return_value=0))
            stack.enter_context(patch.object(lane, '_require_live_settings', return_value=True))
            stack.enter_context(patch.object(om_core, 'require_host', return_value=None))
            stack.enter_context(patch.object(om_core, 'as_owner', side_effect=lambda cmd: cmd))
            return stack

        with (patch.object(lane, 'INSTALL_LANE_ENABLED', True),
              patch.object(lane, 'POD_PLACE_ENABLED', True),
              patch.object(lane, '_prepare_units', return_value={'boot_id': 'a' * 32, 'monotonic_us': 1, 'states': {}})):
            snap1 = lane.snapshot_pod_prior(rec1, home=self.home, current_release_root=self.installed, env=env, machine_lock_version='0.23.115')
            placed = lane.place_pod(rec1, self.installed)
            self.assertEqual(placed['pod']['state'], 'placed')

            # OS returns to rel_old while a live busy owner process holds Pod dir -> waiting_restore.
            shutil.rmtree(self.installed)
            shutil.copytree(rel_old, self.installed)
            _chmod_dirs(self.installed)
            rec1.update(
                status='RESTORE', phase='RESTORE',
                restore={'state': 'restored_unaccepted', 'step': 'pod_restore', 'installed_path': str(self.installed),
                         'snapshot_path': str(kit1), 'failed_path': str(kit1), 'runner_path': str(self.installed)},
            )
            lane.save(rec1)
            holder = subprocess.Popen(
                [sys.executable, '-IB', '-c', 'import sys; print("LIVE", flush=True); sys.stdin.readline()'],
                cwd=self.home / '.agents/skills/pod', env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(holder.stdout.readline().strip(), 'LIVE')
                wres = lane.restore_pod(rec1)
                self.assertEqual(wres['pod']['state'], 'waiting_restore')
                self.assertIn(f'defer-pod --transaction {tx1}', wres['pod']['urgent_bypass_command'])
                with self.assertRaisesRegex(lane.LaneHold, 'pod_placement_pending'):
                    lane.check_previous()

                # Run the documented CLI way out; must print one plain sentence noting OS is back while Pod is newer.
                buf = io.StringIO()
                with _root_ctx(), contextlib.redirect_stdout(buf):
                    rc = lane.main(['defer-pod', '--transaction', tx1])
                self.assertEqual(rc, 0)
                line = buf.getvalue().strip()
                self.assertEqual(len(line.splitlines()), 1)
                self.assertIn('OS is already back on the earlier release while Pod is still on the newer copy', line)
                self.assertIn(snap1['snapshot_path'], line)
                self.assertIsNone(holder.poll())

                # Written record uses only today's POD_STATES (no new state) and clears urgent_bypass_command.
                today_states = frozenset(('snapshot_taken', 'placed', 'waiting_place', 'waiting_restore', 'unfinished', 'restored', 'failed'))
                saved = lane.load()
                self.assertEqual(saved['status'], 'HOLD')
                self.assertEqual(saved['reason'], 'pod_deferred_for_urgent_repair')
                self.assertEqual(saved['pod']['state'], 'failed')
                self.assertIn(saved['pod']['state'], today_states)
                self.assertIsNone(lane.pod_status()['urgent_bypass_command'])
                with patch.object(lane, 'POD_STATES', today_states):
                    self.assertEqual(lane.read_record()[0], 'good')

                # Repeat defer-pod is idempotent.
                with _root_ctx():
                    self.assertEqual(lane.defer_pod(tx1)['code'], 'already_deferred')

                # After defer-pod, neither resume_pod, recover nor boot_resume touches Pod again for tx1.
                with (_root_ctx(),
                      patch.object(om_pod_install, 'place_as_owner', side_effect=AssertionError('must not place')),
                      patch.object(om_pod_install, 'restore_as_owner', side_effect=AssertionError('must not restore'))):
                    self.assertEqual(lane.resume_pod()['code'], 'no_pending_pod')
                    self.assertEqual(lane.recover(tx1, kit=self.installed)['code'], 'already_settled')
                    with patch.object(lane, 'BOOT_RESUME_ENABLED', True):
                        self.assertEqual(lane.boot_resume()['code'], 'no_active_restore')

                # Urgent following installation proceeds while holder stays alive, snapshots what is really live
                # (newer Pod 0.6.901), and keeps the older snapshot (0.23.115) protected.
                tx2_id = '8' * 32
                tx2 = om_release.Transaction(tx2_id, 'dev', 'now', from_version='0.6.900', to_version='0.6.902', status='complete')
                lane.check_previous()
                prep2 = lane.prepare(tx2)
                snap2 = lane.snapshot_pod_prior(prep2[0], home=self.home, current_release_root=self.installed, env=env)
                self.assertEqual(snap2['version'], '0.6.901')
                kit2 = self.rollback / 'kit-2'
                shutil.copytree(self.installed, kit2)
                _chmod_dirs(kit2)
                lane.bind(prep2)

                self.assertIsNone(holder.poll())
                self.assertEqual(om_pod_install.verify_snapshot(pathlib.Path(snap1['snapshot_path']), expected_root_uid=os.getuid(), expected_owner_uid=os.getuid())['meta']['version'], '0.23.115')
                self.assertEqual(om_pod_install.verify_snapshot(pathlib.Path(snap2['snapshot_path']), expected_root_uid=os.getuid(), expected_owner_uid=os.getuid())['meta']['version'], '0.6.901')
                deps = lane.rollback_dependencies(self.rollback)
                self.assertIn(snap1['snapshot_path'], deps)
                self.assertIn(snap2['snapshot_path'], deps)
                self.assertIn(str(kit1), deps)
                self.assertIn(str(kit2), deps)
            finally:
                holder.stdin.write('EXIT\n')
                holder.stdin.flush()
                holder.communicate(timeout=10)

    def test_519_defer_pod_settled_complete_accept_same_version_and_unfinished_digest_guard(self):
        import shutil
        import subprocess
        import om_pod_install
        from test_pod_install import _build_verified_installed_release, _place_standalone_v1, _scrubbed_env

        def _chmod_dirs(tree: pathlib.Path) -> None:
            for item in (tree, *[p for p in tree.rglob('*') if p.is_dir()]):
                os.chmod(item, 0o755)

        _place_standalone_v1(self.home, version='0.23.115')
        env = _scrubbed_env(self.home)
        rel_new = _build_verified_installed_release(
            self.root / 'rel-new', version='0.6.901', commit='b' * 40, tree='3' * 40, manifest_digest='4' * 64,
            pod_edits={'VERSION': b'0.6.901\n'},
        )
        shutil.copytree(rel_new, self.installed)
        _chmod_dirs(self.installed)

        def _root_ctx():
            stack = contextlib.ExitStack()
            stack.enter_context(patch.object(os, 'geteuid', return_value=0))
            stack.enter_context(patch.object(lane, '_require_live_settings', return_value=True))
            stack.enter_context(patch.object(om_core, 'require_host', return_value=None))
            stack.enter_context(patch.object(om_core, 'as_owner', side_effect=lambda cmd: cmd))
            return stack

        with (patch.object(lane, '_prepare_units', return_value={'boot_id': 'a' * 32, 'monotonic_us': 1, 'states': {}}),
              patch.object(lane, 'INSTALL_LANE_ENABLED', True),
              patch.object(lane, 'POD_PLACE_ENABLED', True)):
            # 1. Settled COMPLETE keeps COMPLETE after defer-pod.
            tx_c = '9' * 32
            rec_c = self._base_record(tx_c, status='COMPLETE')
            lane.save(rec_c)
            lane.snapshot_pod_prior(rec_c, home=self.home, current_release_root=self.installed, env=env)
            rec_c['pod'].update(state='waiting_place', phase='place', status_text=lane.POD_STATUS_WAITING_PLACE)
            lane.save(rec_c)
            with _root_ctx():
                out_c = lane.defer_pod(tx_c)
            self.assertEqual((out_c['code'], lane.load()['status'], lane.load()['pod']['state']), ('pod_deferred', 'COMPLETE', 'failed'))

            # 2. ACCEPT settles to HOLD; reconcile_interrupted reports HOLD, version_blocked blocks auto-retry,
            #    while a hand-started install of the SAME version still succeeds.
            tx_a = 'a' * 32
            rec_a = self._base_record(tx_a, status='ACCEPT')
            lane.save(rec_a)
            lane.snapshot_pod_prior(rec_a, home=self.home, current_release_root=self.installed, env=env)
            rec_a['pod'].update(state='waiting_place', phase='place', status_text=lane.POD_STATUS_WAITING_PLACE)
            lane.save(rec_a)
            with _root_ctx():
                out_a = lane.defer_pod(tx_a)
            self.assertEqual((out_a['code'], lane.load()['status'], lane.load()['reason']), ('pod_deferred', 'HOLD', 'pod_deferred_for_urgent_repair'))
            self.assertEqual(lane.reconcile_interrupted()['reason'], 'pod_deferred_for_urgent_repair')
            self.assertTrue(lane.version_blocked('0.6.901'))
            tx_same = om_release.Transaction('b' * 32, 'dev', 'now', from_version='0.6.901', to_version='0.6.901', status='complete')
            lane.check_previous()
            prep_same = lane.prepare(tx_same)
            self.assertEqual(prep_same[0]['transaction_id'], 'b' * 32)

            # 3. pod_status withholds urgent_bypass_command for unfinished, in-flight, and mid-exchange RESTORE.
            lane.snapshot_pod_prior(prep_same[0], home=self.home, current_release_root=self.installed, env=env)
            rec_u = lane.load()
            rec_u['pod'].update(state='waiting_place', phase='place', in_flight_attempt_id='1' * 32)
            self.assertIsNone(lane.pod_status(rec_u)['urgent_bypass_command'])
            rec_u['pod'].update(state='unfinished', in_flight_attempt_id=None)
            self.assertIsNone(lane.pod_status(rec_u)['urgent_bypass_command'])
            rec_mid = {**rec_u, 'status': 'RESTORE', 'restore': {'step': 'exchange'}, 'pod': {**rec_u['pod'], 'state': 'waiting_restore'}}
            self.assertIsNone(lane.pod_status(rec_mid)['urgent_bypass_command'])

            # 4. Unfinished + busy caller + half-written live files -> retry defers, digest check fails -> REFUSED.
            rec_u.update(status='ACCEPT', phase='ACCEPT', restorable=False)
            rec_u['pod'].update(state='unfinished', phase='place', status_text='unfinished', in_flight_attempt_id='1' * 32)
            lane.save(rec_u)
            receipt_path = self.home / '.local/share/pod/install.json'
            orig_receipt = receipt_path.read_bytes()
            bad_doc = json.loads(orig_receipt.decode('utf-8'))
            bad_doc['status'] = 'installing'
            receipt_path.write_text(json.dumps(bad_doc), encoding='utf-8')
            holder = subprocess.Popen(
                [sys.executable, '-IB', '-c', 'import sys; print("LIVE", flush=True); sys.stdin.readline()'],
                cwd=self.home / '.agents/skills/pod', env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(holder.stdout.readline().strip(), 'LIVE')
                with _root_ctx():
                    ref1 = lane.defer_pod('b' * 32)
                self.assertEqual(ref1['code'], 'pod_unfinished_unverified')
                self.assertIn('docs/run/MAINTAIN.md', ref1['summary'])
                # Must stay unfinished (never downgraded to waiting_place) and still refuse a second attempt.
                self.assertEqual(lane.load()['pod']['state'], 'unfinished')
                with _root_ctx():
                    self.assertEqual(lane.defer_pod('b' * 32)['code'], 'pod_unfinished_unverified')

                # Restore exact earlier receipt so live files match full prior snapshot by digest -> defer allowed.
                receipt_path.write_bytes(orig_receipt)
                with _root_ctx():
                    ok_prior = lane.defer_pod('b' * 32)
                self.assertEqual((ok_prior['code'], lane.load()['pod']['state']), ('pod_deferred', 'failed'))
                self.assertIsNone(holder.poll())
            finally:
                holder.stdin.write('EXIT\n')
                holder.stdin.flush()
                holder.communicate(timeout=10)

            # 5. Unfinished with no busy caller -> defer-pod tries retry first and finishes Pod cleanly.
            tx_r = 'c' * 32
            rec_r = self._base_record(tx_r, status='ACCEPT')
            lane.save(rec_r)
            lane.snapshot_pod_prior(rec_r, home=self.home, current_release_root=self.installed, env=env)
            rec_r['pod'].update(state='unfinished', phase='place', status_text='unfinished', in_flight_attempt_id='2' * 32)
            lane.save(rec_r)
            with _root_ctx():
                resumed = lane.defer_pod(tx_r)
            self.assertEqual((resumed['code'], lane.load()['status'], lane.load()['pod']['state']), ('pod_resumed', 'COMPLETE', 'placed'))

            # 6. Unfinished with live files matching full candidate copy (distinct from prior 0.23.115) under busy caller -> defer allowed.
            home_c = self.root / 'home-cand'
            home_c.mkdir()
            env_c = _scrubbed_env(home_c)
            _place_standalone_v1(home_c, version='0.23.115')
            tx_cand = 'd' * 32
            rec_cand = self._base_record(tx_cand, status='ACCEPT')
            lane.save(rec_cand)
            lane.snapshot_pod_prior(rec_cand, home=home_c, current_release_root=self.installed, env=env_c)
            placed_c = lane.place_pod(rec_cand, self.installed)
            self.assertEqual(placed_c['pod']['state'], 'placed')
            rec_cand = lane.load()
            rec_cand['pod'].update(state='unfinished', phase='restore', status_text='unfinished', in_flight_attempt_id='3' * 32)
            lane.save(rec_cand)
            holder2 = subprocess.Popen(
                [sys.executable, '-IB', '-c', 'import sys; print("LIVE", flush=True); sys.stdin.readline()'],
                cwd=home_c / '.agents/skills/pod', env=env_c,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(holder2.stdout.readline().strip(), 'LIVE')
                with _root_ctx():
                    ok_cand = lane.defer_pod(tx_cand)
                self.assertEqual((ok_cand['code'], lane.load()['pod']['state']), ('pod_deferred', 'failed'))
                self.assertIn('OS is already back on the earlier release while Pod is still on the newer copy', ok_cand['summary'])
                self.assertIsNone(holder2.poll())
            finally:
                holder2.stdin.write('EXIT\n')
                holder2.stdin.flush()
                holder2.communicate(timeout=10)

    def test_519_a1_review_regressions_in_flight_promotion_prewrite_unfinished_and_no_stale_cmd(self):
        import shutil
        import subprocess
        import om_pod_install
        from test_pod_install import _build_verified_installed_release, _place_standalone_v1, _scrubbed_env

        def _chmod_dirs(tree: pathlib.Path) -> None:
            for item in (tree, *[p for p in tree.rglob('*') if p.is_dir()]):
                os.chmod(item, 0o755)

        def _root_ctx():
            stack = contextlib.ExitStack()
            stack.enter_context(patch.object(os, 'geteuid', return_value=0))
            stack.enter_context(patch.object(lane, '_require_live_settings', return_value=True))
            stack.enter_context(patch.object(om_core, 'require_host', return_value=None))
            stack.enter_context(patch.object(om_core, 'as_owner', side_effect=lambda cmd: cmd))
            return stack

        rel_old = _build_verified_installed_release(
            self.root / 'rel-old-a1', version='0.6.900', commit='a' * 40, tree='1' * 40, manifest_digest='2' * 64,
            pod_edits={'VERSION': b'0.6.900\n'},
        )
        rel_new = _build_verified_installed_release(
            self.root / 'rel-new-a1', version='0.6.901', commit='b' * 40, tree='3' * 40, manifest_digest='4' * 64,
            pod_edits={'VERSION': b'0.6.901\n'},
        )
        shutil.copytree(rel_new, self.installed)
        _chmod_dirs(self.installed)

        with patch.object(lane, 'POD_PLACE_ENABLED', True):
            # a1.1: Interrupted in-flight attempt (state still snapshot_taken, in_flight_attempt_id set)
            # must promote to state='unfinished' before clearing in_flight_attempt_id on retry,
            # so a deferred retry never downgrades it to waiting_place or exposes urgent_bypass_command.
            home1 = self.root / 'home-a1-1'
            home1.mkdir()
            env1 = _scrubbed_env(home1)
            _place_standalone_v1(home1, version='0.23.115')
            tx1 = '1' * 32
            rec1 = self._base_record(tx1, status='ACCEPT')
            lane.save(rec1)
            lane.snapshot_pod_prior(rec1, home=home1, current_release_root=self.installed, env=env1)
            rec1 = lane.load()
            rec1['pod'].update(state='snapshot_taken', phase='place', attempt_id='a' * 32, in_flight_attempt_id='a' * 32)
            lane.save(rec1)
            receipt1 = home1 / '.local/share/pod/install.json'
            doc1 = json.loads(receipt1.read_text(encoding='utf-8'))
            doc1['status'] = 'installing'
            receipt1.write_text(json.dumps(doc1), encoding='utf-8')
            holder = subprocess.Popen(
                [sys.executable, '-IB', '-c', 'import sys; print("LIVE", flush=True); sys.stdin.readline()'],
                cwd=home1 / '.agents/skills/pod', env=env1,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(holder.stdout.readline().strip(), 'LIVE')
                res_retry = lane.resume_pod()
                self.assertEqual(res_retry['pod']['state'], 'unfinished')
                self.assertEqual(lane.load()['pod']['state'], 'unfinished')
                self.assertIsNone(lane.pod_status()['urgent_bypass_command'])
                with _root_ctx():
                    ref = lane.defer_pod(tx1)
                self.assertEqual(ref['code'], 'pod_unfinished_unverified')
                self.assertEqual(lane.load()['pod']['state'], 'unfinished')
            finally:
                holder.stdin.write('EXIT\n')
                holder.stdin.flush()
                holder.communicate(timeout=10)

            # a1.2: Standalone v1 -> OS upgrade interrupted after writing interim installing receipt
            # leaves old standalone launcher on disk; retry hits PodInstallPrewriteRefusal ('foreign_path').
            # Must stay unfinished and defer_pod must refuse (pod_unfinished_unverified, exit 1), never pod_resumed.
            home2 = self.root / 'home-a1-2'
            home2.mkdir()
            env2 = _scrubbed_env(home2)
            _place_standalone_v1(home2, version='0.23.115')
            tx2 = '2' * 32
            rec2 = self._base_record(tx2, status='ACCEPT')
            lane.save(rec2)
            lane.snapshot_pod_prior(rec2, home=home2, current_release_root=self.installed, env=env2)

            def _crash_after_interim(step: str) -> None:
                if step == 'after_installing_receipt':
                    raise RuntimeError('simulated crash after interim receipt')

            with self.assertRaises(RuntimeError):
                om_pod_install.place(self.installed, home=home2, env=env2, interrupt_hook=_crash_after_interim)
            rec2 = lane.load()
            rec2['pod'].update(state='unfinished', phase='place', status_text='unfinished', in_flight_attempt_id='b' * 32)
            lane.save(rec2)
            buf2 = io.StringIO()
            with _root_ctx(), contextlib.redirect_stdout(buf2):
                rc2 = lane.main(['defer-pod', '--transaction', tx2, '--json'])
            self.assertEqual(rc2, 1)
            out2 = json.loads(buf2.getvalue())
            self.assertEqual(out2['code'], 'pod_unfinished_unverified')
            self.assertEqual(lane.load()['pod']['state'], 'unfinished')

            # a1.3: defer-pod retrying an unfinished RESTORE at pod_restore that succeeds (FAILED_RESTORED)
            # must omit recovery_command so plain CLI output prints only the one summary sentence.
            home3 = self.root / 'home-a1-3'
            home3.mkdir()
            env3 = _scrubbed_env(home3)
            _place_standalone_v1(home3, version='0.23.115')
            tx3 = '3' * 32
            rec3 = self._base_record(tx3, status='ACCEPT')
            lane.save(rec3)
            lane.snapshot_pod_prior(rec3, home=home3, current_release_root=self.installed, env=env3)
            placed3 = lane.place_pod(rec3, self.installed)
            self.assertEqual(placed3['pod']['state'], 'placed')
            shutil.rmtree(self.installed)
            shutil.copytree(rel_old, self.installed)
            _chmod_dirs(self.installed)
            rec3 = lane.load()
            rec3.update(
                status='RESTORE', phase='RESTORE',
                restore={'state': 'restored_unaccepted', 'step': 'pod_restore', 'installed_path': str(self.installed),
                         'runner_path': str(self.installed),
                         'recovery_command': f'sudo python3 -I {self.installed}/lib/om_release_lane.py recover --transaction {tx3}'},
            )
            rec3['pod'].update(state='unfinished', phase='restore', status_text='unfinished', in_flight_attempt_id='c' * 32)
            lane.save(rec3)
            buf3 = io.StringIO()
            with _root_ctx(), contextlib.redirect_stdout(buf3):
                rc3 = lane.main(['defer-pod', '--transaction', tx3])
            self.assertEqual(rc3, 0)
            lines3 = buf3.getvalue().strip().splitlines()
            self.assertEqual(len(lines3), 1)
            self.assertNotIn('Recovery command:', buf3.getvalue())
            self.assertEqual((lane.load()['status'], lane.load()['pod']['state']), ('FAILED_RESTORED', 'restored'))

    def test_manual_restore_pod_way_back_and_resume_pod_respects_restored_state(self):
        """#530 c6 / cond #3: restore-pod returns prior Pod offline, resume_pod does not re-place it, and old pair stays."""
        import shutil
        import subprocess
        import om_core
        from test_pod_install import _build_verified_installed_release, _place_standalone_v1, _scrubbed_env

        def _chmod_dirs(tree: pathlib.Path) -> None:
            for item in (tree, *[p for p in tree.rglob('*') if p.is_dir()]):
                os.chmod(item, 0o755)

        def _root_ctx():
            stack = contextlib.ExitStack()
            stack.enter_context(patch.object(os, 'geteuid', return_value=0))
            stack.enter_context(patch.object(lane, '_require_live_settings', return_value=True))
            stack.enter_context(patch.object(om_core, 'require_host', return_value=None))
            stack.enter_context(patch.object(om_core, 'as_owner', side_effect=lambda cmd: cmd))
            return stack

        rel_old = _build_verified_installed_release(
            self.root / 'rel-old-c6', version='0.6.900', commit='a' * 40, tree='1' * 40, manifest_digest='2' * 64,
            pod_edits={'VERSION': b'0.6.900\n'},
        )
        rel_new = _build_verified_installed_release(
            self.root / 'rel-new-c6', version='0.6.901', commit='b' * 40, tree='3' * 40, manifest_digest='4' * 64,
            pod_edits={'VERSION': b'0.6.901\n'},
        )
        shutil.copytree(rel_new, self.installed)
        _chmod_dirs(self.installed)
        home = self.root / 'home-c6'
        home.mkdir()
        env = _scrubbed_env(home)
        _place_standalone_v1(home, version='0.23.115')
        cfg = home / '.config/pod/config.yaml'
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text('schema: pod/v2\n# owner-pref\n', encoding='utf-8')
        tx_id = '9' * 32
        rec = self._base_record(tx_id, status='COMPLETE')
        lane.save(rec)
        with patch.object(lane, 'POD_PLACE_ENABLED', True):
            lane.snapshot_pod_prior(rec, home=home, current_release_root=self.installed, env=env)
            placed = lane.place_pod(lane.load(), self.installed)
            self.assertEqual(placed['pod']['state'], 'placed')
            self.assertEqual((home / '.agents/skills/pod/VERSION').read_text(encoding='ascii').strip(), '0.6.901')
            # Busy caller causes restore-pod to defer without killing the caller; once caller exits, restore succeeds.
            holder = subprocess.Popen(
                [sys.executable, '-IB', '-c', 'import sys; print("LIVE", flush=True); sys.stdin.readline()'],
                cwd=home / '.agents/skills/pod', env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(holder.stdout.readline().strip(), 'LIVE')
                buf_busy = io.StringIO()
                with _root_ctx(), contextlib.redirect_stdout(buf_busy):
                    rc_busy = lane.main(['restore-pod', '--transaction', tx_id, '--json'])
                self.assertEqual(rc_busy, 1)
                self.assertEqual(json.loads(buf_busy.getvalue())['code'], 'waiting_restore')
                self.assertIsNone(holder.poll())
            finally:
                holder.stdin.write('EXIT\n')
                holder.stdin.flush()
                holder.communicate(timeout=10)

            # Once caller exits, restore-pod succeeds and writes durable restored state.
            buf_ok = io.StringIO()
            with _root_ctx(), contextlib.redirect_stdout(buf_ok):
                rc_ok = lane.main(['restore-pod', '--transaction', tx_id, '--json'])
            self.assertEqual(rc_ok, 0, buf_ok.getvalue())
            out_ok = json.loads(buf_ok.getvalue())
            self.assertEqual(out_ok['code'], 'pod_restored')
            self.assertEqual(out_ok['pod']['state'], 'restored')
            self.assertEqual((home / '.agents/skills/pod/VERSION').read_text(encoding='ascii').strip(), '0.23.115')
            self.assertEqual(json.loads((home / '.local/share/pod/install.json').read_text(encoding='utf-8'))['schema'], 'pod-install/v1')

            # Regular check (resume_pod) between restore-pod and OS return must NOT re-place 0.6.901.
            retry_after = lane.resume_pod()
            self.assertEqual(retry_after['code'], 'no_pending_pod')
            self.assertEqual((home / '.agents/skills/pod/VERSION').read_text(encoding='ascii').strip(), '0.23.115')

            # Idempotent second invocation returns already_restored (exit 0).
            buf_again = io.StringIO()
            with _root_ctx(), contextlib.redirect_stdout(buf_again):
                rc_again = lane.main(['restore-pod', '--transaction', tx_id, '--json'])
            self.assertEqual(rc_again, 0)
            self.assertEqual(json.loads(buf_again.getvalue())['code'], 'already_restored')

            # Simulated repair_os returning /usr/local/lib/om to 0.6.900 leaves exact prior pair and preferences intact.
            shutil.rmtree(self.installed)
            shutil.copytree(rel_old, self.installed)
            _chmod_dirs(self.installed)
            self.assertEqual((self.installed / 'VERSION').read_text(encoding='ascii').strip(), '0.6.900')
            self.assertEqual((home / '.agents/skills/pod/VERSION').read_text(encoding='ascii').strip(), '0.23.115')
            self.assertIn('# owner-pref', cfg.read_text(encoding='utf-8'))

    def test_hold_with_auto_return_off_allows_next_ordinary_install(self):
        """#530 cond #4: HOLD (auto_return_disabled) is archived cleanly by the next ordinary OS installation."""
        import hashlib
        import shutil
        from test_pod_install import _build_verified_installed_release

        def _chmod_dirs(tree: pathlib.Path) -> None:
            for item in (tree, *[p for p in tree.rglob('*') if p.is_dir()]):
                os.chmod(item, 0o755)

        rel_v1 = _build_verified_installed_release(
            self.root / 'rel-h-v1', version='0.6.910', commit='1' * 40, tree='2' * 40, manifest_digest='3' * 64,
        )
        # Include om_release_lane.py in rel_v1 so prior_recover_capable is True and AUTO_RETURN_ENABLED=False is the sole hold reason.
        runner_dst = rel_v1 / 'lib/om_release_lane.py'
        shutil.copy2(support.ROOT / 'kit/lib/om_release_lane.py', runner_dst)
        os.chmod(runner_dst, 0o644)
        manifest_v1 = {
            p.relative_to(rel_v1).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(rel_v1.rglob('*'))
            if p.is_file() and p.name != 'source-manifest.json' and '__pycache__' not in p.parts
        }
        (rel_v1 / 'source-manifest.json').write_text(json.dumps(manifest_v1, indent=2) + '\n', encoding='utf-8')
        os.chmod(rel_v1 / 'source-manifest.json', 0o644)
        rel_v2 = _build_verified_installed_release(
            self.root / 'rel-h-v2', version='0.6.911', commit='4' * 40, tree='5' * 40, manifest_digest='6' * 64,
        )
        shutil.copytree(rel_v1, self.installed)
        _chmod_dirs(self.installed)
        tx1 = SimpleNamespace(
            id='a' * 32, role='dev', to_version='0.6.911', status='complete', changes={},
            runtime_policy_staged=False, pending_activation=False, pending_activation_unknown=False,
            maintenance=None, maintenance_scope=None, relay=None, om_comms=None, browser=None, browsers={},
            phases=[{'name': 'admin-migrate', 'status': 'done', 'effect': {'known': True, 'changed': False}}],
            browser_engine={'state': 'absent'}, hermes={'state': 'current', 'managed_changed': False},
        )
        snap1 = self.rollback / 'kit-100'
        with (patch.object(lane, 'INSTALL_LANE_ENABLED', True),
              patch.object(lane, 'AUTO_RETURN_ENABLED', False),
              patch.object(lane, '_prepare_units', return_value={'boot_id': '0' * 32, 'monotonic_us': 1, 'states': {}}),
              patch.object(lane, '_check_services', return_value=({'status': 'pass', 'detail': 'services_ok'}, [])),
              patch.object(lane, '_kit_backed_units', return_value=set()),
              patch('om_kit.integrity', return_value=([], False))):
            prep1 = lane.prepare(tx1)
            shutil.copytree(self.installed, snap1)
            _chmod_dirs(snap1)
            shutil.rmtree(self.installed)
            shutil.copytree(rel_v2, self.installed)
            _chmod_dirs(self.installed)
            lane.record_candidate(prep1, self.installed)
            lane.bind(prep1)
            # Forced command failure with AUTO_RETURN_ENABLED=False settles HOLD (not RESTORE).
            held = lane.evaluate_and_settle(
                lane.load(), tx=tx1,
                check_command=lambda: ('fail', 'command_startup_failed'),
                check_admission=lambda: ('pass', 'seat_admission_ok'),
            )
            self.assertEqual(held['status'], 'HOLD')
            self.assertEqual(held['record']['reason'], 'auto_return_disabled')

            # Next ordinary installation archives the settled HOLD and reaches COMPLETE cleanly.
            tx2 = SimpleNamespace(**{**tx1.__dict__, 'id': 'b' * 32})
            lane.check_previous()
            self.assertTrue((self.rollback / f'release-lane-{tx1.id}.json').is_file())
            prep2 = lane.prepare(tx2)
            lane.bind(prep2)
            done = lane.evaluate_and_settle(
                lane.load(), tx=tx2,
                check_command=lambda: ('pass', 'command_ok'),
                check_admission=lambda: ('pass', 'seat_admission_ok'),
            )
            self.assertEqual(done['status'], 'COMPLETE')

    def test_stop_after_exchange_before_bind_settles_hold_and_recovers_cleanly(self):
        """#530 cond #7: server stop strictly after atomic exchange and before bind() settles HOLD and never sticks retention or next install."""
        import shutil
        from test_pod_install import _build_verified_installed_release

        def _chmod_dirs(tree: pathlib.Path) -> None:
            for item in (tree, *[p for p in tree.rglob('*') if p.is_dir()]):
                os.chmod(item, 0o755)

        rel_v1 = _build_verified_installed_release(
            self.root / 'rel-s4-v1', version='0.6.920', commit='a' * 40, tree='b' * 40, manifest_digest='c' * 64,
        )
        rel_v2 = _build_verified_installed_release(
            self.root / 'rel-s4-v2', version='0.6.921', commit='d' * 40, tree='e' * 40, manifest_digest='f' * 64,
        )
        shutil.copytree(rel_v1, self.installed)
        _chmod_dirs(self.installed)
        tx1 = SimpleNamespace(
            id='c' * 32, role='dev', to_version='0.6.921', status='complete', changes={},
            runtime_policy_staged=False, pending_activation=False, pending_activation_unknown=False,
            maintenance=None, maintenance_scope=None, relay=None, om_comms=None, browser=None, browsers={},
            phases=[{'name': 'admin-migrate', 'status': 'done', 'effect': {'known': True, 'changed': False}}],
            browser_engine={'state': 'absent'}, hermes={'state': 'current', 'managed_changed': False},
        )
        with (patch.object(lane, 'INSTALL_LANE_ENABLED', True),
              patch.object(lane, '_prepare_units', return_value={'boot_id': '0' * 32, 'monotonic_us': 1, 'states': {}}),
              patch.object(lane, '_check_services', return_value=({'status': 'pass', 'detail': 'services_ok'}, [])),
              patch.object(lane, '_kit_backed_units', return_value=set()),
              patch('om_kit.integrity', return_value=([], False))):
            prep1 = lane.prepare(tx1)
            lane.record_candidate(prep1, rel_v2)
            # Atomic exchange places v2 at INSTALLED and retains v1 in rollback, then process stops BEFORE lane.bind().
            snap_unlinked = self.rollback / 'kit-200'
            shutil.copytree(self.installed, snap_unlinked)
            _chmod_dirs(snap_unlinked)
            shutil.rmtree(self.installed)
            shutil.copytree(rel_v2, self.installed)
            _chmod_dirs(self.installed)
            self.assertEqual(lane.load()['status'], 'FORWARD')
            self.assertIsNone(lane.load()['snapshot'])

            # Reconcile settles FORWARD -> HOLD (interrupted_forward) and rollback_dependencies does not crash.
            report = lane.reconcile_interrupted()
            self.assertEqual(report['status'], 'HOLD')
            self.assertEqual(report['reason'], 'interrupted_forward')
            self.assertTrue(report['interrupted'])
            self.assertIsInstance(lane.rollback_dependencies(self.rollback), set)

            # Next ordinary install archives the interrupted HOLD and completes cleanly.
            tx2 = SimpleNamespace(**{**tx1.__dict__, 'id': 'd' * 32})
            lane.check_previous()
            self.assertTrue((self.rollback / f'release-lane-{tx1.id}.json').is_file())
            self.assertIsInstance(lane.rollback_dependencies(self.rollback), set)
            prep2 = lane.prepare(tx2)
            lane.bind(prep2)
            done = lane.evaluate_and_settle(
                lane.load(), tx=tx2,
                check_command=lambda: ('pass', 'command_ok'),
                check_admission=lambda: ('pass', 'seat_admission_ok'),
            )
            self.assertEqual(done['status'], 'COMPLETE')

    def test_automatic_release_install_stays_off_by_default(self):
        """#530 c7: automatic OS release installation stays off and lane auto-return/boot-resume remain disabled."""
        import om_admin_store
        import om_auto_install

        self.assertTrue(lane.INSTALL_LANE_ENABLED)
        self.assertFalse(lane.AUTO_RETURN_ENABLED)
        self.assertFalse(lane.BOOT_RESUME_ENABLED)
        self.assertTrue(lane.POD_PLACE_ENABLED)
        default_state = om_admin_store.Store.default_state()
        self.assertFalse(om_admin_store.installs_on(default_state))
        decision = om_auto_install.decide(om_auto_install.InstallInputs(
            stage='pre_download',
            admin_state=default_state,
            store_foreign=False,
            hold_active=False,
            cut_origin_verified=True,
            archive_verified=True,
            layout_compatible=True,
            installed_version='0.6.900',
            target_version='0.6.901',
            failed_versions=[],
            reversed_versions=[],
            disk_space_ok=True,
            hand_edited_files=[],
            requires_reboot=False,
            irreversible_layout_change=False,
            requires_spending=False,
            changes_passwords=False,
            risks_data_loss=False,
            changed_files={'kit/lib/om_release_lane.py': '100644 ' + 'a' * 40},
            protected_files=[],
            deep_reviewed_files={'kit/lib/om_release_lane.py': '100644 ' + 'a' * 40},
            install_in_progress=False,
            cut_in_progress=False,
            hermes_backup_in_progress=False,
            maintenance_in_progress=False,
            reboot_in_progress=False,
            recovery_in_progress=False,
            neighbour_blocker=None,
            browser_busy=False,
            hermes_restart_needed=False,
        ))
        self.assertFalse(decision.allow_install)
        self.assertEqual(decision.action, 'refuse')
        self.assertEqual(decision.codes(), ('setting_off',))

    def test_restore_pod_manual_guards_and_unsettled_restore_recovery_and_negative_rollback_deps(self):
        import shutil
        from test_pod_install import _build_verified_installed_release, _place_standalone_v1, _scrubbed_env

        def _chmod_dirs(tree: pathlib.Path) -> None:
            for item in (tree, *[p for p in tree.rglob('*') if p.is_dir()]):
                os.chmod(item, 0o755)

        def _root_ctx():
            stack = contextlib.ExitStack()
            stack.enter_context(patch.object(os, 'geteuid', return_value=0))
            stack.enter_context(patch.object(lane, '_require_live_settings', return_value=True))
            stack.enter_context(patch.object(om_core, 'require_host', return_value=None))
            stack.enter_context(patch.object(om_core, 'as_owner', side_effect=lambda cmd: cmd))
            return stack

        # 1. Pre-lock guard checks: non-root and unreadable live settings.
        with patch.object(os, 'geteuid', return_value=1000):
            self.assertEqual(lane.restore_pod_manual('tx-any')['code'], 'recovery_root_required')
        with patch.object(os, 'geteuid', return_value=0), patch.object(lane, '_require_live_settings', return_value=False):
            self.assertEqual(lane.restore_pod_manual('tx-any')['code'], 'settings_unreadable')

        # 2. Wrong transaction_id, missing snapshot, and active non-pod_restore RESTORE all refuse.
        rel = _build_verified_installed_release(
            self.root / 'rel-guard', version='0.6.915', commit='e' * 40, tree='f' * 40, manifest_digest='1' * 64,
        )
        shutil.copytree(rel, self.installed)
        _chmod_dirs(self.installed)
        tx_nosnap, tx_wrong, tx_restoring, tx_bad = '1' * 32, '2' * 32, '3' * 32, '4' * 32
        rec_no_snap = self._base_record(tx_nosnap, status='COMPLETE')
        rec_no_snap['snapshot'] = None
        rec_no_snap['restorable'] = False
        lane.save(rec_no_snap)
        with _root_ctx():
            self.assertEqual(lane.restore_pod_manual(tx_wrong)['code'], 'recovery_transaction_mismatch')
            self.assertEqual(lane.restore_pod_manual(tx_nosnap)['code'], 'no_pod_snapshot')

        rec_restore_ex = self._base_record(tx_restoring, status='RESTORE')
        rec_restore_ex['restore'] = {'step': 'exchange', 'state': 'restore_intent_recorded'}
        rec_restore_ex['pod'] = {
            'snapshot_path': str(self.rollback / ('pod-' + tx_restoring)),
            'state': 'waiting_restore', 'phase': 'restore',
        }
        lane.save(rec_restore_ex)
        with _root_ctx():
            self.assertEqual(lane.restore_pod_manual(tx_restoring)['code'], 'restore_in_progress')

        # 3. Crash after pod.state='restored' before _finish(): retry restore-pod settles RESTORE -> FAILED_RESTORED.
        home = self.root / 'home-guard'
        home.mkdir()
        env = _scrubbed_env(home)
        _place_standalone_v1(home, version='0.23.115')
        tx_id = '5' * 32
        rec_u = self._base_record(tx_id, status='COMPLETE')
        lane.save(rec_u)
        with patch.object(lane, 'POD_PLACE_ENABLED', True):
            lane.snapshot_pod_prior(rec_u, home=home, current_release_root=self.installed, env=env)
            rec_u = lane.load()
            rec_u.update(status='RESTORE', phase='RESTORE', restore={'step': 'pod_restore', 'state': 'restored_unaccepted'})
            rec_u['pod'].update(state='restored', phase='done', in_flight_attempt_id=None)
            lane.save(rec_u)
            self.assertTrue(lane._pod_pending(lane.load()))
            with _root_ctx():
                settled = lane.restore_pod_manual(tx_id)
            self.assertEqual(settled['code'], 'pod_restored')
            self.assertEqual(settled['status'], 'FAILED_RESTORED')
            after = lane.load()
            self.assertEqual(after['status'], 'FAILED_RESTORED')
            self.assertTrue(after['pod'].get('manual_restored_at'))
            self.assertFalse(lane._pod_pending(after))
            self.assertEqual(lane.resume_pod()['code'], 'no_pending_pod')
            with _root_ctx():
                self.assertEqual(lane.restore_pod_manual(tx_id)['code'], 'already_restored')

        # 4. Negative rollback_dependencies(): non-interrupted HOLD, restorable=True interrupted HOLD,
        #    and RESTORE with snapshot=None must all still raise Unreadable('unresolved_lane_snapshot').
        for case, overrides in (
            ('non_interrupted_hold', {'status': 'HOLD', 'phase': 'HOLD', 'interrupted': False, 'restorable': None, 'reason': 'apply_nonzero'}),
            ('corrupted_restorable_interrupted_hold', {'status': 'HOLD', 'phase': 'HOLD', 'interrupted': True, 'restorable': True, 'reason': 'interrupted_forward'}),
            ('restore_missing_snapshot', {'status': 'RESTORE', 'phase': 'RESTORE', 'interrupted': True, 'restorable': False, 'reason': ''}),
        ):
            with self.subTest(case=case):
                bad = self._base_record(tx_bad, status=overrides['status'])
                bad.update(overrides, snapshot=None, restore=None)
                lane.save(bad)
                with self.assertRaisesRegex(lane.Unreadable, 'unresolved_lane_snapshot'):
                    lane.rollback_dependencies(self.rollback)


if __name__ == '__main__':
    unittest.main()
