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
                            ('ROOT_UID', os.getuid()), ('INSTALL_LANE_ENABLED', True)):
            p(patch.object(lane, name, value))
        p(patch.object(om_release, 'RECORD', self.root / 'release-update-status.json'))
        p(patch.object(om_release, 'transaction_lock', return_value=contextlib.nullcontext()))
        self.prune_rollbacks = p(patch.object(om_retention, 'prune_rollbacks', return_value={
            'removed': [], 'bytes_removed': 0, 'blocked': []}))
        p(patch.object(om_core, 'require_host'))
        p(patch.object(os, 'geteuid', return_value=0))
        self.handoff = p(patch.object(lane, '_resume_from_runner',
                                     side_effect=lambda record, **kwargs: lane.recover(record['transaction_id'], pathlib.Path(record['restore']['runner_path']))))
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
        self.host = p(patch.object(lane, '_host_report', return_value=report()))
        self.hermes = p(patch.object(lane, '_hermes_checks', return_value={
            'hermes': lane._check('pass', 'hermes_pass'), 'boundary': lane._check('pass', 'boundary_pass')}))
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
        if version == '2':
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

    def failed_checks(self):
        return {'integrity': lane._check('fail', 'source_failure'),
                'host': lane._check('pass', 'host_pass'), **self.hermes.return_value}

    def pass_checks(self):
        return {k: lane._check('pass', k + '_pass') for k in ('integrity', 'host', 'hermes', 'boundary')}

    def test_switch_off_apply_refuses_without_reading_or_locking(self):
        with patch.object(lane, 'INSTALL_LANE_ENABLED', False), patch.object(lane, 'load', return_value=None) as load:
            self.assertEqual(lane.accept('apply')['code'], 'lane_disabled')
        load.assert_called_once_with()
        om_release.transaction_lock.assert_not_called()
        self.assertFalse(lane.RECORD.exists())

    def test_switch_off_existing_apply_does_not_verify_capture_or_record(self):
        with patch.object(lane, 'INSTALL_LANE_ENABLED', False), \
                patch.object(lane, 'prepare') as prepare, patch.object(lane, 'bind') as bind, \
                patch.object(lane, 'identity') as verify, patch.object(lane, 'baseline') as baseline:
            with Harness(a_plan([SOURCE_CHANGE])) as harness, contextlib.redirect_stdout(io.StringIO()):
                om_release.apply('dev')
                self.assertEqual(json.loads(harness.record.read_text())['status'], 'complete')
        for mock in (prepare, bind, verify, baseline):
            mock.assert_not_called()
        self.assertFalse(lane.RECORD.exists())

    def test_enabled_prepare_hook_refuses_before_source_promotion(self):
        with patch.object(lane, 'identity', side_effect=UnreadableFixture()), \
                Harness(a_plan([SOURCE_CHANGE])) as harness, contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(lane.LaneHold, 'prior_snapshot_unverifiable'):
                om_release.apply('dev')
            harness.mocks['sync_source'].assert_not_called()
        self.assertEqual(lane.load()['status'], 'HOLD')

    def test_prepare_prior_unverifiable_and_no_baseline(self):
        (self.installed / 'bin/omctl').write_text('drift')
        with self.assertRaisesRegex(lane.LaneHold, 'prior_snapshot_unverifiable'):
            self.prepared()
        self.assertEqual(lane.load()['reason'], 'prior_snapshot_unverifiable')
        self.host.assert_not_called()

    def test_prepare_baseline_unreadable(self):
        self.host.return_value = {'schema_version': 2, 'checks': [None]}
        with self.assertRaisesRegex(lane.LaneHold, 'baseline_unreadable'):
            self.prepared()
        self.assertEqual(lane.load()['reason'], 'baseline_unreadable')
        self.assertEqual(lane.identity(self.installed)['version'], '1')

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

    def test_transaction_unknown_missing_malformed_incomplete_and_wrong_id(self):
        self.assertEqual(lane.accept('plan')['code'], 'transaction_unknown')
        lane.RECORD.write_text('{')
        lane.RECORD.chmod(0o600)
        self.assertEqual(lane.accept('apply')['code'], 'transaction_unknown')
        lane.RECORD.unlink()
        current = self.forward()
        for status, ident in (('running', self.tx.id), ('failed', self.tx.id), ('complete', '2' * 32)):
            lane.save(current)
            self.tx.status, self.tx.id = status, ident
            self.tx.save()
            self.assertEqual(lane.accept('apply')['code'], 'transaction_unknown')

    def test_identity_mismatch_version_commit_and_record_digest(self):
        self.forward()
        record = lane.load()
        for field in ('version', 'commit', 'release_sha256', 'manifest_sha256'):
            with self.subTest(field=field):
                altered = json.loads(json.dumps(record))
                altered['candidate'][field] = 'wrong'
                lane.save(altered)
                before = lane.RECORD.read_bytes()
                self.assertEqual(lane.accept('plan')['code'], 'identity_mismatch')
                self.assertEqual(lane.RECORD.read_bytes(), before)
                result = lane.accept('apply')
                self.assertEqual((result['status'], result['code']), ('HOLD', 'identity_mismatch'))
        self.exchange.assert_not_called()

    def test_transaction_to_version_must_match(self):
        self.forward()
        self.tx.to_version = 'other'
        self.tx.save()
        self.assertEqual(lane.accept('apply')['code'], 'identity_mismatch')

    def test_accept_prior_snapshot_missing_or_changed_is_hold(self):
        self.forward()
        (self.snapshot / 'VERSION').write_text('changed')
        self.assertEqual(lane.accept('apply')['code'], 'prior_snapshot_missing')
        self.exchange.assert_not_called()

    def test_complete_preexisting_failing_unit_is_not_new(self):
        self.host.return_value = report(units=['om-runtime-dispatch.service'])
        self.forward()
        before = lane.RECORD.read_bytes()
        self.assertEqual(lane.accept('plan')['recovery'], 'accept')
        self.assertEqual(lane.RECORD.read_bytes(), before)
        self.prune_rollbacks.assert_not_called()

        def prune(tx, installed, rollback):
            self.assertEqual(lane.load()['status'], 'COMPLETE')
            self.assertEqual((installed, rollback), (self.installed, self.rollback))
            return {'removed': [{'path': 'kit-removed'}], 'bytes_removed': 4096, 'blocked': []}

        self.prune_rollbacks.side_effect = prune
        result = lane.accept('apply')
        self.assertEqual(result['status'], 'COMPLETE')
        self.assertEqual(result['record']['baseline']['failing'], ['unit:om-runtime-dispatch.service'])
        self.exchange.assert_not_called()
        self.prune_rollbacks.assert_called_once()
        self.assertEqual(om_release.Transaction.load().rollback_retention['removed'], ['kit-removed'])

    def test_new_failing_unit_with_preexisting_failure_restores_prior(self):
        self.host.return_value = report(units=['om-runtime-dispatch.service'])
        self.forward()
        self.host.side_effect = [report(units=['om-runtime-dispatch.service', 'new.service']),
                                 report(units=['om-runtime-dispatch.service'])]
        result = lane.accept('apply')
        self.assertEqual(result['status'], 'FAILED_RESTORED')
        self.prune_rollbacks.assert_not_called()
        self.assertEqual(lane.identity(self.installed), result['record']['prior'])
        failed = pathlib.Path(result['record']['restore']['failed_path'])
        self.assertTrue(failed.is_dir())
        self.assertEqual(lane.identity(failed), result['record']['candidate'])
        self.assertTrue((self.bindir / 'omctl').is_symlink())

    def test_source_integrity_failure_is_definite_and_kept_for_diagnosis(self):
        self.forward()
        (self.installed / 'bin/omctl').write_text('damaged candidate')
        result = lane.accept('apply')
        self.assertEqual((result['status'], result['code']), ('FAILED', 'recovery_runner_unverified'))
        failed = pathlib.Path(result['record']['restore']['failed_path'])
        self.assertEqual((failed / 'bin/omctl').read_text(), 'damaged candidate')

    def test_every_acceptance_unknown_check_overrides_a_definite_failure(self):
        record = self.forward()
        for key in ('integrity', 'host', 'hermes', 'boundary'):
            with self.subTest(key=key):
                lane.save(record)
                checks = self.failed_checks()
                checks[key] = lane._check('unknown', 'unreadable')
                with patch.object(lane, 'acceptance', return_value=checks):
                    result = lane.accept('apply')
                self.assertEqual((result['status'], result['code']), ('HOLD', 'acceptance_unknown'))
        self.exchange.assert_not_called()

    def test_unreadable_integrity_and_baseline_are_unknown(self):
        record = self.forward()
        for outcome in (([], True), PermissionError('not readable')):
            with self.subTest(outcome=outcome):
                kwargs = {'side_effect': outcome} if isinstance(outcome, Exception) else {'return_value': outcome}
                with patch.object(om_kit, 'integrity', **kwargs):
                    self.assertEqual(lane.acceptance(record)['integrity']['status'], 'unknown')
        self.host.return_value = report(unknown=True)
        self.assertEqual(lane.acceptance(record)['host']['status'], 'unknown')
        record['baseline']['digest'] = 'bad'
        self.assertEqual(lane.acceptance(record)['host']['status'], 'unknown')

    def test_all_irreversible_effect_classes_hold_forward(self):
        record = self.forward()
        for cls in ('GENERATED_CONFIG', 'RUNTIME_POLICY', 'admin-migrate'):
            with self.subTest(cls=cls):
                lane.save(record)
                self.tx.changes = {cls: ['changed']} if cls != 'admin-migrate' else {}
                self.tx.phases = [{'name': 'admin-migrate', 'status': 'done'}] if cls == 'admin-migrate' else []
                self.tx.save()
                with patch.object(lane, 'acceptance', return_value=self.failed_checks()):
                    result = lane.accept('apply')
                self.assertEqual((result['status'], result['code']), ('HOLD', 'irreversible_effect:' + cls))
                self.assertEqual(lane.identity(self.installed), record['candidate'])
        self.exchange.assert_not_called()

    def test_staged_policy_even_without_change_list_is_irreversible(self):
        self.forward()
        self.tx.runtime_policy_staged = True
        self.tx.save()
        with patch.object(lane, 'acceptance', return_value=self.failed_checks()):
            self.assertEqual(lane.accept('apply')['code'], 'irreversible_effect:RUNTIME_POLICY')

    def test_restore_reaccept_failure_and_unknown_settle_failed_no_retry(self):
        for status in ('fail', 'unknown'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as folder:
                # A fresh independent fixture for each restore.
                with self.subfixture(pathlib.Path(folder)):
                    self.forward()
                    after = self.pass_checks()
                    after['hermes'] = lane._check(status, 'hermes_' + status)
                    with patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), after]) as check:
                        result = lane.accept('apply')
                        self.assertEqual((result['status'], result['code']), ('FAILED', 'restore_failed'))
                        self.assertEqual(lane.accept('apply')['code'], 'already_settled')
                        self.assertEqual(check.call_count, 2)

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

    def test_exchange_refusal_moves_nothing_and_alias_error_settles_failed(self):
        for step in ('exchange', 'aliases'):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as directory:
                with self.subfixture(pathlib.Path(directory)):
                    record = self.forward()
                    before_installed, before_snapshot = lane._inode(self.installed), lane._inode(self.snapshot)
                    target = patch.object(lane, '_exchange', side_effect=OSError(errno.ENOSYS, 'unavailable')) \
                        if step == 'exchange' else patch.object(lane, '_aliases', side_effect=OSError(errno.EIO, 'ignored'))
                    with target, patch.object(lane, 'acceptance', return_value=self.failed_checks()):
                        result = lane.accept('apply')
                    self.assertEqual((result['status'], result['code']),
                                     ('HOLD', 'atomic_exchange_unavailable') if step == 'exchange' else
                                     ('FAILED', 'restore_failed'))
                    if step == 'exchange':
                        self.assertEqual(lane._inode(self.installed), before_installed)
                        self.assertEqual(lane._inode(self.snapshot), before_snapshot)
                    self.assertIn(lane.identity(self.installed), (record['prior'], record['candidate']))
                    self.assertEqual(lane.accept('apply')['code'], 'already_settled')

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

    def test_restore_post_exchange_flush_error_settles_failed_not_unavailable(self):
        import om_install
        for which in ('installed', 'snapshot'):
            with self.subTest(which=which), tempfile.TemporaryDirectory() as directory:
                with self.subfixture(pathlib.Path(directory)):
                    journal_dir = self.root / 'journal'
                    journal_dir.mkdir()
                    with patch.object(lane, 'RECORD', journal_dir / 'release-lane.json'):
                        self.forward()
                        before_installed, before_snapshot = lane._inode(self.installed), lane._inode(self.snapshot)
                        fail_dir = self.installed.parent if which == 'installed' else self.snapshot.parent
                        swapped = False
                        injected = False
                        real_fsync = lane._fsync_dir

                        def wrap_exchange(left, right):
                            nonlocal swapped
                            self.actual_exchange(left, right)
                            swapped = True

                        def fail_post_swap_flush(path):
                            nonlocal injected
                            if swapped and pathlib.Path(path) == fail_dir:
                                injected = True
                                raise OSError(errno.EIO, 'flush failed')
                            return real_fsync(path)

                        self.handoff.reset_mock()
                        with patch.object(lane, '_exchange', side_effect=wrap_exchange), \
                             patch.object(om_install, 'fsync_directory', side_effect=OSError(errno.EIO, 'flush failed')), \
                             patch.object(lane, '_fsync_dir', side_effect=fail_post_swap_flush), \
                             patch.object(lane, 'acceptance', return_value=self.failed_checks()):
                            result = lane.accept('apply')
                        self.assertTrue(injected)
                        self.handoff.assert_not_called()
                        self.assertEqual((result['status'], result['code']), ('FAILED', 'restore_failed'))
                        self.assertEqual(lane._inode(self.installed), before_snapshot)
                        self.assertEqual(lane._inode(self.snapshot), before_installed)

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

    def test_settled_replay_all_outcomes_never_reads_checks_or_swaps(self):
        record = self.forward()
        for status in lane.SETTLED:
            record['status'], record['reason'] = status, 'saved_reason'
            lane.save(record)
            with patch.object(lane, 'acceptance') as check, patch.object(lane, 'restore') as restore:
                result = lane.accept('apply')
            self.assertEqual((result['status'], result['code'], result['reason']),
                             (status, 'already_settled', 'saved_reason'))
            check.assert_not_called()
            restore.assert_not_called()

    def test_lock_busy(self):
        om_release.transaction_lock.side_effect = BlockingIOError()
        self.assertEqual(lane.accept('apply')['code'], 'lock_busy')

    def test_private_bounded_record_has_no_probe_environment_or_exception_text(self):
        secret = 'sentinel-PRIVATE-ENVIRONMENT-value'
        with patch.dict(os.environ, {'LANE_TEST_ENV': secret}):
            self.host.return_value = report()
            self.host.return_value['checks'][0]['detail'] = secret * 10000
            self.forward()
            result = lane.accept('apply')
        raw = lane.RECORD.read_bytes()
        self.assertEqual(result['status'], 'COMPLETE')
        self.assertEqual(stat.S_IMODE(lane.RECORD.stat().st_mode), 0o600)
        self.assertLessEqual(len(raw), lane.MAX_RECORD_BYTES)
        self.assertNotIn(secret.encode(), raw)
        self.assertNotIn(b'LANE_TEST_ENV', raw)
        self.assertEqual(len(lane._check('unknown', 'x' * 10000)['detail']), lane.MAX_DETAIL)
        before = raw
        with self.assertRaises(lane.Unreadable):
            lane.save({**lane.load(), 'oversized': 'x' * lane.MAX_RECORD_BYTES})
        self.assertEqual(lane.RECORD.read_bytes(), before)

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

    def test_previous_record_archived_and_unsettled_never_overwritten(self):
        self.forward()
        before = lane.RECORD.read_bytes()
        with self.assertRaisesRegex(lane.LaneHold, 'previous_lane_unsettled'):
            self.prepared()
        self.assertEqual(lane.RECORD.read_bytes(), before)
        lane.accept('apply')
        settled = lane.RECORD.read_bytes()
        self.tx.id = '2' * 32
        self.prepared()
        archive = self.rollback / ('release-lane-' + '1' * 32 + '.json')
        self.assertEqual(archive.read_bytes(), settled)
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)

    def test_baseline_rejects_unreadable_shapes_and_preserves_unit_identities(self):
        self.host.return_value = report(units=['old.service'])
        self.assertEqual(lane.baseline()['failing'], ['unit:old.service'])
        bads = ({}, {'schema_version': 2, 'checks': []},
                {'schema_version': 2, 'checks': [{'id': 'failed-units', 'level': 'FAIL', 'detail': 'not units'}]},
                {'schema_version': 2, 'checks': [{'id': 'a', 'level': 'BROKEN'}]},
                {'schema_version': 2, 'checks': [{'id': '', 'level': 'PASS'}]})
        for value in bads:
            with self.subTest(value=value), self.assertRaises((lane.Unreadable, ValueError)):
                self.host.return_value = value
                lane.baseline()
        self.host.return_value = report(failures=['check:' + str(i) for i in range(lane.MAX_FAILURES + 1)])
        with self.assertRaisesRegex(lane.Unreadable, 'baseline_bound'):
            lane.baseline()

    def test_hermes_health_boundary_and_unknown_native_results(self):
        # Restore the real adapter while every native boundary remains mocked.
        method = self.actual_hermes
        with patch.object(om_hermes_update, 'pointer', return_value=self.root / 'hermes'), \
                patch.object(om_hermes_update, 'wait_healthy', return_value={'server': 'PASS'}) as wait, \
                patch.object(om_hermes_update, 'running', return_value={'state': 'inactive'}) as running, \
                patch.object(om_hermes, 'boundary_state', return_value=('PASS', 'ignored')) as boundary:
            self.assertTrue(all(c['status'] == 'pass' for c in method().values()))
            wait.side_effect = ValueError('unhealthy')
            self.assertEqual(method()['hermes']['status'], 'fail')
            running.return_value = {'state': 'unknown'}
            self.assertEqual(method()['hermes']['status'], 'unknown')
            wait.side_effect = PermissionError('not readable')
            self.assertEqual(method()['hermes']['status'], 'unknown')
            for level, expected in (('FAIL', 'fail'), ('NOT_TESTED', 'unknown')):
                boundary.return_value = level, 'ignored'
                self.assertEqual(method()['boundary']['status'], expected)
            boundary.side_effect = PermissionError('not readable')
            self.assertEqual(method()['boundary']['status'], 'unknown')

    actual_hermes = staticmethod(lane._hermes_checks)

    def test_commands_are_dev_only_and_handler_emits_saved_outcome(self):
        for action in ('plan', 'apply'):
            path = ('host', 'update', 'accept', 'plan') if action == 'plan' else ('host', 'update', 'accept')
            spec = registry.by_path(path)
            self.assertEqual(spec.roles, ('dev',))
            self.assertEqual(spec.handler, 'om_kit:host_update_accept')
            if action == 'apply':
                self.assertTrue(spec.apply)
                self.assertFalse(spec.mutating)
            with patch.object(lane, 'accept', return_value={'status': 'COMPLETE', 'code': 'already_settled',
                                                          'recovery': None}), patch.object(os, 'geteuid', return_value=0), \
                    contextlib.redirect_stdout(io.StringIO()) as stream:
                self.assertEqual(om_kit.host_update_accept(spec, ['--json'] + (['apply'] if action == 'apply' else []), None), 0)
            self.assertEqual(json.loads(stream.getvalue())['code'], 'already_settled')

    def test_registry_generic_apply_gate_and_explicit_plan(self):
        from omctl import cli
        from omctl.model import Refused
        parent = registry.by_path(('host', 'update', 'accept'))
        spec, rest = cli.resolve(['host', 'update', 'accept', '--json', 'apply'], 'dev')
        self.assertEqual(spec, parent)
        dispatched = MagicMock(return_value=0)
        with contextlib.redirect_stdout(io.StringIO()):
            cli._public_dispatch(parent, [], None, cli.PLAIN, dispatched)
        dispatched.assert_not_called()
        cli._public_dispatch(spec, rest, None, cli.PLAIN, dispatched)
        self.assertEqual(dispatched.call_args.args[1], ['--json', 'apply'])
        plan, rest = cli.resolve(['host', 'update', 'accept', 'plan', '--json'], 'dev')
        self.assertEqual(plan.path, ('host', 'update', 'accept', 'plan'))
        self.assertFalse(registry.operation(plan, rest)['mutates'])
        with patch.object(lane, 'accept') as accept, patch.object(os, 'geteuid', return_value=1000):
            with self.assertRaises(Refused):
                om_kit.host_update_accept(parent, ['apply'], None)
            with self.assertRaises(Refused):
                om_kit.host_update_accept(plan, ['apply'], None)
        accept.assert_not_called()

    def test_every_restore_step_interruption_reports_and_finishes_forward(self):
        targets = [('checkpoint:' + step, after) for step in ('exchange', 'handoff', 'aliases', 'reaccept')
                   for after in (False, True)]
        targets += [(name, after) for name in ('exchange', 'aliases', 'symlink', 'alias_replace', 'reaccept')
                    for after in (False, True)]
        for name, after in targets:
            with self.subTest(step=name, after=after), tempfile.TemporaryDirectory() as directory:
                with self.subfixture(pathlib.Path(directory)):
                    record = self.forward()
                    checks = [self.failed_checks(), self.pass_checks(), self.pass_checks()]
                    interrupted = [False]
                    original_checkpoint = lane._checkpoint
                    original_aliases = lane._aliases
                    original_symlink, original_replace = pathlib.Path.symlink_to, os.replace

                    def interrupt(function, *args, **kwargs):
                        if not interrupted[0] and not after:
                            interrupted[0] = True
                            raise Interrupted()
                        result = function(*args, **kwargs)
                        if not interrupted[0] and after:
                            interrupted[0] = True
                            raise Interrupted()
                        return result

                    def checkpoint(rec, step):
                        return interrupt(original_checkpoint, rec, step) if name == 'checkpoint:' + step else \
                            original_checkpoint(rec, step)

                    def exchange(left, right):
                        return interrupt(self.fake_exchange, left, right) if name == 'exchange' else self.fake_exchange(left, right)

                    def aliases(rec):
                        return interrupt(original_aliases, rec) if name == 'aliases' else original_aliases(rec)

                    def symlink(path, target, *args, **kwargs):
                        return interrupt(original_symlink, path, target, *args, **kwargs) if name == 'symlink' else \
                            original_symlink(path, target, *args, **kwargs)

                    def replace(src, dst):
                        return interrupt(original_replace, src, dst) if name == 'alias_replace' and pathlib.Path(dst) == \
                            self.bindir / 'omctl' else original_replace(src, dst)

                    def acceptance(rec):
                        value = checks.pop(0)
                        return interrupt(lambda: value) if name == 'reaccept' and rec['status'] == 'RESTORE' else value

                    with patch.object(lane, '_checkpoint', side_effect=checkpoint), \
                            patch.object(lane, '_exchange', side_effect=exchange), \
                            patch.object(lane, '_aliases', side_effect=aliases), \
                            patch.object(pathlib.Path, 'symlink_to', new=symlink), \
                            patch.object(os, 'replace', side_effect=replace), \
                            patch.object(lane, 'acceptance', side_effect=acceptance):
                        with self.assertRaises(Interrupted):
                            lane.accept('apply')
                    self.assertTrue(interrupted[0])
                    current = lane.identity(self.installed)
                    self.assertIn(current, (record['prior'], record['candidate']))
                    before = lane.RECORD.read_bytes()
                    planned = lane.accept('plan')
                    self.assertIn(planned['recovery'], ('restore_intent_recorded', 'restored_unaccepted'))
                    self.assertEqual(lane.RECORD.read_bytes(), before)
                    with patch.object(lane, 'acceptance', return_value=self.pass_checks()), patch.object(os, 'geteuid', return_value=0):
                        result = lane.recover(self.tx.id, self.snapshot) if planned['recovery'] == 'restored_unaccepted' else lane.accept('apply')
                    self.assertEqual(result['status'], 'FAILED_RESTORED')
                    self.assertEqual(lane.identity(self.installed), record['prior'])
                    self.assertTrue(pathlib.Path(result['record']['restore']['failed_path']).is_dir())

    def interrupt_after_exchange(self):
        self.forward()
        original = self.fake_exchange
        def exchanged(left, right):
            original(left, right)
            raise Interrupted()
        with patch.object(lane, '_exchange', side_effect=exchanged), \
                patch.object(lane, 'acceptance', return_value=self.failed_checks()):
            with self.assertRaises(Interrupted):
                lane.accept('apply')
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

    def test_recover_from_retained_script_when_prior_has_no_lane_and_switch_is_off(self):
        record = self.interrupt_after_exchange()
        self.assertFalse((self.installed / 'lib/om_release_lane.py').exists())
        script = self.snapshot / 'lib/om_release_lane.py'
        # Execute the actual retained script in the guarded process; every runtime
        # path and probe is patched before calling its CLI parser, without root.
        module = runpy.run_path(str(script), run_name='retained_lane_fixture')
        module['recover'].__globals__.update(
            INSTALLED=self.installed, ROLLBACK=self.rollback, BINDIR=self.bindir,
            RECORD=lane.RECORD, ROOT_UID=os.getuid(), INSTALL_LANE_ENABLED=False,
            _host_report=self.host, _hermes_checks=self.hermes)
        exchange = MagicMock()
        with patch.object(os, 'geteuid', return_value=0), \
                patch.dict(module['recover'].__globals__, {'_exchange': exchange}), patch.object(pathlib.Path, 'rename') as rename, \
                patch.object(om_install, 'sync_source') as install, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            code = module['main'](['recover', '--transaction', self.tx.id, '--json'])
        self.assertEqual(code, 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result['status'], 'FAILED_RESTORED')
        self.assertEqual(lane.identity(self.installed), record['prior'])
        self.assertEqual(lane.identity(self.snapshot), record['candidate'])
        self.assertIn(str(script), result['record']['restore']['recovery_command'])
        for mock in (exchange, rename, install):
            mock.assert_not_called()

    def test_recovery_runner_digest_is_bound_only_by_pre_exchange_journal(self):
        record = self.interrupt_after_exchange()
        self.assertEqual(record['restore']['runner_manifest_sha256'], record['candidate']['manifest_sha256'])
        record['restore']['runner_manifest_sha256'] = '0' * 64
        lane.save(record)
        with patch.object(os, 'geteuid', return_value=0), patch.object(lane, '_aliases') as aliases:
            result = lane.recover(self.tx.id, self.snapshot)
        self.assertEqual((result['status'], result['code']), ('FAILED', 'recovery_runner_unverified'))
        aliases.assert_not_called()
        self.assertEqual(lane.identity(self.installed), record['prior'])

    def test_recover_unreadable_original_transaction_refuses_without_effect(self):
        self.interrupt_after_exchange()
        om_release.RECORD.write_text('{')
        before = lane.RECORD.read_bytes()
        with patch.object(os, 'geteuid', return_value=0), patch.object(lane, '_aliases') as aliases:
            result = lane.recover(self.tx.id, self.snapshot)
        self.assertEqual(result['code'], 'transaction_unknown')
        self.assertEqual(lane.RECORD.read_bytes(), before)
        aliases.assert_not_called()

    def test_recovery_runner_modified_source_is_failed_readback_only(self):
        self.interrupt_after_exchange()
        (self.snapshot / 'lib/om_release_lane.py').write_text('damaged')
        with patch.object(os, 'geteuid', return_value=0):
            result = lane.recover(self.tx.id, self.snapshot)
            again = lane.recover(self.tx.id, self.snapshot)
        self.assertEqual((result['status'], result['code']), ('FAILED', 'recovery_runner_unverified'))
        self.assertEqual(again['code'], 'already_settled')

    def test_recover_cannot_start_restore_exchange_rename_or_install(self):
        record = self.forward()
        with patch.object(lane, 'restore', side_effect=Interrupted), \
                patch.object(lane, 'acceptance', return_value=self.failed_checks()):
            with self.assertRaises(Interrupted):
                lane.accept('apply')
        record = lane.load()
        for status in ('PREPARE', 'FORWARD', 'ACCEPT', 'RESTORE', *sorted(lane.SETTLED)):
            with self.subTest(status=status):
                record['status'] = status
                lane.save(record)
                before = lane.RECORD.read_bytes()
                with patch.object(os, 'geteuid', return_value=0), patch.object(lane, '_exchange') as exchange, \
                        patch.object(lane, 'restore') as restore, patch.object(pathlib.Path, 'rename') as rename, \
                        patch.object(om_install, 'sync_source') as install:
                    result = lane.recover(self.tx.id, self.snapshot)
                self.assertEqual(result['code'], 'already_settled' if status in lane.SETTLED else 'recovery_state_invalid')
                self.assertEqual(lane.RECORD.read_bytes(), before)
                for mock in (exchange, restore, rename, install):
                    mock.assert_not_called()

    def test_recover_removes_only_aliases_that_the_prior_does_not_provide(self):
        self.interrupt_after_exchange()
        alias = self.bindir / 'new-command'
        alias.symlink_to(self.installed / 'bin/new-command')
        untouched = self.bindir / 'unmanaged'
        untouched.write_text('leave alone')
        with patch.object(om_install, 'ALIASES', ('omctl', 'new-command')), \
                patch.object(os, 'geteuid', return_value=0):
            self.assertEqual(lane.recover(self.tx.id, self.snapshot)['status'], 'FAILED_RESTORED')
        self.assertFalse(alias.is_symlink())
        self.assertEqual(untouched.read_text(), 'leave alone')

    def test_disabled_prepare_refuses_without_observations(self):
        with patch.object(lane, 'INSTALL_LANE_ENABLED', False), patch.object(lane, 'identity') as identity:
            with self.assertRaisesRegex(lane.LaneHold, 'lane_disabled'):
                lane.prepare(self.tx)
        identity.assert_not_called()
        self.host.assert_not_called()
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

    def test_restore_failed_on_recovery_identity_loss(self):
        self.forward()
        with patch.object(lane, 'restore', side_effect=Interrupted), \
                patch.object(lane, 'acceptance', return_value=self.failed_checks()):
            with self.assertRaises(Interrupted):
                lane.accept('apply')
        (self.snapshot / 'VERSION').write_text('corrupt prior')
        self.assertEqual(lane.accept('plan')['code'], 'restore_failed')
        result = lane.accept('apply')
        self.assertEqual((result['status'], result['code']), ('FAILED', 'restore_failed'))
        self.exchange.assert_not_called()

    def test_journal_and_directory_durability_interruptions(self):
        windows = [(stage, after) for stage in ('intent', 'aliases', 'reaccept', 'settled') for after in (False, True)]
        windows += [('sync_installed', True), ('sync_snapshot', True), ('sync_alias', True)]
        for stage, after in windows:
            with self.subTest(stage=stage, after=after), tempfile.TemporaryDirectory() as folder:
                with self.subfixture(pathlib.Path(folder)):
                    record = self.forward()
                    original_save, original_sync = lane.save, lane._fsync_dir
                    hit = [False]
                    def save(rec):
                        label = 'settled' if rec['status'] == 'FAILED_RESTORED' else \
                            'intent' if rec['status'] == 'RESTORE' and rec['restore']['step'] == 'exchange' else \
                            rec['restore']['step'] if rec['status'] == 'RESTORE' else ''
                        interrupt = label == stage and not hit[0]
                        if interrupt and not after:
                            hit[0] = True
                            raise Interrupted()
                        original_save(rec)
                        if interrupt and after:
                            hit[0] = True
                            raise Interrupted()
                    def sync(path):
                        label = 'sync_installed' if path == self.installed.parent else \
                            'sync_snapshot' if path == self.rollback else 'sync_alias' if path == self.bindir else ''
                        if label == stage and not hit[0] and lane._inode(self.installed) != lane._inode(self.snapshot) \
                                and lane.claimed_identity(self.installed) == record['prior']:
                            original_sync(path)
                            hit[0] = True
                            raise Interrupted()
                        return original_sync(path)
                    with patch.object(lane, 'save', side_effect=save), patch.object(lane, '_fsync_dir', side_effect=sync), \
                            patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()]):
                        with self.assertRaises(Interrupted):
                            lane.accept('apply')
                    self.assertTrue(hit[0])
                    self.assertIn(lane.identity(self.installed), (record['prior'], record['candidate']))
                    planned = lane.accept('plan')
                    with patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()] \
                                      if planned['recovery'] == 'accept' else [self.pass_checks()]), \
                            patch.object(os, 'geteuid', return_value=0):
                        result = lane.recover(self.tx.id, self.snapshot) if planned['recovery'] == 'restored_unaccepted' \
                            else lane.accept('apply')
                    self.assertEqual(result['status'], 'FAILED_RESTORED')
                    self.assertEqual(lane.identity(self.installed), record['prior'])

    def test_unreadable_shapes_are_holds_instead_of_exceptions(self):
        for raw in ('[]', 'null', '42'):
            with self.subTest(raw=raw):
                release = self.installed / om_core.RELEASE_FILE
                before = release.read_text()
                release.write_text(raw)
                with self.assertRaises(lane.Unreadable):
                    lane.claimed_identity(self.installed)
                release.write_text(before)
        for value in ([], {'schema_version': 2, 'checks': [None]}):
            self.host.return_value = value
            with self.assertRaises(lane.Unreadable):
                lane.baseline()

    def test_root_coverage_gaps_are_recorded_and_only_new_gaps_are_unknown(self):
        root_report = report()
        root_report['checks'] += [{'id': name, 'level': 'NOT_TESTED', 'detail': 'root coverage gap'}
                                 for name in ('standalone-agent-boundary', 'auth:optional', 'orca-owner-runtime')]
        self.host.return_value = root_report
        record = self.forward()
        self.assertEqual(record['baseline']['coverage'], ['auth:optional', 'orca-owner-runtime', 'standalone-agent-boundary'])
        self.assertEqual(lane.acceptance(record)['host']['status'], 'pass')
        for name in ('service:healthy', 'new-row'):
            with self.subTest(name=name):
                changed = json.loads(json.dumps(root_report))
                changed['checks'] = [r for r in changed['checks'] if r['id'] != name]
                changed['checks'].append({'id': name, 'level': 'NOT_TESTED'})
                self.host.return_value = changed
                self.assertEqual(lane.acceptance(record)['host']['status'], 'unknown')

    def test_nonblocking_host_patterns_are_closed_and_results_retained(self):
        self.assertEqual(lane.NONBLOCKING_HOST_CHECKS, ('https-egress', 'preview:*', 'edge:*'))
        record = self.forward()
        self.host.return_value = {'schema_version': 2, 'checks': [
            {'id': 'https-egress', 'level': 'WARN'}, {'id': 'preview:expiry', 'level': 'WARN'},
            {'id': 'edge:route', 'level': 'NOT_TESTED'}, {'id': 'service:healthy', 'level': 'PASS'}]}
        result = lane.accept('apply')
        self.assertEqual(result['status'], 'COMPLETE')
        self.assertEqual(result['record']['checks']['host']['excluded'],
                         {'https-egress': 'WARN', 'preview:expiry': 'WARN', 'edge:route': 'NOT_TESTED'})
        self.host.return_value['checks'].append({'id': 'local-warning', 'level': 'WARN'})
        self.assertEqual(lane.acceptance(record)['host']['status'], 'unknown')

    def test_failed_interrupted_and_unreadable_transactions_settle_pre_restore(self):
        for phase in ('PREPARE', 'FORWARD', 'ACCEPT'):
            for status in ('failed', 'running', 'unreadable'):
                with self.subTest(phase=phase, status=status), tempfile.TemporaryDirectory() as directory:
                    with self.subfixture(pathlib.Path(directory)):
                        record = self.forward();record['status'] = phase;lane.save(record)
                        self.tx.status = status
                        self.tx.save()
                        if status == 'unreadable':
                            om_release.RECORD.write_text('{')
                        before = lane.RECORD.read_bytes()
                        self.assertEqual(lane.accept('plan')['code'], 'transaction_unknown')
                        self.assertEqual(lane.RECORD.read_bytes(), before)
                        result = lane.accept('apply')
                        self.assertEqual((result['status'], result['code']), ('HOLD', 'transaction_unknown'))
                        next_tx = om_release.Transaction('2' * 32, 'dev', 'now')
                        lane.prepare(next_tx)
                        self.assertEqual(lane.load()['transaction_id'], next_tx.id)
        self.tx.status = 'complete'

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

    def test_real_migration_report_controls_restore_with_forward_unit_restarts(self):
        import om_admin
        import om_admin_setup
        import om_secrets
        import om_telegram_relay
        real_migrate = om_admin_setup.migrate
        units = sorted([om_release.RELAY_UNIT, om_release.CERT_WINDOW_GUARD])
        for case in ('no-op', 'change', 'warning'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory, \
                    self.subfixture(pathlib.Path(directory)):
                self.exchange.reset_mock()
                store = self.temporary_admin_store()
                if case == 'change':
                    store.update_state(lambda state: state.update(activation=None))
                relay_root = self.root / 'relay'
                relay_root.mkdir()
                if case == 'warning':
                    # A real step fails before removing its retired record; migrate returns warning:.
                    (relay_root / 'cards.json').mkdir()
                paths = (store.state_path, store.pub / 'status.json')
                before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths]
                plan = a_plan([SOURCE_CHANGE])
                plan.from_version, plan.to_version, plan.source_sha = '1', '2', 'b' * 40
                def promote(*args, **kwargs):
                    self.snapshot = self.rollback / 'kit-456'
                    self.installed.rename(self.snapshot)
                    self.kit(self.installed, '2', 'b')
                    relay_source = harness.relay_kit / 'lib/om_telegram_relay.py'
                    relay_source.write_bytes(relay_source.read_bytes() + b'\n# promoted relay source\n')
                def temporary_catalog(path, **kwargs):
                    self.assertTrue(path.is_relative_to(self.root))
                    return json.loads(path.read_text())
                def guard(*args, effect=None, **kwargs):
                    effect.update(known=True, changed=False, change_count=0,
                                  restarted_units=[om_release.CERT_WINDOW_GUARD])
                    return 'done', 'synthetic certificate guard restart'
                def restart(argv, **kwargs):
                    self.assertEqual(lane.identity(self.installed), lane.load()['prior'])
                    return lane.subprocess.CompletedProcess(argv, 0)
                with Harness(plan, relay=RELAY_RUNNING) as harness, \
                        patch.object(om_admin_setup, 'migrate', new=real_migrate), \
                        patch.object(om_admin_setup, 'store', return_value=store), \
                        patch.object(om_core, 'config', return_value={'repos': {}}), \
                        patch.object(om_admin, 'POLICY', self.root / 'absent-policy.json'), \
                        patch.object(om_hermes_paths, 'SETTINGS', self.root / 'absent-hermes.json'), \
                        patch.object(om_telegram_relay, 'STATE', relay_root), \
                        patch.object(om_secrets, 'CONFIG', self.root / 'absent-catalog.json'), \
                        patch.object(om_secrets, 'BOOTSTRAP', self.root / 'absent-bootstrap.json'), \
                        patch.object(om_secrets, 'protected_json', side_effect=temporary_catalog), \
                        patch.object(om_admin_setup, 'ADMIN_UNIT_DIR', self.root / 'units'), \
                        patch.object(om_admin_setup, 'admin_systemctl') as systemctl:
                    self.no_op_reports(harness)
                    harness.start_relay()
                    harness.mocks['guard_migrate'].side_effect = guard
                    harness.mocks['sync_source'].side_effect = promote
                    self.assertEqual(om_release.apply('dev'), 0)
                    tx = om_release.Transaction.load()
                    phase = next(p for p in tx.phases if p['name'] == 'admin-migrate')
                    self.assertEqual(tx.relay['state'], 'restarted')
                    self.assertEqual(phase['effect']['restarted_units'], [om_release.CERT_WINDOW_GUARD])
                    self.assertEqual((phase['effect']['known'], phase['effect']['changed']),
                                     (case != 'warning', case != 'no-op'))
                    if case == 'change':
                        self.assertIn('store activation key removed', phase['detail'])
                    elif case == 'warning':
                        self.assertEqual(phase['status'], 'warning')
                        self.assertIn('relay cards: IsADirectoryError', phase['detail'])
                    else:
                        self.assertIn('already current', phase['detail'])
                    if case != 'change':
                        self.assertEqual([(p.read_bytes(), p.stat().st_mtime_ns) for p in paths], before)
                    with patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()]) as checks, \
                            patch.object(lane.subprocess, 'run', side_effect=restart) as run:
                        result = lane.accept('apply')
                    if case == 'no-op':
                        self.assertEqual(result['status'], 'FAILED_RESTORED')
                        self.assertEqual(result['record']['restore']['unit_progress'], dict.fromkeys(units, 'done'))
                        self.assertEqual([call.args[0] for call in run.call_args_list],
                                         [['systemctl', 'restart', unit] for unit in units])
                        self.assertEqual(checks.call_count, 2)
                        self.exchange.assert_called_once_with(self.installed, self.snapshot)
                        self.assertEqual(lane.identity(self.installed), result['record']['prior'])
                        self.assertEqual(lane.identity(self.snapshot), result['record']['candidate'])
                    else:
                        self.assertEqual((result['status'], result['code']), ('HOLD', 'irreversible_effect:admin-migrate'))
                        self.assertEqual(checks.call_count, 1)
                        self.assertEqual(lane.identity(self.installed), result['record']['candidate'])
                        self.exchange.assert_not_called()
                        run.assert_not_called()
                    systemctl.assert_not_called()

    def test_skipped_identity_only_and_resumed_forward_remain_usable(self):
        for mode in ('skipped', 'identity-only', 'resumed'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                with self.subfixture(pathlib.Path(directory)):
                    plan = a_plan([]);plan.from_version = plan.to_version = '1';plan.source_sha = 'a' * 40
                    if mode == 'resumed':plan.resume_of = 'earlier'
                    with Harness(plan) as harness, contextlib.redirect_stdout(io.StringIO()):
                        self.no_op_reports(harness)
                        def promote_identity(*args, **kwargs):
                            if mode != 'identity-only':
                                return False
                            staged = self.root / 'identity-stage'
                            staged.mkdir()
                            for path in self.installed.rglob('*'):
                                target = staged / path.relative_to(self.installed)
                                if path.is_dir():
                                    target.mkdir()
                                elif path.name not in ('VERSION', om_core.RELEASE_FILE, om_core.MANIFEST_FILE):
                                    os.link(path, target)
                            for name in ('VERSION', om_core.RELEASE_FILE):
                                (staged / name).write_bytes((self.installed / name).read_bytes())
                            manifest = {str(p.relative_to(staged)): lane.digest(p.read_bytes())
                                        for p in staged.rglob('*') if p.is_file()}
                            (staged / om_core.MANIFEST_FILE).write_text(json.dumps(manifest))
                            self.snapshot = self.rollback / 'kit-789'
                            self.installed.rename(self.snapshot)
                            staged.rename(self.installed)
                            self.assertEqual(lane._inode(self.installed / 'bin/omctl'),
                                             lane._inode(self.snapshot / 'bin/omctl'))
                            for name in ('VERSION', om_core.RELEASE_FILE, om_core.MANIFEST_FILE):
                                self.assertNotEqual(lane._inode(self.installed / name), lane._inode(self.snapshot / name))
                            return True
                        harness.mocks['sync_release_identity'].side_effect = promote_identity
                        om_release.apply('dev')
                        tx = om_release.Transaction.load()
                        self.assertEqual(tx.status, 'complete')
                        phase = next(p for p in tx.phases if p['name'] == 'admin-migrate')
                        self.assertEqual(phase['effect']['changed'], False)
                        record = lane.load()
                        if mode == 'identity-only':
                            self.assertEqual(record['snapshot'], str(self.snapshot))
                            self.assertTrue(record['restorable'])
                            self.assertEqual(lane.identity(self.snapshot), record['prior'])
                        else:
                            self.assertIsNone(record['snapshot'])
                            self.assertFalse(record['restorable'])
                            self.assertEqual(record['reason'], 'no_retained_prior')
                        self.exchange.reset_mock()
                        with patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()]):
                            result = lane.accept('apply')
                            self.assertEqual(lane.acceptance.call_count, 2 if mode == 'identity-only' else 1)
                        if mode == 'identity-only':
                            self.assertEqual(result['status'], 'FAILED_RESTORED')
                            self.exchange.assert_called_once_with(self.installed, self.snapshot)
                        else:
                            self.assertEqual((result['status'], result['code']), ('HOLD', 'no_retained_prior'))
                            self.exchange.assert_not_called()

    def test_recover_observation_errors_never_settle_the_record(self):
        record = self.forward()
        with patch.object(lane, 'restore', side_effect=Interrupted), patch.object(lane, 'acceptance', return_value=self.failed_checks()):
            with self.assertRaises(Interrupted):lane.accept('apply')
        before = lane.RECORD.read_bytes()
        with patch.object(lane, 'recovery_step', side_effect=OSError('temporary read failure')):
            self.assertEqual(lane.recover(self.tx.id, self.snapshot)['code'], 'recovery_state_unreadable')
        self.assertEqual(lane.RECORD.read_bytes(), before)
        self.fake_exchange(self.installed, self.snapshot)
        step = lane.recovery_step
        with patch.object(lane, 'recovery_step', side_effect=[step(lane.load()), OSError('transient')]):
            self.assertEqual(lane.recover(self.tx.id, self.snapshot)['code'], 'recovery_state_unreadable')
        self.assertEqual(lane.RECORD.read_bytes(), before)
        self.assertEqual(lane.recover(self.tx.id, self.snapshot)['status'], 'FAILED_RESTORED')

    def test_unreadable_runner_is_retryable_and_not_a_digest_mismatch(self):
        self.interrupt_after_exchange();before = lane.RECORD.read_bytes()
        actual = pathlib.Path.read_bytes
        def read(path):
            if path == self.snapshot / lane.MANIFEST_FILE:raise OSError('temporary')
            return actual(path)
        with patch.object(pathlib.Path, 'read_bytes', new=read):
            self.assertEqual(lane.recover(self.tx.id, self.snapshot)['code'], 'recovery_runner_unreadable')
        self.assertEqual(lane.RECORD.read_bytes(), before)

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
    actual_resume = staticmethod(lane._resume_from_runner)

    def test_unreadable_restart_inventory_holds_instead_of_exchanging(self):
        self.forward();self.tx.relay = {'state': 'restarted'};self.tx.save()
        with patch.object(lane, '_kit_backed_units', side_effect=ValueError('inventory unreadable')), \
                patch.object(lane, 'acceptance', return_value=self.failed_checks()):
            result = lane.accept('apply')
        self.assertEqual((result['status'], result['code']), ('HOLD', 'irreversible_effect:units'))
        self.exchange.assert_not_called()

    def test_plan_requires_root_before_lock_or_record_read(self):
        with patch.object(os, 'geteuid', return_value=1000), patch.object(lane, 'load') as load:
            self.assertEqual(lane.accept('plan')['code'], 'record_requires_root')
        load.assert_not_called();om_release.transaction_lock.assert_not_called()

    def test_every_probe_exception_is_unknown_and_base_exceptions_escape(self):
        import subprocess
        record = self.forward()
        for error in (RuntimeError('unexpected'), AttributeError('shape'), subprocess.TimeoutExpired('probe', 1)):
            with patch.object(lane, '_host_report', side_effect=error):
                self.assertEqual(lane.acceptance(record)['host']['status'], 'unknown')
            with patch.object(om_kit, 'integrity', side_effect=error):
                self.assertEqual(lane.acceptance(record)['integrity']['status'], 'unknown')
            with patch.object(lane, 'acceptance', side_effect=error):
                self.assertTrue(all(r['status'] == 'unknown' for r in lane._run_acceptance(record).values()))
        with patch.object(lane, 'acceptance', side_effect=Interrupted):
            with self.assertRaises(Interrupted):lane._run_acceptance(record)

    def test_value_error_lock_busy(self):
        om_release.transaction_lock.side_effect = ValueError('Another operation holds the management lock')
        self.assertEqual(lane.accept('plan')['code'], 'lock_busy')

    def test_main_argv_bootstraps_retained_library_before_root_refusal(self):
        self.forward();script = self.installed / 'lib/om_release_lane.py'
        with patch.object(sys, 'argv', [str(script), 'recover', '--transaction', self.tx.id, '--json']), \
                patch.object(sys, 'path', list(sys.path)), patch.object(os, 'geteuid', return_value=1000), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(SystemExit) as ended:runpy.run_path(str(script), run_name='__main__')
            self.assertEqual(ended.exception.code, 1)
            self.assertEqual(sys.path[0], str(script.parent))
        self.assertEqual(json.loads(output.getvalue())['code'], 'recovery_root_required')

    def test_recovery_handoff_replaces_process_after_releasing_lock(self):
        self.forward();held = [False]
        @contextlib.contextmanager
        def lock(role):
            held[0] = True
            try:yield
            finally:held[0] = False
        marker = object()
        def handoff(record, *, json_output=False):
            self.assertFalse(held[0])
            self.assertEqual(record['restore']['runner_path'], str(self.snapshot))
            return marker
        with patch.object(om_release, 'transaction_lock', new=lock), \
                patch.object(lane, '_resume_from_runner', side_effect=handoff), \
                patch.object(lane, 'acceptance', return_value=self.failed_checks()) as check, \
                patch.object(lane, '_aliases') as aliases:
            self.assertIs(lane.accept('apply'), marker)
        self.assertEqual(check.call_count, 1)
        aliases.assert_not_called()
        with patch.object(os, 'execv', side_effect=Interrupted) as execute:
            with self.assertRaises(Interrupted):self.actual_resume(lane.load())
        argv = execute.call_args.args[1]
        self.assertEqual(argv, [sys.executable, '-I', str(self.snapshot / 'lib/om_release_lane.py'), 'recover', '--transaction', self.tx.id])

    def test_text_plan_prints_recorded_recovery_command(self):
        spec = registry.by_path(('host', 'update', 'accept', 'plan'))
        result = {'status': 'RESTORE', 'code': '', 'recovery': 'restored_unaccepted', 'recovery_command': 'sudo python3 -I /recorded/runner recover'}
        with patch.object(lane, 'accept', return_value=result), contextlib.redirect_stdout(io.StringIO()) as output:
            om_kit.host_update_accept(spec, [], None)
        self.assertIn(result['recovery_command'], output.getvalue())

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

    def test_accept_restore_observation_errors_before_and_after_exchange_are_retryable(self):
        for exchanged in (False, True):
            for observation in (1, 2):
                for error in (OSError(errno.EIO, 'temporary'), RuntimeError('temporary'), KeyError('temporary')):
                    with self.subTest(exchanged=exchanged, observation=observation, error=type(error).__name__), \
                            tempfile.TemporaryDirectory() as directory, self.subfixture(pathlib.Path(directory)):
                        self.forward()
                        with patch.object(lane, 'restore', side_effect=Interrupted), \
                                patch.object(lane, 'acceptance', return_value=self.failed_checks()):
                            with self.assertRaises(Interrupted):
                                lane.accept('apply')
                        if exchanged:
                            self.fake_exchange(self.installed, self.snapshot)
                        before = lane.RECORD.read_bytes()
                        step = lane.recovery_step
                        effects = [error] if observation == 1 else [step(lane.load()), error]
                        with patch.object(lane, 'recovery_step', side_effect=effects):
                            result = lane.accept('apply')
                        self.assertEqual((result['status'], result['code']), ('RESTORE', 'restore_state_unreadable'))
                        self.assertEqual(lane.RECORD.read_bytes(), before)
                        self.exchange.assert_not_called()
                        with patch.object(lane, 'acceptance', return_value=self.pass_checks()):
                            result = lane.accept('apply')
                        self.assertEqual(result['status'], 'FAILED_RESTORED')
                        self.assertEqual(lane.identity(self.installed), result['record']['prior'])
                        self.assertEqual(self.exchange.call_count, 0 if exchanged else 1)
                        self.exchange.reset_mock()

    def test_restore_direct_observation_refusal_writes_nothing_but_definite_invalid_state_fails(self):
        self.forward()
        with patch.object(lane, 'restore', side_effect=Interrupted), \
                patch.object(lane, 'acceptance', return_value=self.failed_checks()):
            with self.assertRaises(Interrupted):
                lane.accept('apply')
        record = lane.load()
        before = lane.RECORD.read_bytes()
        with patch.object(lane, 'recovery_step', side_effect=PermissionError('temporary')):
            self.assertEqual(lane.restore(record)['code'], 'restore_state_unreadable')
        self.assertEqual(lane.RECORD.read_bytes(), before)
        with patch.object(lane, 'recovery_step', side_effect=lane.Unreadable('recovery_identity')):
            self.assertEqual(lane.restore(record)['status'], 'FAILED')
        self.exchange.assert_not_called()

    def test_restore_refuses_pre_docker_free_snapshot_from_existing_restore_intent(self):
        self.forward(legacy_prior=True)
        with patch.object(lane, 'restore', side_effect=Interrupted), \
                patch.object(lane, 'acceptance', return_value=self.failed_checks()):
            with self.assertRaises(Interrupted):
                lane.accept('apply')
        installed_before = lane.identity(self.installed)
        retained_before = lane.identity(self.snapshot)

        with patch.object(lane, 'INSTALL_LANE_ENABLED', False):
            result = lane.accept('apply')

        self.assertEqual(result['status'], 'HOLD')
        self.assertEqual(lane.load()['reason'], 'restore_kit_incompatible')
        self.assertEqual(lane.identity(self.installed), installed_before)
        self.assertEqual(lane.identity(self.snapshot), retained_before)
        self.exchange.assert_not_called()
        self.handoff.assert_not_called()

    def test_baseline_gap_then_failure_is_unknown_and_never_exchanges(self):
        for name in ('standalone-agent-boundary', 'failed-units'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory, \
                    self.subfixture(pathlib.Path(directory)):
                self.host.return_value = report()
                self.host.return_value['checks'].append({'id': name, 'level': 'NOT_TESTED'})
                record = self.forward()
                self.assertIn(name, record['baseline']['coverage'])
                self.host.return_value = report(units=['new.service']) if name == 'failed-units' else report(failures=[name])
                result = lane.accept('apply')
                self.assertEqual((result['status'], result['code']), ('HOLD', 'acceptance_unknown'))
                self.assertEqual(result['record']['checks']['host']['status'], 'unknown')
                self.assertEqual(lane.identity(self.installed), record['candidate'])
                self.exchange.assert_not_called()

    def test_missing_baseline_row_after_install_is_unknown(self):
        for level in ('PASS', 'INFO', 'NOT_TESTED', 'FAIL'):
            with self.subTest(level=level), tempfile.TemporaryDirectory() as directory, \
                    self.subfixture(pathlib.Path(directory)):
                self.host.return_value = report()
                row = {'id': 'failed-units', 'level': level}
                if level == 'FAIL':
                    row['detail'] = 'old.service loaded failed failed old failure'
                self.host.return_value['checks'].append(row)
                record = self.forward()
                self.assertIn('failed-units', record['baseline']['observed'])
                self.host.return_value = report()
                result = lane.accept('apply')
                self.assertEqual((result['status'], result['code']), ('HOLD', 'acceptance_unknown'))
                self.exchange.assert_not_called()

    def test_pass_preview_rows_are_counted_without_consuming_excluded_bound(self):
        self.host.return_value = report()
        self.host.return_value['checks'] += [{'id': 'preview:' + str(i), 'level': 'PASS'} for i in range(33)]
        record = self.forward()
        self.assertEqual(record['baseline']['excluded'], {})
        self.assertEqual(record['baseline']['excluded_pass_count'], 33)
        result = lane.accept('apply')
        self.assertEqual(result['status'], 'COMPLETE')
        self.assertEqual(result['record']['checks']['host']['excluded_pass_count'], 33)
        self.host.return_value['checks'] += [{'id': 'edge:' + str(i), 'level': 'WARN'} for i in range(32)]
        self.assertEqual(len(lane.baseline()['excluded']), 32)
        self.host.return_value['checks'].append({'id': 'edge:overflow', 'level': 'WARN'})
        with self.assertRaisesRegex(lane.Unreadable, 'baseline_bound'):
            lane.baseline()

    def test_hermes_known_failed_is_definite_but_other_exceptions_remain_unknown(self):
        with patch.object(om_hermes_update, 'pointer', return_value=self.root / 'hermes'), \
                patch.object(om_hermes_update, 'wait_healthy', side_effect=ValueError('unhealthy')) as wait, \
                patch.object(om_hermes_update, 'running', return_value={'state': 'failed'}) as running, \
                patch.object(om_hermes, 'boundary_state', return_value=('PASS', 'ignored')):
            self.assertEqual(self.actual_hermes()['hermes']['status'], 'fail')
            for error in (OSError('temporary'), RuntimeError('temporary'), AttributeError('shape')):
                wait.side_effect = error
                self.assertEqual(self.actual_hermes()['hermes']['status'], 'unknown')
            wait.side_effect = ValueError('unhealthy')
            running.side_effect = PermissionError('temporary')
            self.assertEqual(self.actual_hermes()['hermes']['status'], 'unknown')

    def test_unreadable_hermes_target_does_not_turn_probe_error_into_restore(self):
        with patch.object(om_hermes_update, 'pointer', side_effect=ValueError('target unreadable')), \
                patch.object(om_hermes_update, 'running', return_value={'state': 'inactive'}) as running, \
                patch.object(om_hermes, 'boundary_state', return_value=('PASS', 'ignored')):
            self.assertEqual(self.actual_hermes()['hermes']['status'], 'unknown')
            running.assert_not_called()

    def test_retained_runner_handoff_forwards_json_mode_after_unlock(self):
        self.forward()
        spec = registry.by_path(('host', 'update', 'accept'))
        for json_output in (False, True):
            result = lane._result(lane.load(), recovery='restored_unaccepted')
            marker = lane._result({**lane.load(), 'status': 'FAILED_RESTORED'})
            with self.subTest(json_output=json_output), \
                    patch.object(lane, '_accept_locked', return_value=result), \
                    patch.object(lane, '_resume_from_runner', return_value=marker) as resume, \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                code = om_kit.host_update_accept(spec, ['apply'] + (['--json'] if json_output else []), None)
                self.assertEqual(code, 1)
                if json_output:
                    resume.assert_called_once_with(result['record'], json_output=True)
                    self.assertEqual(json.loads(output.getvalue())['status'], 'FAILED_RESTORED')
                else:
                    resume.assert_called_once_with(result['record'], json_output=False)
                    self.assertEqual(output.getvalue(), 'FAILED_RESTORED\n')

    def test_retained_runner_text_json_and_exit_codes_match_accept(self):
        for status in ('COMPLETE', 'FAILED_RESTORED', 'FAILED', 'HOLD', 'RESTORE'):
            for json_output in (False, True):
                with self.subTest(status=status, json_output=json_output), \
                        patch.object(lane, 'recover', return_value=lane._result({'status': status})) as recover, \
                        contextlib.redirect_stdout(io.StringIO()) as output:
                    args = ['recover', '--transaction', self.tx.id] + (['--json'] if json_output else [])
                    self.assertEqual(lane.main(args), 0 if status == 'COMPLETE' else 1)
                    recover.assert_called_once_with(self.tx.id)
                    if json_output:
                        self.assertEqual(json.loads(output.getvalue())['status'], status)
                    else:
                        self.assertEqual(output.getvalue(), status + '\n')
        record = self.interrupt_after_exchange()
        with patch.object(os, 'execv', side_effect=Interrupted) as execute:
            with self.assertRaises(Interrupted):
                self.actual_resume(record, json_output=True)
        self.assertEqual(execute.call_args.args[1][-1], '--json')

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
                with patch.object(lane, 'acceptance', return_value=self.failed_checks()):
                    result = lane.accept('apply')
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


    def test_archived_root_check_id_level_shape_prepares_with_repeated_ids(self):
        # Only ids and levels from the 95-row root report: no paths or details.
        rows = [
            ('identity', 'PASS'),
            ('lts-kernel', 'PASS'),
            ('efi-loader-installed', 'PASS'),
            ('mount:/', 'PASS'),
            ('space:/', 'PASS'),
            ('inodes:/', 'PASS'),
            ('mount:/boot', 'PASS'),
            ('space:/boot', 'PASS'),
            ('inodes:/boot', 'PASS'),
            ('mount:/home', 'PASS'),
            ('space:/home', 'PASS'),
            ('inodes:/home', 'PASS'),
            ('guest-swap', 'PASS'),
            ('memory', 'PASS'),
            ('cpu-allocation', 'PASS'),
            ('ram-allocation', 'PASS'),
            ('pressure:cpu', 'INFO'),
            ('pressure:memory', 'INFO'),
            ('pressure:io', 'INFO'),
            ('service:NetworkManager', 'PASS'),
            ('service:vmtoolsd', 'PASS'),
            ('service:sshd', 'PASS'),
            ('service:tailscaled', 'PASS'),
            ('service:orca-serve', 'PASS'),
            ('service:om-preview-local-expire.timer', 'PASS'),
            ('service:om-project-audit.timer', 'PASS'),
            ('service:fstrim.timer', 'PASS'),
            ('failed-units', 'PASS'),
            ('clock-synchronized', 'PASS'),
            ('tailscale-ip', 'PASS'),
            ('tailscale-state', 'PASS'),
            ('tailscale-health', 'INFO'),
            ('tailscale-role', 'PASS'),
            ('tailscale-udp-listener', 'PASS'),
            ('tailscale-direct-ingress', 'PASS'),
            ('tailscale-wan-ingress', 'INFO'),
            ('sshd-policy', 'PASS'),
            ('firewall', 'PASS'),
            ('firewall-loader', 'PASS'),
            ('dns-default', 'PASS'),
            ('orca-isolation', 'PASS'),
            ('orca-isolation-scope', 'INFO'),
            ('standalone-agent-boundary', 'PASS'),
            ('hermes-service', 'PASS'),
            ('hermes-release', 'PASS'),
            ('hermes-boundary', 'PASS'),
            ('hermes-managed-config', 'PASS'),
            ('hermes-listeners', 'PASS'),
            ('hermes-telegram', 'PASS'),
            ('hermes-scheduled-jobs', 'INFO'),
            ('hermes-resources', 'INFO'),
            ('aggregate-resource-limits', 'INFO'),
            ('workload-oom-events', 'PASS'),
            ('reboot-pending', 'PASS'),
            ('tool-pins', 'PASS'),
            ('tool:hostname', 'PASS'),
            ('tool:git', 'PASS'),
            ('tool:gh', 'PASS'),
            ('tool:node', 'PASS'),
            ('tool:npm', 'PASS'),
            ('tool:pnpm', 'PASS'),
            ('tool:python', 'PASS'),
            ('tool:php', 'PASS'),
            ('tool:composer', 'PASS'),
            ('tool:claude', 'PASS'),
            ('tool:codex', 'PASS'),
            ('tool:neonctl', 'PASS'),
            ('tool:junie', 'PASS'),
            ('tool:doctl', 'PASS'),
            ('tool:vercel', 'PASS'),
            ('tool:neon', 'PASS'),
            ('install', 'PASS'),
            ('node-major', 'PASS'),
            ('php-major', 'PASS'),
            ('python-requirement', 'PASS'),
            ('orca-installed-release', 'PASS'),
            ('orca-workspace-writable', 'PASS'),
            ('orca-workspace-scope', 'INFO'),
            ('orca-tool-view', 'PASS'),
            ('orca-release-pin', 'PASS'),
            ('orca-ipc', 'PASS'),
            ('orca-listener', 'PASS'),
            ('git-in-tool-state', 'WARN'),
            ('git-in-tool-state', 'WARN'),
            ('git-in-tool-state', 'WARN'),
            ('git-in-tool-state', 'WARN'),
            ('git-in-tool-state', 'WARN'),
            ('git-in-tool-state', 'WARN'),
            ('registered-root-state', 'INFO'),
            ('orca-policy-activation', 'PASS'),
            ('https-egress', 'PASS'),
            ('trim-enabled', 'PASS'),
            ('trim-capability', 'INFO'),
            ('host-only-checks', 'INFO'),
            ('credentials', 'INFO'),
        ]
        self.assertEqual(len(rows), 95)
        self.assertEqual(sum(name == 'git-in-tool-state' for name, _ in rows), 6)
        self.host.return_value = {'schema_version': 2, 'checks': [
            {'id': name, 'level': level} for name, level in rows]}
        record, _ = self.prepared()
        self.assertEqual(record['status'], 'FORWARD')
        self.assertEqual(record['baseline']['failing'], ['git-in-tool-state'])
        self.assertEqual(record['baseline']['observed'].count('git-in-tool-state'), 1)
        self.assertEqual(len(record['baseline']['observed']), 89)

    def test_duplicate_host_ids_keep_worst_level_in_either_order(self):
        levels = ('PASS', 'INFO', 'NOT_TESTED', 'WARN', 'DRIFT', 'FAIL')
        for index, worst in enumerate(levels):
            for order in (levels[:index + 1], tuple(reversed(levels[:index + 1]))):
                with self.subTest(worst=worst, order=order):
                    self.host.return_value = {'schema_version': 2, 'checks': [
                        {'id': name, 'level': level} for level in order
                        for name in ('repeated', 'preview:repeated')]}
                    data = lane.baseline()
                    self.assertEqual(data['observed'], ['repeated'])
                    self.assertEqual(data['failing'], ['repeated'] if index >= 3 else [])
                    self.assertEqual(data['coverage'], ['repeated'] if worst == 'NOT_TESTED' else [])
                    self.assertEqual(data['excluded'], {} if worst == 'PASS' else {'preview:repeated': worst})
                    self.assertEqual(data['excluded_pass_count'], int(worst == 'PASS'))
        self.host.return_value = report(units=['one.service'])
        self.host.return_value['checks'] += report(units=['two.service'])['checks']
        self.assertEqual(lane.baseline()['failing'], ['unit:one.service', 'unit:two.service'])
        self.assertEqual(lane.baseline()['observed'].count('failed-units'), 1)

    def test_candidate_only_failed_check_is_unknown_probe_p5(self):
        for name in ('new-release-check', 'failed-units'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory, \
                    self.subfixture(pathlib.Path(directory)):
                before = report()
                after = report(units=['new.service']) if name == 'failed-units' else report()
                if name != 'failed-units':
                    after['checks'].append({'id': name, 'level': 'WARN'})
                self.host.side_effect = [before, after]
                record = self.forward()
                result = lane.accept('apply')
                self.assertEqual((result['status'], result['code']), ('HOLD', 'acceptance_unknown'))
                self.assertEqual(result['record']['checks']['host']['status'], 'unknown')
                self.assertEqual(lane.identity(self.installed), record['candidate'])
                self.exchange.assert_not_called()
        self.host.side_effect = None

    def test_observed_pass_then_warning_or_failed_unit_is_definite(self):
        for name in ('release-check', 'failed-units'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory, \
                    self.subfixture(pathlib.Path(directory)):
                before = report()
                before['checks'].append({'id': name, 'level': 'PASS'})
                after = report(units=['new.service']) if name == 'failed-units' else report()
                if name != 'failed-units':
                    after['checks'].append({'id': name, 'level': 'WARN'})
                self.host.side_effect = [before, after, before]
                record = self.forward()
                result = lane.accept('apply')
                self.assertEqual(result['status'], 'FAILED_RESTORED')
                self.assertEqual(lane.identity(self.installed), record['prior'])
                self.exchange.assert_called_once_with(self.installed, self.snapshot)
                self.exchange.reset_mock()
        self.host.side_effect = None

    def test_observed_ids_have_an_independent_bound(self):
        self.assertGreater(lane.MAX_OBSERVED, lane.MAX_FAILURES)
        rows = [{'id': str(i).zfill(160), 'level': 'PASS'} for i in range(lane.MAX_OBSERVED)]
        self.host.return_value = {'schema_version': 2, 'checks': rows}
        prepared = self.prepared()
        self.assertEqual(len(prepared[0]['baseline']['observed']), lane.MAX_OBSERVED)
        self.assertLessEqual(len(lane.RECORD.read_bytes()), lane.MAX_RECORD_BYTES)
        rows.append({'id': 'x' * 160, 'level': 'PASS'})
        with self.assertRaisesRegex(lane.Unreadable, 'baseline_bound'):
            lane.baseline()

    def test_maximum_identity_bounds_fit_restored_record(self):
        excluded = [{'id': 'edge:' + str(i).zfill(155), 'level': 'NOT_TESTED'}
                    for i in range(lane.MAX_EXCLUDED)]
        rows = [{'id': str(i).zfill(160), 'level': 'FAIL' if i < lane.MAX_FAILURES - lane.MAX_EXCLUDED else 'PASS'}
                for i in range(lane.MAX_OBSERVED)]
        self.host.return_value = {'schema_version': 2, 'checks': rows + excluded}
        self.forward()
        with patch.object(om_kit, 'integrity', side_effect=[(['fixture failure'], False), ([], False)]):
            result = lane.accept('apply')
        self.assertEqual(result['status'], 'FAILED_RESTORED')
        record = result['record']
        # Exercise both stored acceptance reports with maximum-length details too.
        for checks in (record['checks'], record['restore']['checks']):
            for check in checks.values():
                check['detail'] = 'x' * lane.MAX_DETAIL
        lane.save(record)
        self.assertEqual(len(record['baseline']['observed']), lane.MAX_OBSERVED)
        self.assertEqual(len(record['checks']['host']['excluded']), lane.MAX_EXCLUDED)
        self.assertEqual(len(record['restore']['checks']['host']['excluded']), lane.MAX_EXCLUDED)
        self.assertLessEqual(len(lane.RECORD.read_bytes()), lane.MAX_RECORD_BYTES)

    def test_hermes_failure_requires_healthy_baseline(self):
        for prior in ('pass', 'fail', 'unknown'):
            for native_state in ('inactive', 'failed'):
                with self.subTest(prior=prior, native_state=native_state), tempfile.TemporaryDirectory() as directory, \
                        self.subfixture(pathlib.Path(directory)):
                    self.hermes.return_value = {'hermes': lane._check(prior, 'baseline'),
                                                'boundary': lane._check('pass', 'boundary_pass')}
                    record = self.forward()
                    self.assertEqual(record['baseline']['hermes'], prior)
                    with patch.object(lane, '_hermes_checks', new=self.actual_hermes), \
                            patch.object(om_hermes_update, 'pointer', return_value=self.root / 'hermes'), \
                            patch.object(om_hermes_update, 'wait_healthy', side_effect=[ValueError('stopped'), {'server': 'PASS'}]), \
                            patch.object(om_hermes_update, 'running', return_value={'state': native_state}), \
                            patch.object(om_hermes, 'boundary_state', return_value=('PASS', 'ignored')):
                        result = lane.accept('apply')
                    if prior == 'pass':
                        self.assertEqual(result['status'], 'FAILED_RESTORED')
                        self.assertEqual(result['record']['checks']['hermes']['status'], 'fail')
                        self.exchange.assert_called_once_with(self.installed, self.snapshot)
                        self.exchange.reset_mock()
                    else:
                        self.assertEqual((result['status'], result['code']), ('HOLD', 'acceptance_unknown'))
                        self.assertEqual(result['record']['checks']['hermes']['status'], 'unknown')
                        self.assertEqual(lane.identity(self.installed), record['candidate'])
                        self.exchange.assert_not_called()

    def test_identity_only_changed_version_and_commit_restores_exact_prior(self):
        # Start with lane-capable source, then change only release identity files.
        (self.installed / 'lib/om_release_lane.py').write_bytes((support.ROOT / 'kit/lib/om_release_lane.py').read_bytes())
        def manifest(root):
            data = {str(p.relative_to(root)): lane.digest(p.read_bytes()) for p in root.rglob('*')
                    if p.is_file() and p.name != om_core.MANIFEST_FILE}
            (root / om_core.MANIFEST_FILE).write_text(json.dumps(data))
        manifest(self.installed)
        prepared = self.prepared()
        staged = self.root / 'identity-stage'
        staged.mkdir()
        for path in self.installed.rglob('*'):
            target = staged / path.relative_to(self.installed)
            if path.is_dir():
                target.mkdir()
            elif path.name not in ('VERSION', om_core.RELEASE_FILE, om_core.MANIFEST_FILE):
                os.link(path, target)
        (staged / 'VERSION').write_text('2\n')
        (staged / om_core.RELEASE_FILE).write_text(json.dumps({'version': '2', 'source_commit': 'b' * 40}))
        manifest(staged)
        self.snapshot = self.rollback / 'kit-789'
        self.installed.rename(self.snapshot)
        staged.rename(self.installed)
        lane.bind(prepared)
        self.tx.save()
        record = lane.load()
        self.assertEqual((record['prior']['version'], record['candidate']['version']), ('1', '2'))
        self.assertEqual((record['prior']['commit'], record['candidate']['commit']), ('a' * 40, 'b' * 40))
        self.assertTrue(record['restorable'])
        self.assertEqual(self.tx.phases[-1]['status'], 'skipped')
        for path in ('bin/omctl', 'lib/om_release_lane.py'):
            self.assertEqual(lane._inode(self.installed / path), lane._inode(self.snapshot / path))
        for path in ('VERSION', om_core.RELEASE_FILE, om_core.MANIFEST_FILE):
            self.assertNotEqual(lane._inode(self.installed / path), lane._inode(self.snapshot / path))
        with patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()]):
            result = lane.accept('apply')
            self.assertEqual(lane.acceptance.call_count, 2)
        self.assertEqual(result['status'], 'FAILED_RESTORED')
        self.exchange.assert_called_once_with(self.installed, self.snapshot)
        self.assertEqual(lane.identity(self.installed), record['prior'])
        self.assertEqual(lane.identity(self.snapshot), record['candidate'])

    def test_real_noop_admin_migrate_restores_without_store_digests(self):
        import om_admin
        import om_admin_setup
        import om_secrets
        import om_telegram_relay
        store = self.temporary_admin_store()
        real_migrate = om_admin_setup.migrate
        plan = a_plan([SOURCE_CHANGE])
        plan.from_version, plan.to_version, plan.source_sha = '1', '2', 'b' * 40
        def promote(*args, **kwargs):
            self.installed.rename(self.rollback / 'kit-456')
            self.kit(self.installed, '2', 'b')
        def temporary_catalog(path, **kwargs):
            self.assertTrue(path.is_relative_to(self.root))
            return json.loads(path.read_text())
        import om_hold
        original_open = os.open
        def temporary_open(path, *args, **kwargs):
            if isinstance(path, (str, pathlib.Path)) and pathlib.Path(path).is_absolute():
                self.assertTrue(any(pathlib.Path(path).is_relative_to(root)
                                    for root in (self.root, harness.record.parent, om_hold.HOLD_ROOT)), str(path))
            return original_open(path, *args, **kwargs)
        with Harness(plan) as harness, \
                patch.object(om_admin_setup, 'migrate', new=real_migrate), \
                patch.object(om_admin_setup, 'store', return_value=store), \
                patch.object(om_core, 'config', return_value={'repos': {}}), \
                patch.object(om_admin, 'POLICY', self.root / 'absent-policy.json'), \
                patch.object(om_hermes_paths, 'SETTINGS', self.root / 'absent-hermes.json'), \
                patch.object(om_telegram_relay, 'STATE', self.root / 'relay'), \
                patch.object(om_secrets, 'CONFIG', self.root / 'absent-catalog.json'), \
                patch.object(om_secrets, 'protected_json', side_effect=temporary_catalog), \
                patch.object(om_admin_setup, 'ADMIN_UNIT_DIR', self.root / 'units'), \
                patch.object(om_admin_setup, 'admin_systemctl') as systemctl, \
                patch.object(os, 'open', side_effect=temporary_open):
            self.no_op_reports(harness)
            harness.mocks['sync_source'].side_effect = promote
            self.assertEqual(om_release.apply('dev'), 0)
            tx = om_release.Transaction.load()
            phase = next(p for p in tx.phases if p['name'] == 'admin-migrate')
            self.assertEqual((phase['status'], phase['detail']), ('done', 'already current'))
            self.assertTrue(phase['effect']['known'])
            self.assertFalse(phase['effect']['changed'])
            self.assertNotIn('digest', harness.record.read_text())
            with patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()]):
                result = lane.accept('apply')
            self.assertEqual(result['status'], 'FAILED_RESTORED')
            self.exchange.assert_called_once_with(self.installed, self.rollback / 'kit-456')
            systemctl.assert_not_called()

    def test_missing_maintenance_intent_holds_before_native_effect(self):
        import om_machine_update
        plan = a_plan([SOURCE_CHANGE])
        plan.from_version, plan.to_version, plan.source_sha = '1', '2', 'b' * 40
        def promote(*args, **kwargs):
            self.installed.rename(self.rollback / 'kit-456')
            self.kit(self.installed, '2', 'b')
        def install_missing(*args):
            tx = om_release.Transaction.load()
            self.assertEqual(tx.status, 'complete')
            self.assertEqual(tx.maintenance, 'requested')
            # Observe the guard before the external attempt can return or fail.
            self.assertEqual(lane._irreversible(tx), 'maintenance')
            return 0
        with Harness(plan) as harness, patch.object(om_machine_update, 'apply_missing', side_effect=install_missing) as missing:
            self.no_op_reports(harness)
            harness.mocks['sync_source'].side_effect = promote
            self.assertEqual(om_release.apply('dev', missing=True), 0)
            missing.assert_called_once_with(om_release.KIT, 'dev')
            self.assertEqual(om_release.Transaction.load().maintenance, 'accepted')
            with patch.object(lane, 'acceptance', return_value=self.failed_checks()):
                result = lane.accept('apply')
            self.assertEqual((result['status'], result['code']), ('HOLD', 'irreversible_effect:maintenance'))
            self.exchange.assert_not_called()

    def test_malformed_restore_missing_key_persists_without_writes_probe_p6(self):
        self.forward()
        with patch.object(lane, 'restore', side_effect=Interrupted), \
                patch.object(lane, 'acceptance', return_value=self.failed_checks()):
            with self.assertRaises(Interrupted):
                lane.accept('apply')
        record = lane.load()
        del record['restore']['failed_path']
        lane.save(record)
        before = lane.RECORD.read_bytes()
        for _ in range(3):
            result = lane.accept('apply')
            self.assertEqual((result['status'], result['code']), ('RESTORE', 'restore_state_unreadable'))
            self.assertEqual(lane.RECORD.read_bytes(), before)
        self.exchange.assert_not_called()


    def test_skipped_migration_without_retained_prior_holds_after_definite_failure(self):
        prepared = self.prepared()
        # Source was already promoted: bind without creating a retained kit.
        lane.bind(prepared)
        record = lane.load()
        self.tx.to_version, self.tx.source_sha = '1', 'a' * 40
        self.tx.save()
        self.assertEqual(self.tx.phases[-1]['status'], 'skipped')
        self.assertIsNone(record['snapshot'])
        self.assertFalse(record['restorable'])
        self.assertEqual(record['reason'], 'no_retained_prior')
        with patch.object(lane, 'acceptance', return_value=self.failed_checks()):
            result = lane.accept('apply')
        self.assertEqual((result['status'], result['code']), ('HOLD', 'no_retained_prior'))
        self.assertEqual(lane.identity(self.installed), record['candidate'])
        self.exchange.assert_not_called()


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

    def test_restore_restarts_exact_stored_forward_inventory_after_aliases(self):
        record = self.forward()
        self.tx.relay = {'state': 'failed'}
        self.tx.browser = {'state': 'restarted', 'restarted_units': [om_release.CERT_WINDOW_GUARD]}
        self.tx.browsers = {'advice': {'state': 'pending', 'units': ['zextra@advice.service']}}
        self.tx.phases.append({'name': 'example', 'restarted_units': ['zextra@z.service', 'package.service'],
                               'effect': {'restarted_units': ['zextra@a.service', 'zextra@z.service', 'orca-serve.service']}})
        self.tx.save()
        units = sorted([om_release.RELAY_UNIT, om_release.CERT_WINDOW_GUARD, 'zextra@a.service', 'zextra@z.service'])
        inventory = {om_release.RELAY_UNIT, om_release.CERT_WINDOW_GUARD, 'zextra@.service'}
        def forward_inventory():
            self.assertEqual(lane.identity(self.installed), record['candidate'])
            return inventory
        def exchange(left, right):
            intent = lane.load()['restore']
            self.assertEqual(intent['units'], units)
            self.assertEqual(intent['unit_progress'], {})
            self.fake_exchange(left, right)
        def restart(argv, **kwargs):
            self.assertEqual(lane.identity(self.installed), record['prior'])
            self.assertEqual(os.readlink(self.bindir / 'omctl'), str(self.installed / 'bin/omctl'))
            intent = lane.load()['restore']
            self.assertEqual(intent['step'], 'units')
            self.assertEqual(intent['unit_progress'][argv[-1]], 'running')
            for unit in units[:units.index(argv[-1])]:
                self.assertEqual(intent['unit_progress'][unit], 'done')
            return lane.subprocess.CompletedProcess(argv, 0)
        def acceptance(rec):
            if rec['status'] != 'RESTORE':
                return self.failed_checks()
            self.assertEqual(rec['restore']['unit_progress'], dict.fromkeys(units, 'done'))
            return self.pass_checks()
        with patch.object(lane, '_kit_backed_units', side_effect=forward_inventory), \
                patch.object(lane, '_exchange', side_effect=exchange) as swap, \
                patch.object(lane, 'acceptance', side_effect=acceptance), \
                patch.object(lane.subprocess, 'run', side_effect=restart) as run:
            result = lane.accept('apply')
        self.assertEqual(result['status'], 'FAILED_RESTORED')
        self.assertEqual(result['record']['restore']['units'], units)
        self.assertEqual([call.args[0] for call in run.call_args_list],
                         [['systemctl', 'restart', unit] for unit in units])
        for call in run.call_args_list:
            self.assertEqual(call.kwargs, {'timeout': om_release.RELAY_RESTART_TIMEOUT, 'stdin': lane.subprocess.DEVNULL,
                                          'stdout': lane.subprocess.DEVNULL, 'stderr': lane.subprocess.DEVNULL})
        swap.assert_called_once_with(self.installed, self.snapshot)

    def test_each_units_step_crash_resumes_at_first_unit_not_durably_done(self):
        units = [om_release.RELAY_UNIT, 'zextra@one.service']
        targets = [('checkpoint', None, after) for after in (False, True)]
        targets += [(stage, unit, after) for unit in units for stage in ('running', 'restart', 'done')
                    for after in (False, True)]
        for stage, unit, after in targets:
            with self.subTest(stage=stage, unit=unit, after=after), tempfile.TemporaryDirectory() as directory, \
                    self.subfixture(pathlib.Path(directory)):
                record = self.forward()
                self.tx.relay = {'state': 'restarted'}
                self.tx.phases = [{'name': 'admin-migrate', 'status': 'skipped',
                                   'effect': {'known': True, 'changed': False}},
                                  {'name': 'example', 'restarted_units': [units[1]]}]
                self.tx.save()
                original_save, native_calls, hit = lane.save, [], []
                def save(rec):
                    restore = rec.get('restore') or {}
                    progress = restore.get('unit_progress', {})
                    target = restore.get('step') == 'units' and not hit and (
                        (stage == 'checkpoint' and not progress) or
                        (stage in ('running', 'done') and progress.get(unit) == stage))
                    if target and not after:
                        hit.append(True)
                        raise Interrupted()
                    original_save(rec)
                    if target and after:
                        hit.append(True)
                        raise Interrupted()
                def restart(argv, **kwargs):
                    target = stage == 'restart' and argv[-1] == unit and not hit
                    if target and not after:
                        hit.append(True)
                        raise Interrupted()
                    native_calls.append(argv[-1])
                    if target and after:
                        hit.append(True)
                        raise Interrupted()
                    return lane.subprocess.CompletedProcess(argv, 0)
                with patch.object(lane.subprocess, 'run', side_effect=restart):
                    with patch.object(lane, 'save', side_effect=save), \
                            patch.object(lane, 'acceptance', return_value=self.failed_checks()):
                        with self.assertRaises(Interrupted):
                            lane.accept('apply')
                    self.assertTrue(hit)
                    self.assertEqual(lane.identity(self.installed), record['prior'])
                    interrupted = lane.load()
                    self.assertEqual(interrupted['status'], 'RESTORE')
                    self.assertEqual(interrupted['restore']['units'], units)
                    before = lane.RECORD.read_bytes()
                    self.assertEqual(lane.accept('plan')['recovery'], 'restored_unaccepted')
                    self.assertEqual(lane.RECORD.read_bytes(), before)
                    with patch.object(lane, '_restarted_kit_units', side_effect=AssertionError('must use stored units')), \
                            patch.object(lane, '_kit_backed_units', side_effect=AssertionError('must not render prior')), \
                            patch.object(lane, 'INSTALL_LANE_ENABLED', False), \
                            patch.object(lane, 'acceptance', return_value=self.pass_checks()):
                        result = lane.recover(self.tx.id, self.snapshot)
                self.assertEqual(result['status'], 'FAILED_RESTORED')
                expected = list(units)
                if (stage == 'restart' and after) or (stage == 'done' and not after):
                    expected.insert(expected.index(unit), unit)
                self.assertEqual(native_calls, expected)
                self.assertEqual(result['record']['restore']['unit_progress'], dict.fromkeys(units, 'done'))
                self.exchange.assert_called_once_with(self.installed, self.snapshot)
                self.exchange.reset_mock()

    def test_unit_nonzero_timeout_and_errors_settle_failed_with_prior_live(self):
        failures = [7, lane.subprocess.TimeoutExpired('systemctl', 60), OSError('private exception'),
                    RuntimeError('private exception')]
        units = [om_release.RELAY_UNIT, 'zextra@a.service', 'zextra@z.service']
        for failure in failures:
            with self.subTest(failure=type(failure).__name__), tempfile.TemporaryDirectory() as directory, \
                    self.subfixture(pathlib.Path(directory)):
                record = self.forward()
                self.tx.relay = {'state': 'restarted'}
                self.tx.phases = [{'name': 'admin-migrate', 'status': 'skipped',
                                   'effect': {'known': True, 'changed': False}},
                                  {'name': 'example', 'restarted_units': units[1:]}]
                self.tx.save()
                def restart(argv, **kwargs):
                    if argv[-1] == units[1]:
                        if isinstance(failure, Exception):
                            raise failure
                        return lane.subprocess.CompletedProcess(argv, failure)
                    return lane.subprocess.CompletedProcess(argv, 0)
                with patch.object(lane.subprocess, 'run', side_effect=restart) as run, \
                        patch.object(lane, 'acceptance', return_value=self.failed_checks()) as checks:
                    result = lane.accept('apply')
                    self.assertEqual((result['status'], result['code']), ('FAILED', 'restore_failed'))
                    self.assertEqual(result['record']['restore']['unit_progress'], {units[0]: 'done', units[1]: 'failed'})
                    self.assertEqual([call.args[0][-1] for call in run.call_args_list], units[:2])
                    self.assertEqual(checks.call_count, 1)
                    before = lane.RECORD.read_bytes()
                    self.assertEqual(lane.accept('apply')['code'], 'already_settled')
                    self.assertEqual(lane.recover(self.tx.id, self.snapshot)['code'], 'already_settled')
                    self.assertEqual(lane.RECORD.read_bytes(), before)
                    self.assertEqual(run.call_count, 2)
                self.assertNotIn(b'private exception', lane.RECORD.read_bytes())
                self.assertEqual(lane.identity(self.installed), record['prior'])
                self.assertEqual(lane.identity(self.snapshot), record['candidate'])
                self.exchange.assert_called_once_with(self.installed, self.snapshot)
                self.exchange.reset_mock()

    def test_failed_unit_journal_is_not_retried_after_settlement_crash(self):
        self.forward()
        self.tx.relay = {'state': 'restarted'}
        self.tx.save()
        original_save = lane.save
        def save(rec):
            if rec['status'] == 'FAILED':
                raise Interrupted()
            original_save(rec)
        with patch.object(lane.subprocess, 'run', return_value=lane.subprocess.CompletedProcess([], 1)) as run:
            with patch.object(lane, 'save', side_effect=save), \
                    patch.object(lane, 'acceptance', return_value=self.failed_checks()):
                with self.assertRaises(Interrupted):
                    lane.accept('apply')
            self.assertEqual(lane.load()['restore']['unit_progress'], {om_release.RELAY_UNIT: 'failed'})
            result = lane.recover(self.tx.id, self.snapshot)
            self.assertEqual((result['status'], result['code']), ('FAILED', 'restore_failed'))
            self.assertEqual(lane.identity(self.installed), result['record']['prior'])
            self.assertEqual(run.call_count, 1)
        self.exchange.assert_called_once_with(self.installed, self.snapshot)

    def test_empty_restore_unit_list_skips_units_step(self):
        self.forward()
        with patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()]), \
                patch.object(lane, '_checkpoint', wraps=lane._checkpoint) as checkpoint, \
                patch.object(lane.subprocess, 'run') as run:
            result = lane.accept('apply')
        self.assertEqual(result['status'], 'FAILED_RESTORED')
        self.assertEqual(result['record']['restore']['units'], [])
        self.assertEqual(result['record']['restore']['unit_progress'], {})
        self.assertNotIn('units', [call.args[1] for call in checkpoint.call_args_list])
        run.assert_not_called()

    def test_malformed_stored_unit_plan_fails_without_any_restart(self):
        for field, value in (('units', None), ('units', ['-unsafe.service']),
                             ('units', ['z.service', 'a.service']), ('units', ['a.service', 'a.service']),
                             ('unit_progress', {'foreign.service': 'done'}), ('unit_progress', [])):
            with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as directory, \
                    self.subfixture(pathlib.Path(directory)):
                self.forward()
                with patch.object(lane, '_resume_from_runner', side_effect=Interrupted), \
                        patch.object(lane, 'acceptance', return_value=self.failed_checks()):
                    with self.assertRaises(Interrupted):
                        lane.accept('apply')
                record = lane.load()
                record['restore'][field] = value
                if value is None:
                    del record['restore'][field]
                lane.save(record)
                with patch.object(lane.subprocess, 'run') as run:
                    result = lane.recover(self.tx.id, self.snapshot)
                    self.assertEqual((result['status'], result['code']), ('FAILED', 'restore_failed'))
                    self.assertEqual(lane.identity(self.installed), record['prior'])
                    self.assertEqual(lane.recover(self.tx.id, self.snapshot)['code'], 'already_settled')
                    run.assert_not_called()
                self.exchange.assert_called_once_with(self.installed, self.snapshot)
                self.exchange.reset_mock()

    def test_inventory_becoming_unreadable_before_intent_holds_without_exchange(self):
        self.forward()
        with patch.object(lane, 'acceptance', return_value=self.failed_checks()), \
                patch.object(lane, '_restarted_kit_units', side_effect=ValueError('unmappable')), \
                patch.object(lane.subprocess, 'run') as run:
            result = lane.accept('apply')
        self.assertEqual((result['status'], result['code']), ('HOLD', 'irreversible_effect:units'))
        self.assertIsNone(result['record']['restore'])
        self.exchange.assert_not_called()
        run.assert_not_called()

    def test_boundary_failure_requires_healthy_baseline(self):
        for prior in ('pass', 'fail', 'unknown'):
            with self.subTest(prior=prior), tempfile.TemporaryDirectory() as directory, \
                    self.subfixture(pathlib.Path(directory)):
                self.hermes.return_value = {'hermes': lane._check('pass', 'baseline'),
                                            'boundary': lane._check(prior, 'baseline')}
                record = self.forward()
                self.assertEqual(record['baseline']['boundary'], prior)
                with patch.object(lane, '_hermes_checks', new=self.actual_hermes), \
                        patch.object(om_hermes_update, 'pointer', return_value=self.root / 'hermes'), \
                        patch.object(om_hermes_update, 'wait_healthy', return_value={'server': 'PASS'}), \
                        patch.object(om_hermes, 'boundary_state', side_effect=[('FAIL', 'ignored'), ('PASS', 'ignored')]):
                    result = lane.accept('apply')
                if prior == 'pass':
                    self.assertEqual(result['status'], 'FAILED_RESTORED')
                    self.assertEqual(result['record']['checks']['boundary']['status'], 'fail')
                    self.assertEqual(lane.identity(self.installed), record['prior'])
                    self.exchange.assert_called_once_with(self.installed, self.snapshot)
                    self.exchange.reset_mock()
                else:
                    self.assertEqual((result['status'], result['code']), ('HOLD', 'acceptance_unknown'))
                    self.assertEqual(result['record']['checks']['boundary']['status'], 'unknown')
                    self.assertEqual(lane.identity(self.installed), record['candidate'])
                    self.exchange.assert_not_called()

    def test_boundary_baseline_is_digest_bound_and_missing_legacy_baseline_is_unknown(self):
        record = self.forward()
        record['baseline']['boundary'] = 'fail'
        self.assertEqual(lane.acceptance(record)['host']['status'], 'unknown')
        del record['baseline']['boundary']
        data = {k: v for k, v in record['baseline'].items() if k not in ('digest', 'time')}
        record['baseline']['digest'] = lane.digest(lane._json(data))
        self.hermes.return_value['boundary'] = lane._check('fail', 'boundary_fail')
        checks = lane.acceptance(record)
        self.assertEqual(checks['host']['status'], 'pass')
        self.assertEqual(checks['boundary']['status'], 'unknown')

    def test_repeated_baseline_failing_id_cannot_fail_newly_for_another_subject(self):
        self.host.return_value['checks'] += [{'id': 'repeated', 'level': 'FAIL', 'detail': 'subject one'},
                                           {'id': 'repeated', 'level': 'PASS', 'detail': 'subject two'}]
        self.forward()
        self.host.return_value['checks'][-2:] = [{'id': 'repeated', 'level': 'PASS', 'detail': 'subject one'},
                                               {'id': 'repeated', 'level': 'FAIL', 'detail': 'subject two'}]
        self.assertEqual(lane.accept('apply')['status'], 'COMPLETE')
        self.exchange.assert_not_called()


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
                with patch.object(lane, 'acceptance', return_value=self.failed_checks()), \
                        patch.object(lane.subprocess, 'run') as run:
                    result = lane.accept('apply')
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
        with patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()]), \
                patch.object(lane.subprocess, 'run', return_value=lane.subprocess.CompletedProcess([], 0)) as run:
            result = lane.accept('apply')
        self.assertEqual(result['status'], 'FAILED_RESTORED')
        restore = result['record']['restore']
        self.assertEqual(restore['units'], [om_release.RELAY_UNIT])
        self.assertEqual(restore['left_as_before'], {inactive: 'inactive', failed: 'failed'})
        self.assertNotIn(untouched, restore['units'])
        self.assertNotIn(untouched, restore['left_as_before'])
        self.assertEqual([call.args[0] for call in run.call_args_list], [['systemctl', 'restart', om_release.RELAY_UNIT]])

    def test_later_systemd_start_adds_hermes_without_a_receipt_and_inventory_renders_once(self):
        inventory = {om_release.RELAY_UNIT, om_release.CERT_WINDOW_GUARD, 'om-hermes.service'}
        with patch.object(lane, '_kit_backed_units', return_value=inventory) as render:
            self.forward()
            render.reset_mock()
            self.unit_start.side_effect = lambda unit: 1000001 if unit == 'om-hermes.service' else 1000000
            with patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()]), \
                    patch.object(lane.subprocess, 'run', return_value=lane.subprocess.CompletedProcess([], 0)) as run:
                result = lane.accept('apply')
        self.assertEqual(result['status'], 'FAILED_RESTORED')
        self.assertEqual(result['record']['restore']['units'], ['om-hermes.service'])
        self.assertEqual(run.call_args.args[0], ['systemctl', 'restart', 'om-hermes.service'])
        render.assert_called_once_with()
        self.assertEqual(self.unit_start.call_count, len(inventory))

    def test_boot_change_counts_every_concrete_inventory_unit_as_started_later(self):
        self.forward()
        self.boot_id.return_value = 'b' * 32
        expected = sorted(unit for unit in lane._observed_units(lane._kit_backed_units()) if '@.' not in unit)
        with patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()]), \
                patch.object(lane.subprocess, 'run', return_value=lane.subprocess.CompletedProcess([], 0)) as run:
            result = lane.accept('apply')
        self.assertEqual(result['status'], 'FAILED_RESTORED')
        self.assertEqual(result['record']['restore']['units'], expected)
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], expected)

    def test_unreadable_start_time_or_boot_at_intent_holds_before_exchange(self):
        for name, value, reason in (('_unit_start', None, 'unit_start_unreadable'),
                                     ('_unit_start', -1, 'unit_start_unreadable'),
                                     ('_unit_start', True, 'unit_start_unreadable'),
                                     ('_unit_start', OSError('private'), 'unit_start_unreadable'),
                                     ('_boot_id', 'bad-id', 'boot_id_unreadable'),
                                     ('_boot_id', OSError('private'), 'boot_id_unreadable')):
            with self.subTest(name=name, value=value), tempfile.TemporaryDirectory() as directory, self.subfixture(pathlib.Path(directory)):
                record = self.forward()
                kwargs = {'side_effect': value} if isinstance(value, Exception) else {'return_value': value}
                with patch.object(lane, name, **kwargs), \
                        patch.object(lane, 'acceptance', return_value=self.failed_checks()), \
                        patch.object(lane.subprocess, 'run') as run:
                    result = lane.accept('apply')
                self.assertEqual((result['status'], result['code']), ('HOLD', reason))
                self.assertEqual(lane.identity(self.installed), record['candidate'])
                self.assertIsNone(result['record']['restore'])
                self.exchange.assert_not_called()
                run.assert_not_called()

    def test_units_step_growth_bound_is_checked_before_exchange_probe_p2(self):
        units = ['zextra@' + str(i).zfill(3) + 'x' * 230 + '.service' for i in range(12)]
        with patch.object(lane, '_loaded_unit_names', return_value=set(units)):
            record = self.forward()
            self.tx.phases.append({'name': 'example', 'restarted_units': units})
            self.tx.save()
            original = lane._restore_record_bound
            def nearly_full(intent):
                intent['capacity_fixture'] = ''
                intent['capacity_fixture'] = 'x' * (lane.MAX_RECORD_BYTES - len(lane._json(intent)) - 501)
                self.assertLessEqual(len(lane._json(intent)) + 1, lane.MAX_RECORD_BYTES)
                progressed = json.loads(lane._json(intent))
                progressed['restore']['unit_progress'] = dict.fromkeys(units, 'running')
                self.assertGreater(len(lane._json(progressed)) + 1, lane.MAX_RECORD_BYTES)
                original(intent)
            with patch.object(lane, '_restore_record_bound', side_effect=nearly_full) as bound, \
                    patch.object(lane, 'acceptance', return_value=self.failed_checks()), \
                    patch.object(lane.subprocess, 'run') as run:
                result = lane.accept('apply')
        self.assertEqual((result['status'], result['code']), ('HOLD', 'lane_record_bound'))
        self.assertEqual(lane.identity(self.installed), record['candidate'])
        self.assertIsNone(result['record']['restore'])
        self.assertLessEqual(len(lane.RECORD.read_bytes()), lane.MAX_RECORD_BYTES)
        bound.assert_called_once()
        self.exchange.assert_not_called()
        run.assert_not_called()

    def test_reserved_settlement_fits_even_when_optional_reacceptance_summary_does_not(self):
        self.forward()
        self.tx.relay = {'state': 'restarted'}
        self.tx.save()
        checks = self.pass_checks()
        checks['host'].update(excluded={'edge:' + '\\' * 150 + str(i): 'NOT_TESTED' for i in range(lane.MAX_EXCLUDED)})
        original = lane._restore_record_bound
        def nearly_full(intent):
            intent['capacity_fixture'] = ''
            reserve = {name: lane._check('unknown', chr(0x10000) * lane.MAX_DETAIL)
                       for name in ('integrity', 'host', 'hermes', 'boundary')}
            reserve['host']['summary_omitted'] = True
            intent['capacity_fixture'] = 'x' * (lane.MAX_RECORD_BYTES - lane._restore_projection(intent, reserve))
            original(intent)
        with patch.object(lane, '_restore_record_bound', side_effect=nearly_full), \
                patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), checks]), \
                patch.object(lane.subprocess, 'run', return_value=lane.subprocess.CompletedProcess([], 0)):
            result = lane.accept('apply')
        self.assertEqual(result['status'], 'FAILED_RESTORED')
        restored = result['record']['restore']['checks']
        self.assertTrue(restored['host']['summary_omitted'])
        self.assertNotIn('excluded', restored['host'])
        for name, check in restored.items():
            self.assertEqual((check['status'], check['detail']), (checks[name]['status'], checks[name]['detail']))
        self.assertLessEqual(len(lane.RECORD.read_bytes()), lane.MAX_RECORD_BYTES)

    def test_bad_restart_names_hold_before_exchange_probe_p1(self):
        for unit in ('zextra@.service', 'zextra@bad!.service', 'zextra@a@b.service',
                     'zextra@bad\\escape.service', 'zextra@' + 'x' * 250 + '.service'):
            with self.subTest(unit=unit), tempfile.TemporaryDirectory() as directory, self.subfixture(pathlib.Path(directory)):
                record = self.forward()
                self.tx.phases = [{'name': 'admin-migrate', 'status': 'skipped',
                                   'effect': {'known': True, 'changed': False}},
                                  {'name': 'example', 'restarted_units': [unit]}]
                self.tx.save()
                with patch.object(lane, 'acceptance', return_value=self.failed_checks()), \
                        patch.object(lane.subprocess, 'run') as run:
                    result = lane.accept('apply')
                self.assertEqual((result['status'], result['code']), ('HOLD', 'unit_name_invalid'))
                self.assertIsNone(result['record']['restore'])
                self.assertEqual(lane.identity(self.installed), record['candidate'])
                self.exchange.assert_not_called()
                run.assert_not_called()

    def test_restart_name_must_match_inventory_even_if_grammar_is_valid(self):
        self.forward()
        with patch.object(lane, '_restarted_kit_units', return_value={'foreign.service'}), \
                patch.object(lane, 'acceptance', return_value=self.failed_checks()), \
                patch.object(lane.subprocess, 'run') as run:
            result = lane.accept('apply')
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
            with patch.object(lane, 'acceptance', return_value=self.failed_checks()), \
                    patch.object(lane.subprocess, 'run') as run:
                result = lane.accept('apply')
        self.assertEqual((result['status'], result['code']), ('HOLD', 'irreversible_effect:GENERATED_CONFIG'))
        self.assertIsNone(result['record']['restore'])
        self.exchange.assert_not_called()
        run.assert_not_called()

    def test_browser_restart_receipts_are_restored_on_failed_acceptance(self):
        instance = om_release.instances.MAIN
        automatic = {instance.unit('-display'), instance.unit('-session'), instance.unit('-controller')}
        inventory = {om_release.RELAY_UNIT, *automatic}
        with patch.object(lane, '_kit_backed_units', return_value=inventory):
            self.forward()
            self.tx.phases.append({'name': 'browser-engine', 'restarted_units': sorted(automatic)})
            self.tx.save()
            self.unit_start.return_value = 0
            self.assertEqual(lane._restarted_kit_units(self.tx), automatic)
            self.tx.relay = {'state': 'restarted'}
            self.tx.save()
            with patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()]), \
                    patch.object(lane.subprocess, 'run', return_value=lane.subprocess.CompletedProcess([], 0)) as run:
                result = lane.accept('apply')
        expected = sorted({om_release.RELAY_UNIT, *automatic})
        self.assertEqual(result['status'], 'FAILED_RESTORED')
        self.assertEqual(result['record']['restore']['units'], expected)
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], expected)

    def test_relay_and_lane_share_the_single_90_second_restart_timeout(self):
        self.assertEqual(om_release.RELAY_RESTART_TIMEOUT, 90)
        with Harness(a_plan(), relay=RELAY_RUNNING) as harness:
            harness.start_relay()
            tx = om_release.Transaction('fixture', 'dev', 'then',
                                        relay_transition=om_release._relay_preflight(None))
            harness.relay_unit.write_bytes(harness.relay_unit.read_bytes() + b'\n# changed unit\n')
            harness.relay_loaded_unit = harness.relay_unit.read_bytes()
            tx.begin('relay-restart')
            with patch.object(om_release, 'capture', wraps=om_release.capture) as capture:
                self.assertEqual(om_release.restart_relay(tx)['state'], 'restarted')
            restart, = [call for call in capture.call_args_list if call.args[0][1] == 'try-restart']
            self.assertEqual(restart.args[0], ['systemctl', 'try-restart', om_release.RELAY_UNIT])
            self.assertEqual(restart.kwargs['timeout'], om_release.RELAY_RESTART_TIMEOUT)
        self.forward()
        self.tx.relay = {'state': 'restarted'}
        self.tx.save()
        with patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()]), \
                patch.object(lane.subprocess, 'run', return_value=lane.subprocess.CompletedProcess([], 0)) as run:
            self.assertEqual(lane.accept('apply')['status'], 'FAILED_RESTORED')
        self.assertEqual(run.call_args.kwargs['timeout'], om_release.RELAY_RESTART_TIMEOUT)

    def test_restore_undoes_a_forward_relay_restart_with_unobserved_startup(self):
        with Harness(a_plan(), relay=RELAY_RUNNING) as harness:
            tx = om_release.Transaction('fixture', 'dev', 'then',
                                        relay_transition=om_release._relay_preflight(None))
            tx.begin('relay-restart')
            harness.on_relay_restart = lambda: harness.replace_relay(publish=False)
            tx.relay = om_release.restart_relay(tx)
            self.assertEqual(tx.relay['state'], 'pending')
            phase = harness.tx()['phases'][-1]
            self.assertEqual(phase['restarted_units'], [om_release.RELAY_UNIT])

        self.forward()
        self.tx.relay = tx.relay
        self.tx.phases.append(phase)
        self.tx.save()
        with patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()]), \
                patch.object(lane.subprocess, 'run', return_value=lane.subprocess.CompletedProcess([], 0)) as run:
            self.assertEqual(lane.accept('apply')['status'], 'FAILED_RESTORED')
        self.assertEqual(run.call_args.args[0], ['systemctl', 'restart', om_release.RELAY_UNIT])

    def test_inactive_or_unreadable_restarted_unit_fails_before_reacceptance(self):
        for state in ('inactive', 'failed', 'activating', OSError('private')):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as directory, self.subfixture(pathlib.Path(directory)):
                record = self.forward()
                self.tx.relay = {'state': 'restarted'}
                self.tx.save()
                kwargs = {'side_effect': state} if isinstance(state, Exception) else {'return_value': state}
                with patch.object(lane, '_active_state', **kwargs) as readback, \
                        patch.object(lane.subprocess, 'run', return_value=lane.subprocess.CompletedProcess([], 0)), \
                        patch.object(lane, 'acceptance', return_value=self.failed_checks()) as checks:
                    result = lane.accept('apply')
                self.assertEqual((result['status'], result['code']), ('FAILED', 'restore_failed'))
                self.assertEqual(result['record']['restore']['unit_progress'], {om_release.RELAY_UNIT: 'failed'})
                readback.assert_called_once_with(om_release.RELAY_UNIT)
                checks.assert_called_once()
                self.assertEqual(lane.identity(self.installed), record['prior'])
                self.assertNotIn(b'private', lane.RECORD.read_bytes())
                self.exchange.reset_mock()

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

    def test_real_inventory_prepare_and_intent_never_probe_bare_templates(self):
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
        templates = {unit for unit in inventory if unit.rsplit('.', 1)[0].endswith('@')}
        self.assertTrue(templates)
        self.assertIn('om-secrets-broker@.service', templates)
        self.assertIn(om_release.RELAY_UNIT, inventory)
        self.assertIn(om_release.CERT_WINDOW_GUARD, inventory)
        instances = {unit.replace('@.', '@connection.') for unit in templates}
        calls = []
        def systemctl(argv, **kwargs):
            calls.append(argv)
            self.assertEqual(argv[0], 'systemctl')
            if argv[1] == 'list-units':
                output = ''.join(unit + ' loaded active running fixture\n'
                                 for unit in sorted(instances | {'foreign@connection.service'}))
                return lane.subprocess.CompletedProcess(argv, 0, output)
            if argv[-1].rsplit('.', 1)[0].endswith('@'):
                return lane.subprocess.CompletedProcess(argv, 1, '', 'template invocation refused')
            self.assertIn(argv[-1], (inventory - templates) | instances)
            if argv[1] == 'restart':
                return lane.subprocess.CompletedProcess(argv, 0)
            self.assertEqual(argv[1], 'show')
            output = ('active\n' if argv[3] == '--property=ActiveState' else '1000001\n') \
                if '--value' in argv else self.health_output()
            return lane.subprocess.CompletedProcess(argv, 0, output)
        with patch.object(lane, '_kit_backed_units', return_value=inventory), \
                patch.object(lane, '_active_state', self.actual_active_state), \
                patch.object(lane, '_unit_start', self.actual_unit_start), \
                patch.object(lane, '_loaded_unit_names', self.actual_loaded_units), \
                patch.object(lane, '_unit_health', self.actual_unit_health), \
                patch.object(lane.subprocess, 'run', side_effect=systemctl), \
                patch.object(lane.time, 'sleep') as sleep:
            self.assertEqual(systemctl(['systemctl', 'show', next(iter(templates))]).returncode, 1)
            calls.clear()
            record = self.forward()
            self.assertEqual(record['status'], 'FORWARD')
            self.assertEqual(set(record['unit_baseline']['states']), (inventory - templates) | instances)
            prepare_calls = list(calls)
            calls.clear()
            with patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()]):
                result = lane.accept('apply')
        self.assertEqual(result['status'], 'FAILED_RESTORED')
        self.assertTrue(instances <= set(result['record']['restore']['units']))
        self.assertTrue(all(lane._in_inventory(unit, inventory) for unit in instances))
        for phase_calls in (prepare_calls, calls):
            shows = [argv for argv in phase_calls if argv[1] == 'show']
            self.assertTrue(instances <= {argv[-1] for argv in shows})
            self.assertFalse(templates & {argv[-1] for argv in shows})
        sleep.assert_called_once_with(lane.UNIT_SETTLE_SECONDS)

    def test_stable_unit_health_is_durable_and_read_once_after_one_fixed_delay(self):
        self.forward()
        units = sorted((om_release.RELAY_UNIT, om_release.CERT_WINDOW_GUARD))
        self.tx.phases.append({'name': 'example', 'restarted_units': units})
        self.tx.save()
        events = []
        expected_observations = dict.fromkeys(units, ['active', 'running', 0, 1000001])
        def systemctl(argv, **kwargs):
            self.assertEqual(argv[0], 'systemctl')
            self.assertIn(argv[-1], units)
            events.append((argv[1], argv[-1]))
            if argv[1] == 'restart':
                return lane.subprocess.CompletedProcess(argv, 0)
            self.assertEqual(argv, ['systemctl', 'show',
                '--property=ActiveState,SubState,NRestarts,ExecMainStartTimestampMonotonic', argv[-1]])
            self.assertEqual(kwargs, {'capture_output': True, 'text': True,
                'timeout': lane.UNIT_OBSERVATION_TIMEOUT, 'stdin': lane.subprocess.DEVNULL})
            return lane.subprocess.CompletedProcess(argv, 0, self.health_output())
        def settle(seconds):
            events.append(('sleep', seconds))
            durable = lane.load()['restore']
            self.assertEqual(durable['unit_progress'], dict.fromkeys(units, 'done'))
            self.assertEqual(durable['unit_observations'], expected_observations)
        with patch.object(lane, '_unit_health', self.actual_unit_health), \
                patch.object(lane.subprocess, 'run', side_effect=systemctl), \
                patch.object(lane.time, 'sleep', side_effect=settle) as sleep, \
                patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()]):
            result = lane.accept('apply')
        self.assertEqual(result['status'], 'FAILED_RESTORED')
        self.assertEqual(result['record']['restore']['unit_observations'], expected_observations)
        self.assertEqual(events, [event for unit in units for event in (('restart', unit), ('show', unit))]
                         + [('sleep', lane.UNIT_SETTLE_SECONDS)] + [('show', unit) for unit in units])
        sleep.assert_called_once_with(lane.UNIT_SETTLE_SECONDS)
        restart_seconds = [int(line.split('=', 1)[1])
                           for path in (support.ROOT / 'kit/templates').glob('*.service')
                           for line in path.read_text().splitlines() if line.startswith('RestartSec=')]
        self.assertTrue(restart_seconds)
        self.assertGreater(lane.UNIT_SETTLE_SECONDS, max(restart_seconds))
        self.assertLessEqual(lane.UNIT_SETTLE_SECONDS, 16)

    def test_real_unit_health_rejects_crashes_unreadable_values_and_wrong_states(self):
        cases = [('restart_count', False, self.health_output(NRestarts='1')),
                 ('start_time', False, self.health_output(ExecMainStartTimestampMonotonic='1000002')),
                 ('missing', False, 'ActiveState=active\n'),
                 ('bad_count', False, self.health_output(NRestarts='private')),
                 ('bad_start', False, self.health_output(ExecMainStartTimestampMonotonic='')),
                 ('oversize', False, 'private' * 100),
                 ('duplicate', False, self.health_output() + 'NRestarts=0\n'),
                 ('nonzero', False, None),
                 ('timeout', False, lane.subprocess.TimeoutExpired('private', 10))]
        cases += [(name, immediate, self.health_output(**changes))
                  for immediate in (False, True)
                  for name, changes in (('state', {'ActiveState': 'inactive'}),
                                        ('substate', {'SubState': 'exited'}))]
        cases += [('unreadable_immediate', True, OSError('private'))]
        for name, immediate, output in cases:
            with self.subTest(name=name, immediate=immediate), tempfile.TemporaryDirectory() as directory, \
                    self.subfixture(pathlib.Path(directory)):
                record = self.forward()
                unit = om_release.RELAY_UNIT
                self.tx.relay = {'state': 'restarted'}
                self.tx.save()
                reads = []
                def systemctl(argv, **kwargs):
                    self.assertEqual(argv[0], 'systemctl')
                    self.assertEqual(argv[-1], unit)
                    if argv[1] == 'restart':
                        return lane.subprocess.CompletedProcess(argv, 0)
                    self.assertEqual(argv[1], 'show')
                    reads.append(argv)
                    value = output if immediate or len(reads) == 2 else self.health_output()
                    if isinstance(value, Exception):
                        raise value
                    return lane.subprocess.CompletedProcess(argv, 1 if value is None else 0, value or '', 'private')
                with patch.object(lane, '_unit_health', self.actual_unit_health), \
                        patch.object(lane.subprocess, 'run', side_effect=systemctl), \
                        patch.object(lane.time, 'sleep') as sleep, \
                        patch.object(lane, 'acceptance', return_value=self.failed_checks()) as checks:
                    result = lane.accept('apply')
                self.assertEqual((result['status'], result['code']), ('FAILED', 'restore_failed'))
                self.assertEqual(result['record']['restore']['unit_progress'], {unit: 'failed'})
                self.assertEqual(len(reads), 1 if immediate else 2)
                if immediate:
                    sleep.assert_not_called()
                else:
                    sleep.assert_called_once_with(lane.UNIT_SETTLE_SECONDS)
                checks.assert_called_once()
                self.assertEqual(lane.identity(self.installed), record['prior'])
                self.assertNotIn(b'private', lane.RECORD.read_bytes())

    def test_recovery_uses_durable_restart_identity_without_restarting_done_units(self):
        self.forward()
        unit = om_release.RELAY_UNIT
        self.tx.relay = {'state': 'restarted'}
        self.tx.save()
        with patch.object(lane, '_unit_health', self.actual_unit_health), \
                patch.object(lane.subprocess, 'run', side_effect=lambda argv, **kwargs:
                    lane.subprocess.CompletedProcess(argv, 0, self.health_output())), \
                patch.object(lane.time, 'sleep', side_effect=Interrupted), \
                patch.object(lane, 'acceptance', return_value=self.failed_checks()):
            with self.assertRaises(Interrupted):
                lane.accept('apply')
        interrupted = lane.load()
        self.assertEqual(interrupted['restore']['unit_progress'], {unit: 'done'})
        self.assertEqual(interrupted['restore']['unit_observations'], {unit: ['active', 'running', 0, 1000001]})
        with patch.object(lane, '_unit_health', self.actual_unit_health), \
                patch.object(lane.subprocess, 'run', return_value=lane.subprocess.CompletedProcess(
                    [], 0, self.health_output(NRestarts='1'))) as run, \
                patch.object(lane.time, 'sleep') as sleep, \
                patch.object(lane, 'INSTALL_LANE_ENABLED', False), \
                patch.object(lane, 'acceptance') as checks:
            result = lane.recover(self.tx.id, self.snapshot)
        self.assertEqual((result['status'], result['code']), ('FAILED', 'restore_failed'))
        self.assertEqual(result['record']['restore']['unit_progress'], {unit: 'failed'})
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][1], 'show')
        sleep.assert_called_once_with(lane.UNIT_SETTLE_SECONDS)
        checks.assert_not_called()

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
                            patch.object(lane, 'acceptance', return_value=self.failed_checks()), \
                            patch.object(lane.subprocess, 'run') as run:
                        result = lane.accept('apply')
                    self.assertEqual((result['status'], result['code']), ('HOLD', 'unit_state_changed'))
                    state.assert_called_once_with(unit)
                    self.assertEqual(lane.identity(self.installed), record['candidate'])
                    self.assertIsNone(result['record']['restore'])
                    self.assertEqual(lane.load()['reason'], 'unit_state_changed')
                    self.exchange.assert_not_called()
                    run.assert_not_called()

    def test_oversize_prepare_writes_durable_hold_with_unit_baseline_dropped(self):
        units = {'zextra@' + str(i).zfill(3) + 'x' * 230 + '.service' for i in range(124)}
        rows = [{'id': str(i).zfill(160), 'level': 'FAIL' if i < lane.MAX_FAILURES else 'PASS'}
                for i in range(lane.MAX_OBSERVED)]
        self.host.return_value = {'schema_version': 2, 'checks': rows}
        attempts = []
        original_save = lane.save
        def save(record):
            attempts.append(json.loads(lane._json(record)))
            original_save(record)
        with patch.object(lane, '_loaded_unit_names', return_value=units), \
                patch.object(lane, 'save', side_effect=save), \
                patch.object(lane.subprocess, 'run') as run:
            with self.assertRaisesRegex(lane.LaneHold, 'lane_record_bound'):
                self.prepared()
        self.assertEqual([attempt['status'] for attempt in attempts], ['FORWARD', 'HOLD'])
        self.assertGreater(len(lane._json(attempts[0])) + 1, lane.MAX_RECORD_BYTES)
        record = lane.load()
        self.assertEqual((record['status'], record['reason']), ('HOLD', 'lane_record_bound'))
        self.assertEqual(record['transaction_id'], self.tx.id)
        self.assertNotIn('unit_baseline', record)
        self.assertEqual(len(record['baseline']['observed']), lane.MAX_OBSERVED)
        self.assertLessEqual(len(lane.RECORD.read_bytes()), lane.MAX_RECORD_BYTES)
        self.assertEqual(stat.S_IMODE(lane.RECORD.stat().st_mode), 0o600)
        self.assertEqual(lane.identity(self.installed)['version'], '1')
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
                with patch.object(lane, 'acceptance', return_value=self.failed_checks()), \
                        patch.object(lane.subprocess, 'run') as run:
                    result = lane.accept('apply')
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
                with patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()]):
                    result = lane.accept('apply')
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

    def test_real_reconcile_config_unproven_writes_hold_without_generated_class(self):
        import om_manage
        real_reconcile = om_release.reconcile_config
        plan = a_plan([SOURCE_CHANGE])
        plan.from_version, plan.to_version, plan.source_sha = '1', '2', 'b' * 40
        self.assertEqual(plan.by_class(om_release.GENERATED_CONFIG), [])
        target = self.root / 'managed.conf'
        target.write_text('hand-edited drift\n')
        def promote(*args, **kwargs):
            self.snapshot = self.rollback / 'kit-887'
            self.installed.rename(self.snapshot)
            self.kit(self.installed, '2', 'b')
        def configure(**kwargs):
            om_manage.managed_write(target, 'repaired\n')
            return []
        with Harness(plan) as harness, patch.object(om_install, 'configure_editor'), \
                patch.object(om_install, 'configure_theme'), patch.object(om_install, 'write_sudoers'), \
                patch.object(om_install, 'dev_configure', side_effect=configure), \
                patch.object(om_manage, 'STATE', self.root / 'install-files.json'), \
                patch.object(om_manage, 'ROLLBACK', self.rollback), \
                patch.object(om_manage, 'confirm') as confirm, contextlib.redirect_stderr(io.StringIO()):
            self.no_op_reports(harness)
            harness.mocks['reconcile_config'].side_effect = real_reconcile
            harness.mocks['sync_source'].side_effect = promote
            self.assertEqual(om_release.apply('dev'), 0)
            confirm.assert_called_once()
            self.assertEqual(target.read_text(), 'repaired\n')
            tx = om_release.Transaction.load()
            self.assertNotIn(om_release.GENERATED_CONFIG, tx.changes)
            phase = next(p for p in tx.phases if p['name'] == 'reconcile-config')
            self.assertEqual(phase['effect'], {'known': False, 'changed': True})
            with patch.object(lane, 'acceptance', return_value=self.failed_checks()):
                result = lane.accept('apply')
            self.assertEqual((result['status'], result['code']), ('HOLD', 'irreversible_effect:reconcile-config'))
            self.exchange.assert_not_called()

    def test_real_password_manager_and_cert_guard_reports_control_acceptance(self):
        import om_pm_store
        real_pm, real_guard = om_release.migrate_password_manager, om_release.migrate_cert_window_guard
        for enable_relay in (False, True):
            with self.subTest(enable_relay=enable_relay), tempfile.TemporaryDirectory() as directory, \
                    self.subfixture(pathlib.Path(directory)):
                plan = a_plan([SOURCE_CHANGE])
                plan.from_version, plan.to_version, plan.source_sha = '1', '2', 'b' * 40
                calls = []
                def systemctl(argv, **kwargs):
                    calls.append(argv)
                    if argv[1] == 'is-enabled' and argv[-1] == 'om-secrets-relay.socket':
                        return (1 if enable_relay else 0), ''
                    return 0, ''
                def promote(*args, **kwargs):
                    self.snapshot = self.rollback / 'kit-888'
                    self.installed.rename(self.snapshot)
                    self.kit(self.installed, '2', 'b')
                with Harness(plan) as harness:
                    self.no_op_reports(harness)
                    harness.mocks['sync_source'].side_effect = promote
                    harness.mocks['pm_migrate'].side_effect = lambda **kwargs: real_pm(
                        catalog={}, store=om_pm_store.Store(self.root / 'pm'), run=systemctl, **kwargs)
                    harness.mocks['guard_migrate'].side_effect = lambda **kwargs: real_guard(run=systemctl, **kwargs)
                    self.assertEqual(om_release.apply('dev'), 0)
                    phase = next(p for p in om_release.Transaction.load().phases if p['name'] == 'admin-migrate')
                    self.assertEqual((phase['effect']['known'], phase['effect']['changed']), (True, enable_relay))
                    self.assertEqual(phase['effect']['restarted_units'], [om_release.CERT_WINDOW_GUARD])
                    self.exchange.reset_mock()
                    with patch.object(lane, 'acceptance', side_effect=[self.failed_checks(), self.pass_checks()]), \
                            patch.object(lane.subprocess, 'run', return_value=MagicMock(returncode=0)) as run:
                        result = lane.accept('apply')
                    if enable_relay:
                        self.assertIn(['systemctl', 'enable', '--now', 'om-secrets-relay.socket'], calls)
                        self.assertEqual((result['status'], result['code']), ('HOLD', 'irreversible_effect:admin-migrate'))
                        self.exchange.assert_not_called()
                        run.assert_not_called()
                    else:
                        self.assertEqual(result['status'], 'FAILED_RESTORED')
                        self.exchange.assert_called_once_with(self.installed, self.snapshot)
                        run.assert_called_once_with(['systemctl', 'restart', om_release.CERT_WINDOW_GUARD],
                                                    timeout=om_release.RELAY_RESTART_TIMEOUT,
                                                    stdin=lane.subprocess.DEVNULL, stdout=lane.subprocess.DEVNULL,
                                                    stderr=lane.subprocess.DEVNULL)


class UnreadableFixture(lane.Unreadable):
    def __init__(self):
        super().__init__('fixture unverifiable')


class StageDReleaseLaneAcceptFenceTests(unittest.TestCase):
    def test_accept_apply_refuses_when_held_while_plan_stays_readable(self):
        import om_hold as stage_d
        import om_kit
        from types import SimpleNamespace

        hold = stage_d.HOLD_ROOT / 'var/lib/om-hold/hold'
        hold.write_text('hold')
        spec_apply = SimpleNamespace(name='host update accept', path=('host', 'update', 'accept'))
        spec_plan = SimpleNamespace(name='host update accept plan', path=('host', 'update', 'accept', 'plan'))
        with patch.object(om_kit.os, 'geteuid', return_value=0), \
                patch.object(lane, 'accept', return_value={'status': 'COMPLETE', 'code': None, 'recovery': None}) as acc, \
                patch('builtins.print'):
            with self.assertRaises(stage_d.StageDHoldError):
                om_kit.host_update_accept(spec_apply, ['apply'], None)
            acc.assert_not_called()
            self.assertEqual(om_kit.host_update_accept(spec_plan, ['plan'], None), 0)
            acc.assert_called_once_with('plan', json_output=False)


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
                    patch.object(lane, '_prepare_units', return_value={}), \
                    patch.object(lane, 'baseline', return_value={'failing': [], 'coverage': [], 'observed': [], 'excluded': {}, 'excluded_pass_count': 0, 'hermes': 'pass', 'digest': '0' * 64}):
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
                        patch.object(lane, '_prepare_units', return_value={}), \
                        patch.object(lane, 'baseline', side_effect=bump_during_baseline), \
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
                    patch.object(lane, 'baseline', return_value={'failing': [], 'coverage': [], 'observed': [], 'excluded': {}, 'excluded_pass_count': 0, 'hermes': 'pass', 'digest': '0' * 64}), \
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
                    patch.object(lane, '_prepare_units', return_value={}), \
                    patch.object(lane, 'baseline', return_value={'failing': [], 'coverage': [], 'observed': [], 'excluded': {}, 'excluded_pass_count': 0, 'hermes': 'pass', 'digest': '0' * 64}):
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
                    patch.object(lane, '_prepare_units', return_value={}), \
                    patch.object(lane, 'baseline', return_value={'failing': [], 'coverage': [], 'observed': [], 'excluded': {}, 'excluded_pass_count': 0, 'hermes': 'pass', 'digest': '0' * 64}):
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
                stack.enter_context(patch.object(lane, 'baseline', return_value={
                    'failing': [], 'coverage': [], 'observed': [], 'excluded': {},
                    'excluded_pass_count': 0, 'hermes': 'pass', 'digest': '0' * 64,
                }))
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
                    stack.enter_context(patch.object(lane, 'baseline', return_value={
                        'failing': [], 'coverage': [], 'observed': [], 'excluded': {},
                        'excluded_pass_count': 0, 'hermes': 'pass', 'digest': '0' * 64,
                    }))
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
                        stack.enter_context(patch.object(lane, 'baseline', return_value={
                            'failing': [], 'coverage': [], 'observed': [], 'excluded': {},
                            'excluded_pass_count': 0, 'hermes': 'pass', 'digest': '0' * 64,
                        }))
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
        lines = []
        for rel in sorted(('VERSION', 'release.json', 'lib/om_release_lane.py', 'bin/omctl')):
            sha = hashlib.sha256((root / rel).read_bytes()).hexdigest()
            lines.append(f'{sha}  {rel}')
        (root / 'SHA256SUMS').write_text('\n'.join(lines) + '\n')
        return root

    def test_a3_1_abort_before_exchange_drops_unit_baseline_on_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec = pathlib.Path(tmp) / 'release-lane.json'
            record = {
                'schema': 1, 'transaction_id': 'a' * 32, 'status': 'FORWARD', 'phase': 'FORWARD',
                'highest_attempted_version': '5.0.2', 'interrupted': False, 'reason': '',
                'unit_baseline': {'boot_id': '0' * 32, 'monotonic_us': 1, 'states': {f'u{i}.service': 'active' for i in range(2500)}},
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
                        'states': {'om-relay.service': 'active', 'unrelated-pre.service': 'failed',
                                   'unrelated-new.service': 'active'},
                    },
                }
                tx = SimpleNamespace(
                    id='d' * 32, relay={'state': 'restarted'}, browser=None, browsers={}, phases=[],
                )
                # 1. Definite failure: candidate identity mismatch
                bad_rec = {**record, 'candidate': {**cand, 'version': '5.0.9'}}
                with (patch('om_kit.integrity', return_value=([], False)),
                      patch.object(lane, '_kit_backed_units', return_value={'om-relay.service'}),
                      patch.object(lane, '_loaded_unit_names', return_value={'om-relay.service', 'unrelated-pre.service', 'unrelated-new.service'}),
                      patch.object(lane, '_active_state', side_effect=lambda u: 'failed' if u.startswith('unrelated-') else 'active'),
                      patch.object(lane, '_unit_health', return_value=('active', 'running', 0, 20))):
                    v = lane.verdict(bad_rec, tx=tx, check_command=lambda: ('pass', 'ok'), check_admission=lambda: ('pass', 'ok'))
                    self.assertEqual(v['outcome'], 'fail')
                    self.assertEqual(v['checks']['identity']['status'], 'fail')
                # 2. Definite failure: command startup failed
                with (patch('om_kit.integrity', return_value=([], False)),
                      patch.object(lane, '_kit_backed_units', return_value={'om-relay.service'}),
                      patch.object(lane, '_loaded_unit_names', return_value={'om-relay.service'}),
                      patch.object(lane, '_active_state', return_value='active'),
                      patch.object(lane, '_unit_health', return_value=('active', 'running', 0, 20))):
                    v = lane.verdict(record, tx=tx, check_command=lambda: ('fail', 'command_startup_failed'), check_admission=lambda: ('pass', 'ok'))
                    self.assertEqual(v['outcome'], 'fail')
                    self.assertEqual(v['checks']['command']['status'], 'fail')
                # 3. Definite failure: local admission failed
                with (patch('om_kit.integrity', return_value=([], False)),
                      patch.object(lane, '_kit_backed_units', return_value={'om-relay.service'}),
                      patch.object(lane, '_loaded_unit_names', return_value={'om-relay.service'}),
                      patch.object(lane, '_active_state', return_value='active'),
                      patch.object(lane, '_unit_health', return_value=('active', 'running', 0, 20))):
                    v = lane.verdict(record, tx=tx, check_command=lambda: ('pass', 'ok'), check_admission=lambda: ('fail', 'admission_failed'))
                    self.assertEqual(v['outcome'], 'fail')
                    self.assertEqual(v['checks']['admission']['status'], 'fail')
                # 4. Definite failure: touched active service failed
                with (patch('om_kit.integrity', return_value=([], False)),
                      patch.object(lane, '_kit_backed_units', return_value={'om-relay.service'}),
                      patch.object(lane, '_loaded_unit_names', return_value={'om-relay.service'}),
                      patch.object(lane, '_active_state', return_value='failed'),
                      patch.object(lane, '_unit_health', side_effect=lane.Unreadable('unit_health_unreadable'))):
                    v = lane.verdict(record, tx=tx, check_command=lambda: ('pass', 'ok'), check_admission=lambda: ('pass', 'ok'))
                    self.assertEqual(v['outcome'], 'fail')
                    self.assertEqual(v['checks']['services']['status'], 'fail')
                # 5. Child timeout/crash: stopped -> definite fail; not confirmed stopped -> unknown (HOLD)
                with (patch('om_kit.integrity', return_value=([], False)),
                      patch.object(lane, '_kit_backed_units', return_value=set()),
                      patch.object(lane, '_loaded_unit_names', return_value=set())):
                    v_stop = lane.verdict(record, tx=tx, child_timed_out=True, child_stopped=True,
                                          check_command=lambda: ('pass', 'ok'), check_admission=lambda: ('pass', 'ok'))
                    self.assertEqual(v_stop['outcome'], 'fail')
                    v_live = lane.verdict(record, tx=tx, child_timed_out=True, child_stopped=False,
                                          check_command=lambda: ('pass', 'ok'), check_admission=lambda: ('pass', 'ok'))
                    self.assertEqual(v_live['outcome'], 'unknown')
                # 6. Partial integrity -> unknown (HOLD)
                with (patch('om_kit.integrity', return_value=([], True)),
                      patch.object(lane, '_kit_backed_units', return_value=set()),
                      patch.object(lane, '_loaded_unit_names', return_value=set())):
                    v_part = lane.verdict(record, tx=tx, check_command=lambda: ('pass', 'ok'), check_admission=lambda: ('pass', 'ok'))
                    self.assertEqual(v_part['outcome'], 'unknown')
                # 7. Pre-existing failed unit is no failure; newly failed untouched unit is named in unrelated_failed_units
                with (patch('om_kit.integrity', return_value=([], False)),
                      patch.object(lane, '_kit_backed_units', return_value={'om-relay.service'}),
                      patch.object(lane, '_loaded_unit_names', return_value={'om-relay.service', 'unrelated-pre.service', 'unrelated-new.service'}),
                      patch.object(lane, '_active_state', side_effect=lambda u: 'failed' if u.startswith('unrelated-') else 'active'),
                      patch.object(lane, '_unit_health', return_value=('active', 'running', 0, 20))):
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


if __name__ == '__main__':
    unittest.main()
