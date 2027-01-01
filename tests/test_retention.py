"""Retention fixtures only: no live roots, updates, containers or deletions."""
import contextlib
import errno
import fcntl
import json
import os
import pathlib
import subprocess
import shutil
import socket
import stat
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import Mock, patch

import support
import om_retention as r
import om_orca_update as u
import om_release_lane as lane
import test_orca_update as updater_tests

ORCA_LINKS = r._orca_links

r._pause = lambda seconds: None         # a failed look is repeated after a pause; no test waits for it


class RollbackRetentionTests(unittest.TestCase):
    NOW = 1_800_000_000 * 10**9
    DAY = 86400 * 10**9

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = pathlib.Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.base = self.root / 'rollback'
        self.base.mkdir()
        self.installed = self.root / 'installed'
        self.installed.mkdir()
        self.marker = self.installed / 'release.json'
        self.tx = types.SimpleNamespace(role='dev', to_version='4', manifest_sha256='a' * 64,
                                        started_at='2027-01-14T00:00:00+00:00')
        self.marker.write_text(json.dumps({'version': '4', 'manifest_digest': self.tx.manifest_sha256}))
        self.stamp(self.marker, 2)
        stack.enter_context(patch.object(r.os, 'geteuid', return_value=0))
        stack.enter_context(patch.object(r, 'ROOT_UID', os.getuid()))
        stack.enter_context(patch.object(lane, 'ROOT_UID', os.getuid()))
        stack.enter_context(patch.object(lane, 'RECORD', self.root / 'release-lane.json'))
        stack.enter_context(patch.object(lane, 'ROLLBACK', self.base))
        stack.enter_context(patch.object(r.time, 'time_ns', return_value=self.NOW))

        def safe_directory(path):
            self.assertIn(path, (self.base, self.installed))
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise ValueError('unsafe fixture directory')
            return path.lstat()

        stack.enter_context(patch.object(r, '_safe_directory', side_effect=safe_directory))
        self.mounts = stack.enter_context(patch.object(r, '_mounts', return_value={'/'}))
        self.uses = stack.enter_context(patch.object(r, '_process_paths', return_value=set()))
        self.rm = stack.enter_context(patch.object(r.subprocess, 'run', side_effect=self.remove))

    def stamp(self, path, days):
        value = self.NOW - days * self.DAY
        os.utime(path, ns=(value, value))

    def backup(self, kind, days, key='a'):
        ns = self.NOW - days * self.DAY
        if kind == 'managed':
            path = self.base / f'managed-{ns}-{key * 64}-shared.conf'
            path.write_text('old config')
        else:
            path = self.base / f'{kind}-{ns}'
            path.mkdir()
            (path / 'old').write_text('old data')
        self.stamp(path, days)
        return path

    def remove(self, argv, **kwargs):
        self.assertEqual(argv[:4], ['/usr/bin/rm', '-rf', '--one-file-system', '--'])
        path = pathlib.Path(argv[4])
        self.assertEqual(path.parent, self.base)
        if path.is_dir():
            import shutil
            shutil.rmtree(path)
        else:
            path.unlink()
        return subprocess.CompletedProcess(argv, 0)

    def prune(self, **kwargs):
        kwargs.setdefault('before_edge_removal', Mock())
        return r.prune_rollbacks(self.tx, self.installed, self.base, **kwargs)

    def test_installed_generation_and_newest_one_are_protected(self):
        # The status record has a newer retry time. The installed marker still
        # protects backups made at promotion, and fills the single previous-release slot.
        self.stamp(self.marker, 25)
        installed = [self.backup('kit', age) for age in (25, 24, 23, 22)]
        installed += [self.backup('managed', 23)]
        groups = [
            [self.backup('kit', age) for age in (60, 59, 58, 57)],
            [self.backup('nginx', age) for age in (60, 59, 58, 57)],
            [self.backup('managed', age) for age in (60, 59, 58, 57)],
            [self.backup('managed', age, key='b') for age in (60, 59, 58, 57)],
        ]
        result = self.prune()
        expected_removed = (
            {str(p) for p in groups[0]}          # active installed kit fills the 1 slot
            | {str(p) for p in groups[1][:-1]}   # nginx keeps newest 1
            | {str(p) for p in groups[2]}        # active installed managed fills the 1 slot
            | {str(p) for p in groups[3][:-1]}   # managed(b) keeps newest 1
        )
        self.assertEqual({row['path'] for row in result['removed']}, expected_removed)
        self.assertGreater(result['bytes_removed'], 0)
        self.assertFalse(result['blocked'])
        self.assertTrue(all(path.exists() for path in installed))
        self.assertTrue(groups[1][-1].exists() and groups[3][-1].exists())

    def test_ownership_ambiguous_names_mounts_and_live_entries_are_kept(self):
        latest = [self.backup('managed', 19), self.backup('kit', 19)]
        foreign = self.backup('managed', 61)
        mounted = self.backup('managed', 60)
        live = self.backup('managed', 59)
        self.mounts.return_value.add(str(mounted))
        self.uses.return_value.add(str(live))
        ambiguous = self.base / f'{self.NOW - 70 * self.DAY}-shared.conf'
        ambiguous.write_text('basename-only')
        outside = self.root / 'live-target'
        outside.write_text('live')
        symlink = self.base / f'managed-{self.NOW - 71 * self.DAY}-{"a" * 64}-shared.conf'
        symlink.symlink_to(outside)
        foreign_child = self.backup('kit', 61) / 'old'
        lstat = pathlib.Path.lstat

        def ownership(path):
            info = lstat(path)
            if path in (foreign, foreign_child):
                return types.SimpleNamespace(st_uid=r.ROOT_UID + 1, st_dev=info.st_dev, st_mode=info.st_mode)
            return info

        with patch.object(pathlib.Path, 'lstat', ownership):
            result = self.prune()
        self.assertEqual(result['removed'], [])
        self.rm.assert_not_called()
        self.assertTrue(all(path.exists() for path in latest))
        self.assertTrue(all(path.exists() for path in (foreign, mounted, live, ambiguous, foreign_child)))
        self.assertTrue(symlink.is_symlink())

    def test_journal_dependencies_hold_archived_snapshots_and_unresolved_records(self):
        older = [self.backup('kit', age) for age in range(50, 55)]
        lane.save({'schema': 1, 'transaction_id': 'a' * 32, 'status': 'COMPLETE',
                   'snapshot': str(older[-1])})
        lane._archive_previous()
        lane.save({'schema': 1, 'transaction_id': 'b' * 32, 'status': 'FORWARD'})
        report = self.prune()
        self.assertIn('unresolved_lane_snapshot', report['blocked'][0]['reason'])
        self.rm.assert_not_called()
        lane.RECORD.unlink()
        report = self.prune()
        self.assertEqual({row['path'] for row in report['removed']}, {str(p) for p in older[1:4]})
        self.assertTrue(older[0].is_dir())
        self.assertTrue(older[-1].is_dir())

    def test_noop_failure_and_dry_run_report_only_actual_removals(self):
        self.assertFalse(self.prune()['removed'])
        self.rm.assert_not_called()
        older = [self.backup('kit', age) for age in range(50, 55)]
        report = self.prune(apply=False)
        self.assertEqual({row['path'] for row in report['would_remove']}, {str(p) for p in older[1:]})
        self.rm.assert_not_called()
        self.rm.side_effect = [subprocess.CompletedProcess([], 1)]
        report = self.prune()
        self.assertFalse(report['removed'])
        self.assertEqual(report['bytes_removed'], 0)
        self.assertTrue(report['blocked'])
        self.assertTrue(all(path.is_dir() for path in older))

    def test_unsafe_base_and_nonroot_caller_never_start_removal(self):
        with patch.object(r.os, 'geteuid', return_value=1000):
            self.assertTrue(self.prune()['blocked'])
        target = self.root / 'other'
        self.base.rename(target)
        self.base.symlink_to(target, target_is_directory=True)
        self.assertTrue(self.prune()['blocked'])
        self.rm.assert_not_called()

    def test_edge_retention_holds_nginx_writer_lock(self):
        import om_core
        self.tx.role = 'edge'
        older = [self.backup('nginx', age) for age in range(50, 54)]
        with patch.dict(om_core.LOCKS, {'edge-nginx': str(self.root / 'edge.lock')}):
            with om_core.lock(om_core.LOCKS['edge-nginx']):
                self.assertTrue(self.prune()['blocked'])
                self.rm.assert_not_called()
            self.assertEqual([row['path'] for row in self.prune()['removed']], [str(path) for path in older[:0:-1]])

    def _isolated_remove(self, argv, **kwargs):
        """Mock subprocess.run for edge kit isolated unshare removal, invoking real _remove_isolated."""
        if argv[:4] == ['/usr/bin/rm', '-rf', '--one-file-system', '--']:
            return self.remove(argv, **kwargs)
        self.assertEqual(argv[:6], ['/usr/bin/unshare', '--mount', '--propagation', 'private',
                                    '/usr/bin/python3', '-I'])
        self.assertEqual(argv[7], '--remove-isolated')
        orig_readlink = os.readlink

        def fake_ns(p):
            s = str(p)
            if s.endswith('/self/ns/mnt'):
                return 'mnt:[2000]'
            if s.endswith('/1/ns/mnt'):
                return 'mnt:[1000]'
            return orig_readlink(p)

        try:
            with patch.object(r.os, 'readlink', side_effect=fake_ns):
                return r._remove_isolated(argv[8], int(argv[9]), int(argv[10]),
                                          rm_runner=lambda rm_argv: self.remove(rm_argv, **kwargs))
        except Exception:
            return subprocess.CompletedProcess(argv, r._ISOLATED_HELD)

    def _promote_kits(self, steps):
        """Drive the real om_install.sync_source writer under mocks to build rollback kits."""
        import om_install as inst
        import om_kit

        kit_src = self.root / 'kit-src'
        (kit_src / 'bin').mkdir(parents=True, exist_ok=True)
        (kit_src / 'lib').mkdir(parents=True, exist_ok=True)
        (kit_src / 'bin/omctl').write_text('#!/bin/sh\necho omctl\n')
        (kit_src / 'lib/om_install.py').write_text('DOCKER_FREE_DEV_KIT = True\n')
        # 256 KiB payload stays well above dev-kit metadata/pyc overhead so shared-byte accounting fails loudly if broken.
        (kit_src / 'lib/payload.py').write_text('# ' + ('x' * (256 * 1024)) + '\n')
        policy = self.root / 'policy.md'
        policy.write_text('# policy\n')
        bindir = self.root / 'bin'
        bindir.mkdir(exist_ok=True)
        dest = self.installed
        if dest.exists():
            import shutil
            shutil.rmtree(dest)

        created = []
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(inst.os, 'geteuid', return_value=os.getuid()))
            stack.enter_context(patch('om_orca_update.management', return_value=contextlib.nullcontext()))
            stack.enter_context(patch('om_orca_update.lifecycle_guard'))
            stack.enter_context(patch.object(inst, 'KIT', kit_src))
            stack.enter_context(patch.object(inst, 'DEST', dest))
            stack.enter_context(patch.object(inst, 'ROLLBACK', self.base))
            stack.enter_context(patch.object(inst, 'BINDIR', bindir))
            stack.enter_context(patch.object(inst, 'policy_sources', return_value={pathlib.Path('docs/policy.md'): policy}))
            stack.enter_context(patch.object(inst, 'confirm', return_value=None))
            stack.enter_context(patch.object(om_kit, 'integrity', return_value=([], False)))
            stack.enter_context(patch.object(inst, 'changed_paths', return_value={'added': [], 'changed': [], 'removed': []}))
            for version, age_days, identity_only in steps:
                ns = self.NOW - age_days * self.DAY
                digest = (version.replace('.', '') * 16)[:64].ljust(64, '0')
                doc = {'version': version, 'manifest_digest': digest}
                before = set(self.base.glob('kit-*'))
                with patch.object(inst, 'release_document', return_value=doc), \
                     patch.object(inst.time, 'time_ns', return_value=ns):
                    inst.sync_source('dev', identity_only=identity_only)
                after = sorted(set(self.base.glob('kit-*')) - before)
                for p in after:
                    self.stamp(p, age_days)
                    created.append(p)
                self.stamp(dest / 'release.json', age_days)
        return created, dest

    def test_edge_keeps_one_undo_per_kind_and_path_even_when_excess_is_young(self):
        import om_core

        self.tx.role = 'edge'
        latest = [self.backup(kind, 1) for kind in ('kit', 'nginx', 'managed')]
        latest.append(self.backup('managed', 3, key='b'))
        excess = [self.backup(kind, age) for kind in ('kit', 'nginx', 'managed') for age in (6, 4, 3)]
        excess.append(self.backup('managed', 4, key='b'))
        legacy = self.base / f'{self.NOW - 7 * self.DAY}-shared.conf'
        legacy.write_text('full managed path cannot be established')

        with patch.dict(om_core.LOCKS, {'edge-nginx': str(self.root / 'edge.lock')}), \
             patch.object(r.subprocess, 'run', side_effect=self._isolated_remove):
            report = self.prune()

        self.assertEqual({row['path'] for row in report['removed']}, {str(path) for path in excess})
        self.assertEqual(set(self.base.iterdir()), {*latest, legacy})
        self.assertEqual([row['path'] for row in report['blocked']], [str(legacy)])

    def test_edge_keeps_recovery_dependency_and_dev_still_keeps_young_excess(self):
        import om_core

        self.tx.role = 'edge'
        # Active marker is 2 days old; active kit is 1 day old; 5 older kits are 7..3 days old (< 14d).
        active_kit = self.backup('kit', 1)
        older_kits = [self.backup('kit', age) for age in (7, 6, 5, 4, 3)]
        young_nginx = [self.backup('nginx', age) for age in (7, 6, 5, 4, 3)]
        young_managed = [self.backup('managed', age) for age in (7, 6, 5, 4, 3)]
        # Also pin one of the excess kits via an archived recovery lane journal.
        lane.save({'schema': 1, 'transaction_id': 'c' * 32, 'status': 'COMPLETE',
                   'snapshot': str(older_kits[0])})
        lane._archive_previous()
        lane.RECORD.unlink()

        with patch.dict(om_core.LOCKS, {'edge-nginx': str(self.root / 'edge.lock')}), \
             patch.object(r.subprocess, 'run', side_effect=self._isolated_remove):
            report = self.prune()

        excess = [*older_kits[1:], *young_nginx[:-1], *young_managed[:-1]]
        self.assertEqual({row['path'] for row in report['removed']}, {str(path) for path in excess})
        self.assertEqual([row['path'] for row in report['blocked']], [str(older_kits[0])])
        self.assertTrue(older_kits[0].is_dir())
        self.assertTrue(active_kit.is_dir())
        self.assertTrue(all(p.exists() for p in (young_nginx[-1], young_managed[-1])))

        # Dev role also prunes young excess kit-* immediately (keep current + 1 previous),
        # while still preserving active_kit and the archived recovery dependency older_kits[0].
        self.tx.role = 'dev'
        dev_excess = [self.backup('kit', age) for age in (8, 6, 5, 4)]
        dev_report = self.prune()
        self.assertEqual({row['path'] for row in dev_report['removed']}, {str(p) for p in dev_excess})
        self.assertTrue(active_kit.is_dir())
        self.assertTrue(older_kits[0].is_dir())

    def test_other_rollback_kinds_keep_only_newest_per_kind(self):
        # #1269: orca-*, orca-profile-*, dns-*, pod-policy-*, project-names-* keep newest 1 per kind.
        def mk_file(name, days):
            p = self.base / name
            p.write_text('snapshot')
            self.stamp(p, days)
            return p

        def mk_dir(name, days):
            p = self.base / name
            p.mkdir()
            (p / 'item').write_text('snapshot')
            self.stamp(p, days)
            return p

        orca_old = mk_dir(f'orca-{self.NOW - 10 * self.DAY}', 10)
        orca_new = mk_dir(f'orca-{self.NOW - 5 * self.DAY}', 5)
        prof_old = mk_file(f'orca-profile-{self.NOW - 10 * self.DAY}-p1-orca-data.json', 10)
        prof_new = mk_file(f'orca-profile-{self.NOW - 4 * self.DAY}-p1-orca-data.json', 4)
        dns_old = mk_file(f'dns-{self.NOW - 9 * self.DAY}.json', 9)
        dns_new = mk_file(f'dns-{self.NOW - 3 * self.DAY}.json', 3)
        pod_old = mk_file(f'pod-policy-{self.NOW - 8 * self.DAY}.json', 8)
        pod_new = mk_file(f'pod-policy-{self.NOW - 3 * self.DAY}.json', 3)
        proj_old = mk_dir(f'project-names-{self.NOW - 7 * self.DAY}', 7)
        proj_new = mk_dir(f'project-names-{self.NOW - 3 * self.DAY}', 3)

        report = self.prune()
        self.assertEqual(
            {row['path'] for row in report['removed']},
            {str(orca_old), str(prof_old), str(dns_old), str(pod_old), str(proj_old)},
        )
        self.assertTrue(all(p.exists() for p in (orca_new, prof_new, dns_new, pod_new, proj_new)))
        self.assertFalse(report['blocked'])

    def test_dev_hardlinked_excess_kits_prune_in_one_pass_without_change_holds(self):
        # Regression: dev hardlinked kit-* snapshots must all prune in one pass (no 'Eligibility or dependencies changed' holds).
        steps = [
            ('5.0.552', 8, False),
            ('5.0.553', 7, True),
            ('5.0.554', 6, True),
            ('5.0.555', 1, True),
        ]
        kits, dest = self._promote_kits(steps)
        self.assertEqual(len(kits), 3)
        self.assertEqual((dest / 'lib/payload.py').lstat().st_nlink, 4)
        self.stamp(dest / 'release.json', 2)
        doc = json.loads((dest / 'release.json').read_text())
        self.tx = types.SimpleNamespace(
            role='dev', to_version=doc['version'], manifest_sha256=doc['manifest_digest'],
            started_at='2027-01-14T00:00:00+00:00', status='complete', config_reconciled=True,
        )
        report = self.prune()
        self.assertEqual(report['blocked'], [], report)
        self.assertEqual({row['path'] for row in report['removed']}, {str(kits[0]), str(kits[1])})
        self.assertTrue(kits[2].is_dir())
        self.assertEqual((dest / 'lib/payload.py').lstat().st_nlink, 2)

    def test_real_identity_only_promotions_prune_hardlinked_excess_and_account_shared_bytes(self):
        import om_core

        # Scenario A: one full and three identity-only promotions produce three hard-linked
        # kit backups (two excess and one undo) sharing payload inodes with live DEST.
        steps = [
            ('5.0.1', 8, False),
            ('5.0.2', 7, True),
            ('5.0.3', 6, True),
            ('5.0.4', 1, True),
        ]
        kits, dest = self._promote_kits(steps)
        self.assertEqual(len(kits), 3)
        # Confirm real hard-linking occurred across older backups and DEST.
        payload_stat = (dest / 'lib/payload.py').lstat()
        self.assertEqual(payload_stat.st_nlink, 4)
        self.assertEqual((kits[0] / 'lib/payload.py').lstat().st_ino, payload_stat.st_ino)
        self.assertEqual((kits[1] / 'lib/payload.py').lstat().st_ino, payload_stat.st_ino)

        # Active transaction started 2 days ago. The latest kit backup is 1 day old.
        self.stamp(dest / 'release.json', 2)
        doc = json.loads((dest / 'release.json').read_text())
        self.tx = types.SimpleNamespace(
            role='edge', to_version=doc['version'], manifest_sha256=doc['manifest_digest'],
            started_at='2027-01-14T00:00:00+00:00', status='complete', config_reconciled=True,
        )
        shared_alloc = payload_stat.st_blocks * 512
        self.assertGreater(shared_alloc, 0)

        with patch.dict(om_core.LOCKS, {'edge-nginx': str(self.root / 'edge.lock')}), \
             patch.object(r.subprocess, 'run', side_effect=self._isolated_remove):
            report = self.prune()

        # Both excess hard-linked copies (kits[0] and kits[1]) must be pruned in one pass with no holds.
        self.assertEqual(report['blocked'], [], report)
        self.assertEqual({row['path'] for row in report['removed']}, {str(kits[0]), str(kits[1])})
        self.assertTrue(all(p.is_dir() for p in kits[2:]))
        # Still linked in kits[2] and DEST, so the shared 64 KiB payload is still allocated.
        self.assertLess(report['bytes_removed'], shared_alloc)
        self.assertEqual((dest / 'lib/payload.py').lstat().st_nlink, 2)

        # Scenario B: shared ONLY among two excess kits (later promotions are full copies with fresh inodes).
        for p in list(self.base.iterdir()):
            import shutil
            shutil.rmtree(p)
        steps_b = [
            ('5.1.1', 8, False),
            ('5.1.2', 7, True),   # kits_b[0] & kits_b[1] share this 64 KiB payload exclusively
            ('5.1.3', 6, False),
            ('5.1.4', 1, False),
        ]
        kits_b, dest_b = self._promote_kits(steps_b)
        self.assertEqual((kits_b[0] / 'lib/payload.py').lstat().st_nlink, 2)
        self.assertEqual((kits_b[1] / 'lib/payload.py').lstat().st_nlink, 2)
        excl_alloc = (kits_b[0] / 'lib/payload.py').lstat().st_blocks * 512
        self.stamp(dest_b / 'release.json', 2)
        doc_b = json.loads((dest_b / 'release.json').read_text())
        self.tx = types.SimpleNamespace(
            role='edge', to_version=doc_b['version'], manifest_sha256=doc_b['manifest_digest'],
            started_at='2027-01-14T00:00:00+00:00', status='complete', config_reconciled=True,
        )
        with patch.dict(om_core.LOCKS, {'edge-nginx': str(self.root / 'edge.lock')}), \
             patch.object(r.subprocess, 'run', side_effect=self._isolated_remove):
            rep_b = self.prune()
        self.assertEqual(rep_b['blocked'], [], rep_b)
        self.assertEqual([row['path'] for row in rep_b['removed']], [str(kits_b[0]), str(kits_b[1])])
        # First unlink does not free the shared inode; second unlink frees it ONCE (not 0, not 2x).
        self.assertLess(rep_b['removed'][0]['bytes'], excl_alloc)
        self.assertGreaterEqual(rep_b['removed'][1]['bytes'], excl_alloc)
        self.assertLess(rep_b['bytes_removed'], 2 * excl_alloc)
        self.assertGreaterEqual(rep_b['bytes_removed'], excl_alloc)

        # Scenario C: independent change to the second hard-linked excess kit during prune is STILL caught.
        for p in list(self.base.iterdir()):
            import shutil
            shutil.rmtree(p)
        kits_c, dest_c = self._promote_kits(steps)
        self.stamp(dest_c / 'release.json', 2)
        doc_c = json.loads((dest_c / 'release.json').read_text())
        self.tx = types.SimpleNamespace(
            role='edge', to_version=doc_c['version'], manifest_sha256=doc_c['manifest_digest'],
            started_at='2027-01-14T00:00:00+00:00', status='complete', config_reconciled=True,
        )
        extra_link = self.root / 'independent-extra-link'
        orig_recheck = r._recheck_candidate
        tampered_c = []

        def tamper_after_first(path, *args, **kwargs):
            if path == kits_c[1] and not tampered_c:
                # Independent link created on the shared inode after kit-0 unlink!
                os.link(kits_c[1] / 'lib/payload.py', extra_link)
                tampered_c.append(path)
            return orig_recheck(path, *args, **kwargs)

        with patch.dict(om_core.LOCKS, {'edge-nginx': str(self.root / 'edge.lock')}), \
             patch.object(r.subprocess, 'run', side_effect=self._isolated_remove), \
             patch.object(r, '_recheck_candidate', side_effect=tamper_after_first):
            rep_c = self.prune()
        self.assertEqual([row['path'] for row in rep_c['removed']], [str(kits_c[0])])
        self.assertTrue(kits_c[1].is_dir())
        self.assertTrue(any(item['path'] == str(kits_c[1]) for item in rep_c['blocked']), rep_c)

    def test_mounted_or_in_use_excess_edge_kit_records_durable_hold_without_coarse_holds(self):
        import om_core
        import om_release as rel
        import io

        steps = [
            ('5.2.1', 9, False),
            ('5.2.2', 8, False),
            ('5.2.3', 7, False),
            ('5.2.4', 6, False),
            ('5.2.5', 1, False),
        ]
        kits, dest = self._promote_kits(steps)
        # The first three kits are excess; the active transaction's backup is the undo.
        self.stamp(dest / 'release.json', 2)
        doc = json.loads((dest / 'release.json').read_text())
        record = self.root / 'release-update-status.json'
        tx = rel.Transaction(
            id='3' * 32, role='dev', started_at='2027-01-14T00:00:00+00:00',
            status='complete', to_version=doc['version'], manifest_sha256=doc['manifest_digest'],
            config_reconciled=True, pending_activation_unknown=False,
        )
        tx.save(record)

        # Excess kits[0] is mounted; excess kits[1] has an inode held by a live process;
        # Excess kits[2] is clean. The already retained undo is also mounted.
        held_inode = (kits[1] / 'lib/payload.py').lstat()
        self.mounts.return_value = {'/', str(kits[0]), str(kits[3])}
        self.uses.return_value = {(held_inode.st_dev, held_inode.st_ino)}

        with patch.dict(om_core.LOCKS, {'edge-nginx': str(self.root / 'edge.lock')}), \
             patch.object(r.subprocess, 'run', side_effect=self._isolated_remove), \
             patch.object(rel, 'RECORD', record), \
             patch('sys.stderr', new_callable=io.StringIO) as err:
            rel.record_rollback_retention(tx, dest, self.base)

        saved = rel.Transaction.load(record)
        self.assertEqual(saved.rollback_retention['removed'], [str(kits[2])])
        self.assertFalse(kits[2].exists())
        self.assertTrue(kits[0].is_dir())
        self.assertTrue(kits[1].is_dir())
        self.assertTrue(all(p.is_dir() for p in kits[3:]))
        blocked_paths = {item['path'] for item in saved.rollback_retention['blocked']}
        self.assertEqual(blocked_paths, {str(kits[0]), str(kits[1])})
        self.assertNotIn(str(kits[3]), blocked_paths)
        self.assertIn(str(kits[0]), err.getvalue())
        self.assertIn(str(kits[1]), err.getvalue())

        # Guard cross-device mount race directly on a candidate root appearing after _mounts().
        extra = self.backup('kit', 10)
        self.mounts.return_value = {'/'}
        self.uses.return_value = set()
        orig_lstat = pathlib.Path.lstat

        def cross_dev_lstat(path):
            info = orig_lstat(path)
            if path == extra:
                return types.SimpleNamespace(
                    st_mode=info.st_mode, st_ino=info.st_ino, st_dev=info.st_dev + 99,
                    st_nlink=info.st_nlink, st_uid=info.st_uid, st_gid=info.st_gid,
                    st_size=info.st_size, st_atime_ns=info.st_atime_ns,
                    st_mtime_ns=info.st_mtime_ns, st_ctime_ns=info.st_ctime_ns,
                    st_blocks=info.st_blocks,
                )
            return info

        self.tx = tx
        with patch.dict(om_core.LOCKS, {'edge-nginx': str(self.root / 'edge.lock')}), \
             patch.object(r.subprocess, 'run', side_effect=self._isolated_remove), \
             patch.object(pathlib.Path, 'lstat', cross_dev_lstat):
            race_rep = self.prune()
        self.assertTrue(extra.is_dir())
        self.assertEqual({row['path'] for row in race_rep['removed']}, {str(kits[0]), str(kits[1])})
        self.assertTrue(any(item['path'] == str(extra) for item in race_rep['blocked']), race_rep)

        # Guard Pass 2 mount/process race appearing between discovery and removal.
        race_kit = self.backup('kit', 11)
        self.mounts.side_effect = [{'/'}, {'/', str(race_kit)}]
        with patch.dict(om_core.LOCKS, {'edge-nginx': str(self.root / 'edge.lock')}), \
             patch.object(r.subprocess, 'run', side_effect=self._isolated_remove):
            pass2_rep = self.prune()
        self.mounts.side_effect = None
        self.assertTrue(race_kit.is_dir())
        self.assertTrue(any(item['path'] == str(race_kit) and 'Mounted' in item['reason']
                            for item in pass2_rep['blocked']), pass2_rep)

    def test_edge_shared_inode_xattr_and_ctime_tamper_after_first_unlink_holds_second_kit(self):
        import om_core
        import time as _time

        steps = [
            ('5.4.1', 8, False),
            ('5.4.2', 7, True),
            ('5.4.3', 6, True),
            ('5.4.4', 1, True),
        ]
        # Subcase 1: xattr modified on shared inode after kits[0] unlink, while nlink matches.
        kits, dest = self._promote_kits(steps)
        self.stamp(dest / 'release.json', 2)
        doc = json.loads((dest / 'release.json').read_text())
        self.tx = types.SimpleNamespace(
            role='edge', to_version=doc['version'], manifest_sha256=doc['manifest_digest'],
            started_at='2027-01-14T00:00:00+00:00', status='complete', config_reconciled=True,
        )
        orig_recheck = r._recheck_candidate
        tampered = []

        def xattr_tamper_before_second(path, *args, **kwargs):
            if path == kits[1] and not tampered:
                os.setxattr(kits[1] / 'lib/payload.py', 'user.tamper', b'changed')
                tampered.append(path)
            return orig_recheck(path, *args, **kwargs)

        with patch.dict(om_core.LOCKS, {'edge-nginx': str(self.root / 'edge.lock')}), \
             patch.object(r.subprocess, 'run', side_effect=self._isolated_remove), \
             patch.object(r, '_recheck_candidate', side_effect=xattr_tamper_before_second):
            rep = self.prune()
        self.assertEqual([row['path'] for row in rep['removed']], [str(kits[0])])
        self.assertTrue(kits[1].is_dir(), 'Independently xattr-modified second kit must not be removed')
        self.assertTrue(any(item['path'] == str(kits[1]) for item in rep['blocked']), rep)

        # Subcase 2: xattr added and removed (same nlink, same xattrs, forward ctime) after kits[0] unlink.
        for p in list(self.base.iterdir()):
            import shutil
            shutil.rmtree(p)
        kits2, dest2 = self._promote_kits(steps)
        self.stamp(dest2 / 'release.json', 2)
        doc2 = json.loads((dest2 / 'release.json').read_text())
        self.tx = types.SimpleNamespace(
            role='edge', to_version=doc2['version'], manifest_sha256=doc2['manifest_digest'],
            started_at='2027-01-14T00:00:00+00:00', status='complete', config_reconciled=True,
        )
        tampered2 = []

        def ctime_only_tamper_before_second(path, *args, **kwargs):
            if path == kits2[1] and not tampered2:
                target = kits2[1] / 'lib/payload.py'
                before_ct = target.lstat().st_ctime_ns
                # Wait past one coarse tick so ctime strictly advances while nlink/mode/xattrs return identical.
                for _ in range(20):
                    _time.sleep(0.01)
                    os.setxattr(target, 'user.transient', b'1')
                    os.removexattr(target, 'user.transient')
                    if target.lstat().st_ctime_ns > before_ct:
                        break
                self.assertGreater(target.lstat().st_ctime_ns, before_ct)
                tampered2.append(path)
            return orig_recheck(path, *args, **kwargs)

        with patch.dict(om_core.LOCKS, {'edge-nginx': str(self.root / 'edge.lock')}), \
             patch.object(r.subprocess, 'run', side_effect=self._isolated_remove), \
             patch.object(r, '_recheck_candidate', side_effect=ctime_only_tamper_before_second):
            rep2 = self.prune()
        self.assertEqual([row['path'] for row in rep2['removed']], [str(kits2[0])])
        self.assertTrue(kits2[1].is_dir(), 'Forward ctime change after self-unlink must hold second kit')
        self.assertTrue(any(item['path'] == str(kits2[1]) for item in rep2['blocked']), rep2)

    def test_edge_isolated_mount_namespace_rejects_late_mount_bind_and_identity_change(self):
        import om_core

        steps = [
            ('5.5.1', 8, False),
            ('5.5.2', 7, False),
            ('5.5.3', 6, False),
            ('5.5.4', 1, False),
        ]
        kits, dest = self._promote_kits(steps)
        self.stamp(dest / 'release.json', 2)
        doc = json.loads((dest / 'release.json').read_text())
        self.tx = types.SimpleNamespace(
            role='edge', to_version=doc['version'], manifest_sha256=doc['manifest_digest'],
            started_at='2027-01-14T00:00:00+00:00', status='complete', config_reconciled=True,
        )
        # Simulated late bind mount on kits[0]/lib arriving AFTER parent Pass 1 and Pass 2 _mounts(),
        # caught inside the isolated private mount namespace before stock rm ever runs.
        mount_calls = [0]

        def late_isolated_mounts():
            mount_calls[0] += 1
            if mount_calls[0] == 3:  # 1=Pass1, 2=Pass2(kits[0]), 3=isolated check for kits[0]
                return {'/', str(kits[0] / 'lib')}
            return {'/'}

        self.mounts.side_effect = late_isolated_mounts
        with patch.dict(om_core.LOCKS, {'edge-nginx': str(self.root / 'edge.lock')}), \
             patch.object(r.subprocess, 'run', side_effect=self._isolated_remove) as runner:
            rep = self.prune()
        self.mounts.side_effect = None
        self.assertTrue((kits[0] / 'lib/payload.py').is_file(), 'Late descendant bind mount must remain untouched')
        self.assertTrue(any(item['path'] == str(kits[0]) and not item.get('incomplete') for item in rep['blocked']), rep)
        self.assertEqual([row['path'] for row in rep['removed']], [str(kits[1])])
        # Verify unshare --mount --propagation private wrapper was invoked for both edge kit operands.
        self.assertEqual(runner.call_count, 2)
        for call in runner.call_args_list:
            self.assertEqual(call.args[0][:6], ['/usr/bin/unshare', '--mount', '--propagation', 'private',
                                                '/usr/bin/python3', '-I'])

        # Direct fail-closed checks on _remove_isolated: shared ns, operand dev/ino mismatch, census failure.
        info = kits[0].lstat()
        rm_mock = Mock()
        with patch.object(r.os, 'readlink', return_value='mnt:[1000]'):
            with self.assertRaisesRegex(ValueError, 'private mount namespace'):
                r._remove_isolated(kits[0], info.st_dev, info.st_ino, rm_runner=rm_mock)
        with patch.object(r.os, 'readlink', side_effect=lambda p: 'mnt:[2]' if 'self' in str(p) else 'mnt:[1]'):
            with self.assertRaisesRegex(ValueError, 'operand changed'):
                r._remove_isolated(kits[0], info.st_dev, info.st_ino + 1, rm_runner=rm_mock)
            self.mounts.side_effect = ValueError('Mount inventory is incomplete.')
            with self.assertRaises(ValueError):
                r._remove_isolated(kits[0], info.st_dev, info.st_ino, rm_runner=rm_mock)
            self.mounts.side_effect = None
        rm_mock.assert_not_called()
        self.assertTrue((kits[0] / 'lib/payload.py').is_file())


class RetentionFixtures(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.base = pathlib.Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.releases = self.base / 'orca/releases'
        self.releases.mkdir(parents=True)
        self.verify = self.base / 'verify'
        self.verify.mkdir(mode=0o700)
        self.stack.enter_context(patch.object(r, 'VERIFY_BASE', self.verify))
        self.stack.enter_context(patch.object(u, 'ROOT', self.releases.parent))
        self.staging = self.base / 'orca-staging'
        self.stack.enter_context(patch.object(u, 'STAGING', self.staging))
        self.stack.enter_context(patch.object(r.os, 'geteuid', return_value=0))
        self.stack.enter_context(patch.object(r, 'ROOT_UID', os.getuid()))
        # Fixtures are owned by the test runner; root ownership has separate unit coverage.
        def directory(path, **kwargs):
            path = pathlib.Path(path)
            if path.is_symlink() or any(p.is_symlink() for p in path.parents) or not path.is_dir():
                raise ValueError('unsafe fixture directory')
            if not path.is_relative_to(self.base):
                raise AssertionError('fixture escaped: ' + str(path))
            return path.lstat()
        self.stack.enter_context(patch.object(r, '_safe_directory', side_effect=directory))
        self.mounts = self.stack.enter_context(patch.object(r, '_mounts', return_value={'/'}))
        self.processes = self.stack.enter_context(patch.object(r, '_process_paths', return_value=set()))
        self.stack.enter_context(patch.object(u, '_MANAGEMENT_DEPTH', 1))
        self.stack.enter_context(patch.object(u, '_UPDATING', True))
        self.current = 'v1.4.10'
        self.journal = {'phase': 'accepted', 'selected': {'version': self.current},
                        'acceptance': {'server': 'PASS', 'runtime': {'version': self.current}}}
        self.read = self.stack.enter_context(patch.object(u, 'read_journal', side_effect=lambda: self.journal))
        self.installed = self.stack.enter_context(patch.object(u, 'installed', side_effect=lambda: {
            'version': self.current, 'runtime': {'version': self.current}, 'release': str(self.releases / self.current)}))
        self.stack.enter_context(patch.object(u, 'launchers', return_value={}))
        self.links = self.stack.enter_context(patch.object(r, '_orca_links', return_value={str(self.releases / self.current)}))
        self.stack.enter_context(patch.object(u, '_effect_check'))
        self.removals = []
        def remove(argv, **kwargs):
            self.assertEqual(argv[:4], ['/usr/bin/rm', '-rf', '--one-file-system', '--'])
            path = pathlib.Path(argv[4])
            self.assertIn(path.parent, (self.releases, self.verify))
            self.assertTrue(path.is_relative_to(self.base))
            self.removals.append(path)
            # No shell or privileged rm: emulate the child on disposable fixtures only.
            import shutil
            shutil.rmtree(path)
            return subprocess.CompletedProcess(argv, 0)
        self.rm = self.stack.enter_context(patch.object(r.subprocess, 'run', side_effect=remove))
        self.fd = os.open(self.verify / '.retention.lock', os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, self.fd)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        self.stack.enter_context(patch.object(r, '_verify_lock', return_value=None))

    def release(self, version):
        path = self.releases / version
        updater_tests.ReleaseTests().make_release(path, version.removeprefix('v'))
        return path

    def root(self, day, role='dev', **changes):
        commit = 'a' * 40
        path = self.verify / ('repro-' + commit[:12] + '-' + role + '-' + str(day))
        (path / 'evidence').mkdir(parents=True)
        result = {'commit': commit, 'role': role, 'verdict': 'PASS',
                  'started': f'2026-10-{day:02d}T00:00:00+00:00',
                  'finished': f'2026-10-{day:02d}T01:00:00+00:00',
                  'retention': {'finished': True, 'published': True, 'keep': False}}
        result.update(changes)
        (path / 'evidence/result.json').write_text(json.dumps(result))
        (path / 'data').write_bytes(b'x' * 8192)
        return path

    def test_orca_dry_run_names_and_sizes_then_bounded_removal(self):
        old = self.release('v1.4.2')
        prior = self.release('v1.4.9')
        current = self.release(self.current)
        newer = self.release('v1.4.11')
        unknown = self.releases / 'rollback-copy'
        unknown.mkdir()
        dry = r.prune_orca_after_update(apply=False)
        self.assertEqual([row['path'] for row in dry['would_remove']], [str(old)])
        self.assertGreater(dry['would_remove'][0]['bytes'], 0)
        self.assertIn(str(old), r.report_text(dry))
        self.assertIn('allocated bytes', r.report_text(dry))
        self.assertEqual(dry['bytes_removed'], 0)
        self.rm.assert_not_called()
        result = r.prune_orca_after_update()
        self.assertEqual(self.removals, [old])
        self.assertGreater(result['bytes_removed'], 0)
        self.assertTrue(all(p.exists() for p in (prior, current, newer, unknown)))

    def test_verify_dry_run_keeps_newest_per_role_then_removes_old_finished_only(self):
        older = [self.root(1, role) for role in ('dev', 'edge')]
        latest = [self.root(2, role) for role in ('dev', 'edge')]
        held = [self.root(3, verdict='FAIL'), self.root(4, retention=None),
                self.root(5, retention={'finished': True, 'published': True, 'keep': True}),
                self.root(6, retention={'finished': True, 'published': False, 'keep': False})]
        dry = r.prune_test_roots(self.fd, apply=False)
        self.assertEqual({row['path'] for row in dry['would_remove']}, set(map(str, older)))
        self.assertTrue(all(row['bytes'] > 0 for row in dry['would_remove']))
        self.assertIn('would remove', r.report_text(dry))
        self.rm.assert_not_called()
        result = r.prune_test_roots(self.fd)
        self.assertEqual(set(self.removals), set(older))
        self.assertTrue(all(p.exists() for p in latest + held))
        self.assertGreater(result['bytes_removed'], 0)

    def test_incomplete_checks_remove_nothing_for_both_triggers(self):
        self.release('v1.4.1')
        self.release('v1.4.9')
        self.release(self.current)
        self.root(1)
        self.root(2)
        for trigger in (r.prune_orca_after_update, lambda **kw: r.prune_test_roots(self.fd, **kw)):
            for source in (self.mounts, self.processes):
                for apply in (False, True):
                    with self.subTest(trigger=trigger, source=source, apply=apply):
                        source.side_effect = PermissionError('unreadable')
                        result = trigger(apply=apply)
                        self.assertTrue(result['blocked'])
                        self.assertEqual(result['bytes_removed'], 0)
                        self.rm.assert_not_called()
                        source.side_effect = None

    def test_unaccepted_or_unlocked_orca_update_cannot_prune(self):
        for phase in ('stopping', 'rollback-failed', 'rolled-back'):
            self.journal['phase'] = phase
            self.assertTrue(r.prune_orca_after_update()['blocked'])
        self.journal['phase'] = 'accepted'
        for flag in ('_MANAGEMENT_DEPTH', '_UPDATING'):
            with patch.object(u, flag, False):
                self.assertTrue(r.prune_orca_after_update()['blocked'])
        self.rm.assert_not_called()

    def test_changed_running_invocation_is_not_the_accepted_update(self):
        self.release('v1.4.1')
        self.release('v1.4.9')
        self.release(self.current)
        self.journal['acceptance']['runtime'] = {'version': self.current, 'invocation_id': 'different'}
        self.assertTrue(r.prune_orca_after_update()['blocked'])
        self.rm.assert_not_called()

    def test_mounts_processes_links_and_uncertain_identity_keep_candidates(self):
        old = self.release('v1.4.1')
        self.release('v1.4.9')
        self.release(self.current)
        for source in (self.mounts, self.processes, self.links):
            source.return_value = {str(old / 'orca-ide')}
            self.assertFalse(r.prune_orca_after_update()['removed'])
            source.return_value = set()
        (old / 'resources/app.asar').unlink()
        self.assertFalse(r.prune_orca_after_update()['removed'])
        self.rm.assert_not_called()

    def test_symlink_and_external_target_survive(self):
        outside = self.base / 'outside'
        outside.mkdir()
        (outside / 'keep').write_text('unique')
        (self.verify / ('repro-' + 'a'*12 + '-dev-linked')).symlink_to(outside)
        (self.releases / 'v1.4.1').symlink_to(outside)
        r.prune_test_roots(self.fd)
        r.prune_orca_after_update()
        self.assertEqual((outside / 'keep').read_text(), 'unique')
        self.rm.assert_not_called()

    def test_partial_remove_never_claims_freed_bytes(self):
        self.root(1)
        self.root(2)
        self.rm.side_effect = None
        self.rm.return_value = subprocess.CompletedProcess([], 1)
        result = r.prune_test_roots(self.fd)
        self.assertEqual(result['bytes_removed'], 0)
        self.assertTrue(result['blocked'])
        self.assertEqual(len(list(self.verify.glob('repro-*'))), 2)

    def test_mount_or_process_appearing_during_inspection_blocks_removal(self):
        old = self.root(1)
        self.root(2)
        for source in (self.mounts, self.processes):
            source.side_effect = [set(), {str(old / 'data')}]
            self.assertFalse(r.prune_test_roots(self.fd)['removed'])
            source.side_effect = None
        self.rm.assert_not_called()


    def test_finished_root_with_gnupg_socket_and_fifo_converges(self):
        old = self.root(1)
        self.root(2)
        gnupg = old / 'a/etc/pacman.d/gnupg'
        gnupg.mkdir(parents=True)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        sock.bind(str(gnupg / 'S.gpg-agent'))
        os.mkfifo(gnupg / 'fifo')
        dry = r.prune_test_roots(self.fd, apply=False)
        self.assertEqual([item['path'] for item in dry['would_remove']], [str(old)])
        self.assertGreater(dry['would_remove'][0]['bytes'], 0)
        self.rm.assert_not_called()
        result = r.prune_test_roots(self.fd)
        self.assertEqual([item['path'] for item in result['removed']], [str(old)])
        self.assertFalse(old.exists())
        self.assertEqual(self.rm.call_args.kwargs['pass_fds'], (self.fd,))

    def test_unreadable_candidate_does_not_block_other_finished_roots(self):
        broken, good = self.root(1), self.root(2)
        self.root(3)
        original = r._tree
        def tree(path, *args, **kwargs):
            if path == broken:
                raise PermissionError('unreadable tree')
            return original(path, *args, **kwargs)
        with patch.object(r, '_tree', side_effect=tree):
            result = r.prune_test_roots(self.fd)
        self.assertEqual([item['path'] for item in result['removed']], [str(good)])
        self.assertTrue(broken.exists())
        self.assertIn(str(broken), {item['path'] for item in result['blocked']})

    def test_orca_special_files_remain_protected(self):
        old = self.release('v1.4.1')
        self.release('v1.4.9')
        self.release(self.current)
        os.mkfifo(old / 'fifo')
        self.assertTrue(r.prune_orca_after_update()['blocked'])
        self.rm.assert_not_called()

    def test_truncated_orca_package_does_not_block_eligible_peer(self):
        malformed = self.release('v1.4.1')
        (malformed / 'resources/app.asar').write_bytes(b'truncated')
        good = self.release('v1.4.2')
        self.release('v1.4.9')
        self.release(self.current)
        result = r.prune_orca_after_update()
        self.assertEqual([item['path'] for item in result['removed']], [str(good)])
        self.assertTrue(malformed.exists())

    def test_launcher_and_execstart_dependencies_from_fixtures(self):
        older = self.release('v1.4.1')
        current = self.release(self.current)
        (self.releases.parent / 'current').symlink_to(current)
        launcher = self.base / 'launcher'
        launcher.symlink_to(older / 'orca-ide')
        wrapper = self.base / 'orca-serve-start'
        wrapper.write_text('exec "${init[@]}" /opt/orca/current/AppRun "${args[@]}"')
        with patch.object(u, 'launchers', return_value={launcher: ''}), \
             patch.object(pathlib.Path, 'glob', return_value=[]), \
             patch.object(r, 'SERVE_WRAPPER', wrapper), \
             patch.object(u, 'capture', return_value=(0, '{ path=' + str(wrapper) + ' ; }')) as capture:
            dependencies = ORCA_LINKS(u)
            self.assertTrue(r._overlaps(older, dependencies))
            self.assertTrue(r._overlaps(current, dependencies))
            capture.return_value = (0, '{ path=' + str(older / 'orca-ide') + ' ; }')
            self.assertTrue(r._overlaps(older, ORCA_LINKS(u)))
            capture.return_value = (1, '')
            with self.assertRaises(ValueError):
                ORCA_LINKS(u)
            capture.return_value = (0, '{ path=' + str(wrapper) + ' ; }')
            wrapper.write_text('exec /unknown')
            with self.assertRaises(ValueError):
                ORCA_LINKS(u)
            launcher.unlink()
            launcher.write_text('not a symlink')
            with self.assertRaises(ValueError):
                ORCA_LINKS(u)

    def test_malformed_metadata_kept_without_blocking_finished_peers(self):
        malformed = self.root(1)
        (malformed / 'evidence/result.json').write_text('[]')
        good = self.root(2)
        self.root(3)
        result = r.prune_test_roots(self.fd)
        self.assertEqual([item['path'] for item in result['removed']], [str(good)])
        self.assertTrue(malformed.exists())

    def test_kept_root_does_not_get_an_expensive_tree_walk(self):
        newest = self.root(1)
        with patch.object(r, '_tree', side_effect=AssertionError('unnecessary traversal')) as tree:
            result = r.prune_test_roots(self.fd)
        tree.assert_not_called()
        self.assertEqual([item['path'] for item in result['kept']], [str(newest)])

    def test_interrupted_rm_reports_exact_partial_path(self):
        old = self.root(1)
        self.root(2)
        self.rm.side_effect = KeyboardInterrupt()
        result = r.prune_test_roots(self.fd)
        self.assertEqual(result['blocked'][-1]['path'], str(old))
        self.assertEqual(result['bytes_removed'], 0)

    def test_process_inode_alias_keeps_a_candidate(self):
        old = self.root(1)
        self.root(2)
        info = (old / 'data').stat()
        self.processes.return_value = {(info.st_dev, info.st_ino)}
        self.assertFalse(r.prune_test_roots(self.fd)['removed'])
        self.rm.assert_not_called()

    def test_wrong_role_commit_time_or_marker_keeps_uncertain_roots(self):
        held = [self.root(1, commit='b'*40), self.root(2, role='edge', finished='invalid'),
                self.root(3, role='dev', retention={'finished': 1, 'published': True, 'keep': False})]
        self.root(4)
        self.assertFalse(r.prune_test_roots(self.fd)['removed'])
        self.assertTrue(all(p.exists() for p in held))
        self.rm.assert_not_called()


class PrimitiveTests(unittest.TestCase):
    def test_protected_storage_refuses_owner_writable_or_symlink_directory(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d)
            path.chmod(0o777)
            with self.assertRaises(ValueError):
                r._safe_directory(path)
            link = path / 'link'
            link.symlink_to(path)
            with self.assertRaises(ValueError):
                r._safe_directory(link)

    def test_lock_rejects_different_file_and_held_lock(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            fd = os.open(base / '.retention.lock', os.O_RDWR | os.O_CREAT, 0o600)
            other = os.open(base / 'other', os.O_RDWR | os.O_CREAT, 0o600)
            try:
                with patch.object(r, 'VERIFY_BASE', base):
                    with self.assertRaises(ValueError):
                        r._verify_lock(other)
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    contender = os.open(base / '.retention.lock', os.O_RDWR)
                    try:
                        with self.assertRaises((ValueError, BlockingIOError)):
                            r._verify_lock(contender)
                    finally:
                        os.close(contender)
            finally:
                os.close(fd)
                os.close(other)

    def test_external_hardlink_allocation_is_not_counted_as_freed(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            root = base / 'root'
            root.mkdir()
            source = base / 'outside'
            source.write_bytes(b'x' * 8192)
            os.link(source, root / 'alias')
            self.assertEqual(r._tree(root)[1], root.stat().st_blocks * 512)
            source.unlink()
            self.assertEqual(r._tree(root)[1], (root.stat().st_blocks + (root / 'alias').stat().st_blocks) * 512)

    def test_mount_inventory_rejects_incomplete_data_and_tracks_bind_source(self):
        lines = ('1 0 8:1 / / rw - ext4 /dev/root rw\n'
                 '2 1 8:1 /home/.om-verify/repro-example /mnt rw - ext4 /dev/root rw\n')
        with patch.object(pathlib.Path, 'read_text', return_value=lines):
            self.assertIn('/home/.om-verify/repro-example', r._mounts())
        for text in ('', 'partial', '2 1 8:1 / /mnt rw - ext4 /dev/root rw\n'):
            with patch.object(pathlib.Path, 'read_text', return_value=text), self.assertRaises(ValueError):
                r._mounts()

    def test_malformed_status_reports_unavailable(self):
        with patch.object(u, 'public_state', return_value=['malformed']):
            self.assertEqual(r.status()['last_orca_update'], {'state': 'unavailable'})

    def test_status_reports_policy_and_last_prune_without_pruning(self):
        last = {'bytes_removed': 4096, 'removed': [{'path': '/opt/orca/releases/v1.2.3', 'bytes': 4096}]}
        with patch.object(u, 'public_state', return_value={'retention': last}):
            result = r.status()
        self.assertEqual(result['last_orca_update'], last)
        self.assertIn('verified update', result['orca'])
        self.assertIn('successful verify all', result['test_roots'])


    def test_process_census_tracks_fds_maps_socket_paths_and_permission_failures(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            proc = base / 'proc'
            process = proc / '123'
            for name in ('fd', 'ns', 'net'):
                (process / name).mkdir(parents=True, exist_ok=True)
            (process / 'stat').write_text('123 (fake) ' + ' '.join(['S'] + ['0']*18 + ['42']))
            (process / 'ns/net').write_text('namespace fixture')
            resource = base / 'resource'
            resource.write_text('mapped/open fixture')
            for name in ('cwd', 'root', 'exe', 'fd/3'):
                (process / name).symlink_to(resource)
            maps = process / 'maps'
            maps.write_text('1000-2000 r--p 0000 08:01 12345 /alias/mapped\n')
            unix = process / 'net/unix'
            unix.write_text('Num RefCount Protocol Flags Type St Inode Path\n'
                            '0000: 0002 0 0 0001 01 777 /retention/S.gpg-agent\n')
            with patch.object(r, 'PROC', proc):
                paths = r._process_paths()
                self.assertIn(str(resource), paths)
                self.assertIn((resource.stat().st_dev, resource.stat().st_ino), paths)
                self.assertIn('/alias/mapped', paths)
                self.assertIn((os.makedev(8, 1), 12345), paths)
                self.assertIn('/retention/S.gpg-agent', paths)
                original = pathlib.Path.read_text
                def denied(path, *args, **kwargs):
                    if path == maps:
                        raise PermissionError('maps denied')
                    return original(path, *args, **kwargs)
                with patch.object(pathlib.Path, 'read_text', denied), self.assertRaises(ValueError):
                    r._process_paths()
                unix.write_text('')
                with self.assertRaises(ValueError):
                    r._process_paths()

    def test_metadata_reader_rejects_links_multiple_links_size_and_owner(self):
        with tempfile.TemporaryDirectory() as d, patch.object(r, 'ROOT_UID', os.getuid()), \
             patch.object(r, '_safe_directory'):
            base = pathlib.Path(d)
            record = base / 'result.json'
            record.write_text('{"fixture": true}')
            self.assertEqual(r._read_json(record), {'fixture': True})
            alias = base / 'alias'
            alias.symlink_to(record)
            with self.assertRaises(OSError):
                r._read_json(alias)
            alias.unlink()
            os.link(record, alias)
            with self.assertRaises(ValueError):
                r._read_json(record)
            alias.unlink()
            with patch.object(r.os, 'fstat', return_value=Mock(
                    st_mode=stat.S_IFREG | 0o600, st_uid=os.getuid() + 1, st_nlink=1)), \
                 self.assertRaises(ValueError):
                r._read_json(record)
            record.write_text(' ' * (2*1024**2 + 1))
            with self.assertRaises(ValueError):
                r._read_json(record)

    def test_source_helper_refuses_direct_execution_before_any_prune(self):
        result = subprocess.run([sys.executable, '-I', str(support.ROOT / 'kit/lib/om_retention.py'), '0'],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Use the installed retention helper.', result.stderr)


class DiskHygieneAndRollbackTests(unittest.TestCase):
    def test_orca_staging_pruner_keeps_newest_two_and_skips_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            staging = base / 'orca-update'
            staging.mkdir()
            outside = base / 'outside'
            outside.mkdir()
            (outside / 'keep.txt').write_text('precious')
            dirs = []
            for idx in range(5):
                d = staging / f'tx-{idx}'
                d.mkdir()
                (d / 'AppRun').write_bytes(b'x' * 4096)
                mtime = 1_700_000_000 + idx * 100
                os.utime(d, (mtime, mtime))
                dirs.append(d)
            link = staging / 'symlink-dir'
            link.symlink_to(outside)

            dry = r.prune_orca_staging(staging, keep=2, apply=False)
            self.assertEqual({row['path'] for row in dry['would_remove']}, {str(d) for d in dirs[:3]})
            self.assertEqual(dry['bytes_removed'], 0)
            self.assertTrue(all(d.exists() for d in dirs))

            res = r.prune_orca_staging(staging, keep=2, apply=True)
            self.assertEqual({row['path'] for row in res['removed']}, {str(d) for d in dirs[:3]})
            self.assertGreater(res['bytes_removed'], 0)
            self.assertTrue(dirs[3].exists() and dirs[4].exists())
            self.assertFalse(any(d.exists() for d in dirs[:3]))
            self.assertTrue(link.is_symlink() and (outside / 'keep.txt').read_text() == 'precious')

    def test_daily_user_hygiene_allow_list_and_strict_protections(self):
        now = 1_790_000_000.0
        old_8d = now - 8 * 86400
        old_35d = now - 35 * 86400
        old_2d = now - 2 * 86400
        recent_6h = now - 6 * 3600
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            tmp_dir = root / 'tmp'
            home.mkdir()
            tmp_dir.mkdir()

            # Protected trees that MUST NEVER be touched under any circumstance.
            protected_files = []
            for rel in (
                'evidence/agy-om/PLAN.md',
                'archive/os/memory.md',
                '.config/orca/orchestration.db',
                '.config/orca/codex-runtime-home/home/thread_history_1.sqlite',
                '.local/state/pod/0.21-old/context.json',
                'worktrees/os/active-task/dirty.py',
                'dev/os/README.md',
            ):
                p = home / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text('keep')
                os.utime(p, (old_35d, old_35d))
                protected_files.append(p)

            # Real `pod status --all --json` (`pod-objectives/v1`) fixture (F3).
            pod_json = json.dumps({
                'schema': 'pod-objectives/v1',
                'objectives': [
                    {
                        'objective': 'issue-520',
                        'repository': 'j3w1/os',
                        'worktree': str(home / 'worktrees/os/om-phone-520'),
                        'branch': 'orca/om-phone-520',
                        'run': 'run_e13032b77791',
                        'pr': None,
                        'target': 'main',
                        'opened': '2026-11-19T18:13:11Z',
                        'unaccepted': [
                            {'assignment': 'a47', 'task': 'task_646080ac7ff4', 'dispatch': 'ctx_abc123'},
                        ],
                    },
                ],
            })

            # 1. Installers: keep newest 2 per tool (orca-update has 4, claude has 3).
            orca_inst = []
            for idx in range(4):
                d = home / '.local/state/om/installers/orca-update' / f'tx-{idx}'
                d.mkdir(parents=True)
                (d / 'payload').write_bytes(b'o' * 4096)
                os.utime(d, (now - (4 - idx) * 3600, now - (4 - idx) * 3600))
                orca_inst.append(d)
            claude_inst = []
            for idx in range(3):
                f = home / '.local/state/om/installers/claude' / f'v{idx}.bin'
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(b'c' * 4096)
                os.utime(f, (now - (3 - idx) * 3600, now - (3 - idx) * 3600))
                claude_inst.append(f)

            # 2. Task caches: active-task (has worktree), issue-520 & om-phone-520 (open Pod objective with
            # missing worktree on disk!), orphan-task (safe to remove).
            task_active = home / '.cache/om/tasks/os/active-task'
            task_open_obj = home / '.cache/om/tasks/os/issue-520'
            task_open_wt = home / '.cache/om/tasks/os/om-phone-520'
            task_orphan = home / '.cache/om/tasks/os/orphan-task'
            for d in (task_active, task_open_obj, task_open_wt, task_orphan):
                d.mkdir(parents=True)
                (d / 'scratch.txt').write_text('scratch')

            # 3. Named one-off caches (>7d removed, <7d kept).
            old_cache = home / '.cache/om/tmp/stale.bin'
            new_cache = home / '.cache/om/tmp/fresh.bin'
            old_cache.parent.mkdir(parents=True)
            old_cache.write_bytes(b'a' * 4096)
            new_cache.write_bytes(b'b' * 4096)
            os.utime(old_cache, (old_8d, old_8d))
            os.utime(new_cache, (old_2d, old_2d))

            # 4. /tmp (#1269): >24h non-open file and temp dir removed; <24h file and orca-paste-* image kept;
            # open file, in-use worktree test dir (cwd/open fd under item), lock, socket, cc-socks,
            # claude-*, and codex-* session folders ALL kept.
            stale_tmp = tmp_dir / 'stale-user-file.txt'
            stale_tmp.write_bytes(b't' * 4096)
            os.utime(stale_tmp, (old_2d, old_2d))
            stale_dir = tmp_dir / 'tmp.stale-review.abc123'
            stale_dir.mkdir()
            stale_dir_child = stale_dir / 'output.log'
            stale_dir_child.write_bytes(b'd' * 4096)
            os.utime(stale_dir_child, (old_2d, old_2d))
            os.utime(stale_dir, (old_2d, old_2d))
            fresh_tmp = tmp_dir / 'fresh-user-file.txt'
            fresh_tmp.write_text('new')
            os.utime(fresh_tmp, (recent_6h, recent_6h))
            orca_paste = tmp_dir / 'orca-paste-12345.png'
            orca_paste.write_bytes(b'\x89PNG')
            os.utime(orca_paste, (recent_6h, recent_6h))
            open_file = tmp_dir / 'open-stale.log'
            open_file.write_text('still open')
            os.utime(open_file, (old_8d, old_8d))
            in_use_wt_dir = tmp_dir / 'worktree-test-run-42'
            (in_use_wt_dir / 'nested').mkdir(parents=True)
            in_use_fd = in_use_wt_dir / 'nested/active.log'
            in_use_fd.write_text('busy')
            os.utime(in_use_fd, (old_8d, old_8d))
            os.utime(in_use_wt_dir / 'nested', (old_8d, old_8d))
            os.utime(in_use_wt_dir, (old_8d, old_8d))
            lock_tmp = tmp_dir / 'om-full-gate.lock'
            lock_tmp.write_text('lock')
            os.utime(lock_tmp, (old_8d, old_8d))
            sock_tmp = tmp_dir / 'live.sock'
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(sock.close)
            sock.bind(str(sock_tmp))
            os.utime(sock_tmp, (old_8d, old_8d))
            # F1 regression: stale (>7d) /tmp/cc-socks dir containing a live bound socket and a .lock file.
            cc_socks = tmp_dir / 'cc-socks'
            cc_socks.mkdir()
            cc_sock_path = cc_socks / '2012426.sock'
            cc_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(cc_sock.close)
            cc_sock.bind(str(cc_sock_path))
            (cc_socks / 'daemon.lock').write_text('1')
            os.utime(cc_socks, (old_8d, old_8d))
            # F2 & #1269 regression: stale /tmp/claude-* and /tmp/codex-* kept without mocking /proc.
            claude_dir = tmp_dir / 'claude-1000'
            claude_dir.mkdir()
            (claude_dir / 'cwd').write_text('/home/j3w1')
            os.utime(claude_dir, (old_8d, old_8d))
            claude_file = tmp_dir / 'claude-temp.txt'
            claude_file.write_text('temp')
            os.utime(claude_file, (old_8d, old_8d))
            codex_dir = tmp_dir / 'codex-session-99'
            codex_dir.mkdir()
            (codex_dir / 'state').write_text('live')
            os.utime(codex_dir, (old_8d, old_8d))

            lsof_out = f'p100\nn{open_file}\np101\nn{in_use_fd}\n'

            # 5. Transcripts: >30d unreferenced removed; >30d referenced by real Pod run/task kept; <30d kept.
            tr_dir = home / '.local/state/claude/projects/dev'
            tr_dir.mkdir(parents=True)
            tr_old_unref = tr_dir / 'old-unref.jsonl'
            tr_old_ref_run = tr_dir / 'session-run_e13032b77791.jsonl'
            tr_old_ref_task = tr_dir / 'worker-task_646080ac7ff4.jsonl'
            tr_recent = tr_dir / 'recent.jsonl'
            for p, ts in ((tr_old_unref, old_35d), (tr_old_ref_run, old_35d),
                          (tr_old_ref_task, old_35d), (tr_recent, old_2d)):
                p.write_text('{"msg": 1}\n')
                os.utime(p, (ts, ts))

            res = r.daily_user_hygiene(
                home=home,
                tmp_dir=tmp_dir,
                now=now,
                apply=True,
                pod_runner=lambda: (0, pod_json),
                open_paths_runner=lambda: (0, lsof_out),
                mounts_reader=lambda: {'/'},
                gate_lock=root / 'free.lock',
                browser_test_checker=lambda: False,
            )

            # All protected trees survive untouched.
            for p in protected_files:
                self.assertTrue(p.exists(), f'Protected path was deleted: {p}')

            # Installers keep newest 2 per tool.
            self.assertFalse(orca_inst[0].exists() or orca_inst[1].exists())
            self.assertTrue(orca_inst[2].exists() and orca_inst[3].exists())
            self.assertFalse(claude_inst[0].exists())
            self.assertTrue(claude_inst[1].exists() and claude_inst[2].exists())

            # Task caches: active-task and BOTH open-Pod-objective keys survive; only orphan removed.
            self.assertTrue(task_active.exists())
            self.assertTrue(task_open_obj.exists())
            self.assertTrue(task_open_wt.exists())
            self.assertFalse(task_orphan.exists())

            # One-off caches: only >7d removed.
            self.assertFalse(old_cache.exists())
            self.assertTrue(new_cache.exists())

            # /tmp: stale non-open file and dir removed; recent, orca-paste-*, open, in-use worktree dir,
            # lock, socket, cc-socks, claude-*, codex-* all survive.
            self.assertFalse(stale_tmp.exists())
            self.assertFalse(stale_dir.exists())
            self.assertTrue(fresh_tmp.exists())
            self.assertTrue(orca_paste.exists())
            self.assertTrue(open_file.exists())
            self.assertTrue(in_use_wt_dir.exists() and in_use_fd.exists())
            self.assertTrue(lock_tmp.exists())
            self.assertTrue(sock_tmp.exists())
            self.assertTrue(cc_socks.exists() and cc_sock_path.exists() and (cc_socks / 'daemon.lock').exists())
            self.assertTrue(claude_dir.exists() and claude_file.exists())
            self.assertTrue(codex_dir.exists())

            # Transcripts: only unreferenced >30d removed; Pod-referenced transcripts survive.
            self.assertFalse(tr_old_unref.exists())
            self.assertTrue(tr_old_ref_run.exists())
            self.assertTrue(tr_old_ref_task.exists())
            self.assertTrue(tr_recent.exists())
            self.assertGreater(res['bytes_removed'], 0)
            self.assertGreater(res['areas']['tmp'], 0)

    def test_tmp_prune_fails_closed_on_lsof_error_and_caps_node_compile_cache(self):
        now = 1_790_000_000.0
        old_3d = now - 3 * 86400
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            tmp_dir = root / 'tmp'
            home.mkdir()
            tmp_dir.mkdir()

            stale = tmp_dir / 'old-file.txt'
            stale.write_bytes(b'x' * 4096)
            os.utime(stale, (old_3d, old_3d))

            # lsof failure keeps all /tmp entries (fail closed).
            fail_res = r.daily_user_hygiene(
                home=home, tmp_dir=tmp_dir, now=now, apply=True,
                open_objectives=set(), referenced_transcripts=set(),
                open_paths_runner=lambda: (1, ''),
                mounts_reader=lambda: {'/'},
                gate_lock=root / 'free.lock',
                browser_test_checker=lambda: False,
            )
            self.assertTrue(stale.exists())
            self.assertTrue(fail_res['blocked'])

            # node-compile-cache is capped by removing oldest non-open entries while keeping root dir.
            ncc = tmp_dir / 'node-compile-cache' / 'v26'
            ncc.mkdir(parents=True)
            entries = []
            for idx in range(4):
                f = ncc / f'chunk-{idx}'
                f.write_bytes(b'n' * 4096)
                os.utime(f, (old_3d + idx * 100, old_3d + idx * 100))
                entries.append(f)
            # Mark oldest file as open so it is skipped and the next oldest is pruned instead.
            lsof_out = f'p200\nn{entries[0]}\n'
            res = r.daily_user_hygiene(
                home=home, tmp_dir=tmp_dir, now=now, apply=True,
                open_objectives=set(), referenced_transcripts=set(),
                open_paths_runner=lambda: (0, lsof_out),
                mounts_reader=lambda: {'/'},
                gate_lock=root / 'free.lock',
                browser_test_checker=lambda: False,
                node_compile_cache_max_bytes=8192,
            )
            self.assertFalse(stale.exists())
            self.assertTrue((tmp_dir / 'node-compile-cache').is_dir())
            self.assertTrue(entries[0].exists())   # open file skipped
            self.assertFalse(entries[1].exists())  # pruned to reach cap
            self.assertFalse(entries[2].exists())  # pruned to reach cap
            self.assertTrue(entries[3].exists())   # newest kept within cap
            self.assertGreater(res['areas']['node_compile_cache'], 0)

    def test_tmp_prune_review_safety_regressions_a1_1_to_a1_4_and_a1_8(self):
        """Regressions for a1.1 (lsof filename chars), a1.2 (privilege/stderr), a1.3 (lock/pid/symlink descendants),
        a1.4 (mount/dev boundaries), and a1.8 (open empty subdir in node-compile-cache)."""
        now = 1_790_000_000.0
        old_3d = now - 3 * 86400
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            tmp_dir = root / 'tmp'
            tmp_dir.mkdir()

            # a1.1 / a2.1: filenames containing literal " -> ", " type=", and " (deleted)" are preserved when open.
            arrow_file = tmp_dir / 'report -> draft'
            type_file = tmp_dir / 'notes type=final'
            deleted_literal = tmp_dir / 'report (deleted)'
            for f in (arrow_file, type_file, deleted_literal):
                f.write_text('open')
                os.utime(f, (old_3d, old_3d))

            # a1.3: old dirs containing an old .lock, .pid, or symlink MUST be kept.
            dir_lock = tmp_dir / 'dir-with-lock'
            dir_lock.mkdir()
            (dir_lock / 'state.lock').write_text('1')
            os.utime(dir_lock / 'state.lock', (old_3d, old_3d))
            os.utime(dir_lock, (old_3d, old_3d))

            dir_pid = tmp_dir / 'dir-with-pid'
            dir_pid.mkdir()
            (dir_pid / 'svc.pid').write_text('123')
            os.utime(dir_pid / 'svc.pid', (old_3d, old_3d))
            os.utime(dir_pid, (old_3d, old_3d))

            outside = root / 'precious.txt'
            outside.write_text('keep')
            dir_sym = tmp_dir / 'dir-with-symlink'
            dir_sym.mkdir()
            (dir_sym / 'link').symlink_to(outside)
            os.utime(dir_sym, (old_3d, old_3d))

            # a1.4: old dir containing a bind mount point MUST be kept.
            dir_mount = tmp_dir / 'dir-with-mount'
            mount_child = dir_mount / 'worktree-bind'
            mount_child.mkdir(parents=True)
            os.utime(mount_child, (old_3d, old_3d))
            os.utime(dir_mount, (old_3d, old_3d))

            # a1.8: empty subdir held open as cwd inside node-compile-cache MUST NOT be rmdir'd;
            # non-open empty subdir IS removed.
            ncc_root = tmp_dir / 'node-compile-cache'
            open_empty = ncc_root / 'open-cwd'
            dead_empty = ncc_root / 'dead-empty'
            open_empty.mkdir(parents=True)
            dead_empty.mkdir(parents=True)
            big = dead_empty / 'chunk'
            big.write_bytes(b'x' * 8192)
            os.utime(big, (old_3d, old_3d))

            lsof_out = f'p10\nn{arrow_file}\np11\nn{type_file}\np13\nn{deleted_literal}\np12\nn{open_empty}\n'
            res = r.prune_tmp(
                tmp_dir=tmp_dir, owner_uid=os.geteuid(), now=now, apply=True,
                open_paths_runner=lambda: (0, lsof_out, ''),
                mounts_reader=lambda: {'/', str(mount_child)},
                node_compile_cache_max_bytes=1024,
            )
            self.assertTrue(arrow_file.exists())
            self.assertTrue(type_file.exists())
            self.assertTrue(deleted_literal.exists())
            self.assertTrue(dir_lock.exists() and (dir_lock / 'state.lock').exists())
            self.assertTrue(dir_pid.exists() and (dir_pid / 'svc.pid').exists())
            self.assertTrue(dir_sym.exists() and (dir_sym / 'link').is_symlink())
            self.assertTrue(dir_mount.exists() and mount_child.exists())
            self.assertTrue(open_empty.is_dir())
            self.assertFalse(dead_empty.exists())
            self.assertFalse(res['blocked'])

            # a1.2: fail closed on non-root default lsof, stderr diagnostics, or unreadable descriptor line.
            plain_stale = tmp_dir / 'plain-stale.txt'
            plain_stale.write_text('stale')
            os.utime(plain_stale, (old_3d, old_3d))
            with patch.object(r.os, 'geteuid', return_value=1000):
                nonroot = r.prune_tmp(tmp_dir=tmp_dir, owner_uid=os.getuid(), now=now, apply=True,
                                      mounts_reader=lambda: {'/'})
            self.assertTrue(nonroot['blocked'])
            self.assertTrue(plain_stale.exists())

            warn_res = r.prune_tmp(
                tmp_dir=tmp_dir, owner_uid=os.geteuid(), now=now, apply=True,
                open_paths_runner=lambda: (0, '', 'lsof: WARNING: Output information may be incomplete.\n'),
                mounts_reader=lambda: {'/'},
            )
            self.assertTrue(warn_res['blocked'])
            self.assertTrue(plain_stale.exists())

            perm_res = r.prune_tmp(
                tmp_dir=tmp_dir, owner_uid=os.geteuid(), now=now, apply=True,
                open_paths_runner=lambda: (0, 'p1\nn/proc/1/fd/3 (readlink: Permission denied)\n', ''),
                mounts_reader=lambda: {'/'},
            )
            self.assertTrue(perm_res['blocked'])
            self.assertTrue(plain_stale.exists())

            # a1.4: mount-inventory failure fails closed.
            mnt_err = r.prune_tmp(
                tmp_dir=tmp_dir, owner_uid=os.geteuid(), now=now, apply=True,
                open_paths_runner=lambda: (0, '', ''),
                mounts_reader=Mock(side_effect=ValueError('mountinfo unreadable')),
            )
            self.assertTrue(mnt_err['blocked'])
            self.assertTrue(plain_stale.exists())

    def test_weekly_cache_and_daily_task_guard_regressions_a1_5_a1_6_a1_7(self):
        """Regressions for a1.5 (hold gate lock throughout cleanup), a1.6 (fail-closed Playwright links/manifests),
        and a1.7 (daily_user_hygiene respects gate lock & browser test guard for task scratch)."""
        now = 1_790_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            cache = home / '.cache'
            (cache / 'npm').mkdir(parents=True)
            (cache / 'npm/blob').write_bytes(b'n' * 4096)

            # a1.5: lock file does not exist beforehand; weekly_cache_hygiene creates and holds it during pruning.
            lock_file = root / 'created-gate.lock'
            self.assertFalse(lock_file.exists())
            observed_locked = []

            def check_lock_held(argv):
                self.assertTrue(lock_file.exists())
                fd = os.open(lock_file, os.O_RDONLY)
                try:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        observed_locked.append(False)
                    except BlockingIOError:
                        observed_locked.append(True)
                finally:
                    os.close(fd)
                return 0, '', ''

            r.weekly_cache_hygiene(
                home=home, now=now, apply=True, gate_lock=lock_file,
                open_objectives=set(), browser_test_checker=lambda: False,
                cmd_runner=check_lock_held,
            )
            self.assertEqual(observed_locked, [True])

            # a1.6: empty link file, top-level JSON list, and malformed browser row all fail closed.
            for case, link_text, manifest in (
                ('empty-link', '', None),
                ('json-list', str(root / 'pw-list'), '[]'),
                ('bad-row', str(root / 'pw-bad'), json.dumps({'browsers': [{'name': 'chromium'}]})),
            ):
                with self.subTest(case=case):
                    sub_home = root / f'home-{case}'
                    pw_root = sub_home / '.cache/ms-playwright'
                    (pw_root / '.links').mkdir(parents=True)
                    (pw_root / '.links/ref').write_text(link_text)
                    if manifest is not None:
                        target = pathlib.Path(link_text)
                        target.mkdir(parents=True, exist_ok=True)
                        (target / 'browsers.json').write_text(manifest)
                    browser_dir = pw_root / 'chromium-1255'
                    browser_dir.mkdir(parents=True)
                    (browser_dir / 'bin').write_text('keep')
                    r.weekly_cache_hygiene(
                        home=sub_home, now=now, apply=True, gate_lock=root / f'lock-{case}',
                        open_objectives=set(), browser_test_checker=lambda: False,
                        cmd_runner=lambda argv: (0, '', ''),
                    )
                    self.assertTrue(browser_dir.exists(), f'{case}: Playwright browser should be kept fail-closed')

            # a1.7: daily_user_hygiene keeps orphaned task scratch while gate lock is held or browser test runs.
            task_orphan = cache / 'om/tasks/os/orphan-123'
            task_orphan.mkdir(parents=True)
            (task_orphan / 'scratch').write_text('keep')
            held_lock = root / 'held-daily.lock'
            held_lock.write_text('1')
            fd = os.open(held_lock, os.O_RDWR)
            self.addCleanup(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            r.daily_user_hygiene(
                home=home, tmp_dir=root / 'empty-tmp', now=now, apply=True,
                open_objectives=set(), active_worktrees=set(), referenced_transcripts=set(),
                gate_lock=held_lock, browser_test_checker=lambda: False, include_tmp=False,
            )
            self.assertTrue(task_orphan.exists())
            fcntl.flock(fd, fcntl.LOCK_UN)
            r.daily_user_hygiene(
                home=home, tmp_dir=root / 'empty-tmp', now=now, apply=True,
                open_objectives=set(), active_worktrees=set(), referenced_transcripts=set(),
                gate_lock=held_lock, browser_test_checker=lambda: True, include_tmp=False,
            )
            self.assertTrue(task_orphan.exists())

    def test_proc_open_paths_tracks_fds_cwd_maps_sockets_without_statting_targets_and_fails_closed(self):
        now = 1_790_000_000.0
        old_3d = now - 3 * 86400
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            tmp_dir = root / 'tmp'
            proc = root / 'proc'
            tmp_dir.mkdir()

            # Build stale /tmp items: open fd (literal " (deleted)"), cwd dir, mapped file, unix socket, and unreferenced stale file.
            open_literal = tmp_dir / 'report (deleted)'
            open_literal.write_text('open')
            os.utime(open_literal, (old_3d, old_3d))
            cwd_dir = tmp_dir / 'worktree-busy'
            cwd_dir.mkdir()
            (cwd_dir / 'file').write_text('busy')
            os.utime(cwd_dir / 'file', (old_3d, old_3d))
            os.utime(cwd_dir, (old_3d, old_3d))
            mapped_file = tmp_dir / 'mapped.bin'
            mapped_file.write_bytes(b'm' * 4096)
            os.utime(mapped_file, (old_3d, old_3d))
            mapped_nl = tmp_dir / 'mapped\nline.bin'
            mapped_nl.write_bytes(b'n' * 4096)
            os.utime(mapped_nl, (old_3d, old_3d))
            mapped_mixed = tmp_dir / 'mapped\\012and\nline.bin'
            mapped_mixed.write_bytes(b'x' * 4096)
            os.utime(mapped_mixed, (old_3d, old_3d))
            mixed_st = mapped_mixed.lstat()
            mixed_dev = f'{os.major(mixed_st.st_dev):02x}:{os.minor(mixed_st.st_dev):02x}'
            sock_dir = tmp_dir / 'custom-sock-dir'
            sock_dir.mkdir()
            sock_path = sock_dir / 'app.sock'
            os.utime(sock_dir, (old_3d, old_3d))
            stale_free = tmp_dir / 'stale-free.txt'
            stale_free.write_bytes(b'f' * 4096)
            os.utime(stale_free, (old_3d, old_3d))

            # Build fake /proc/42 with an unreachable FUSE-like fd target (readlink works, stat would fail).
            p42 = proc / '42'
            (p42 / 'fd').mkdir(parents=True)
            (p42 / 'ns').mkdir(parents=True)
            (p42 / 'net').mkdir(parents=True)
            (p42 / 'stat').write_text('42 (worker) S ' + '0 ' * 18 + '12345 0\n')
            (p42 / 'ns/net').write_text('net1')
            (p42 / 'net/unix').write_text(
                'Num       RefCount Protocol Flags    Type St Inode Path\n'
                f'00000000: 00000002 00000000 00010000 0001 01 12345 {sock_path}\n'
            )
            (p42 / 'cwd').symlink_to(cwd_dir)
            (p42 / 'root').symlink_to('/')
            (p42 / 'exe').symlink_to('/usr/bin/python3')
            (p42 / 'fd/3').symlink_to(open_literal)
            (p42 / 'fd/4').symlink_to('/nonexistent-fuse-mount/unstatable')
            (p42 / 'maps').write_text(
                f'00400000-00401000 r--p 00000000 00:1a 99 {mapped_file}\n'
                f'00401000-00402000 r--p 00000000 00:1a 100 {str(mapped_nl).replace(chr(10), r"\012")}\n'
                f'00402000-00403000 r--p 00000000 {mixed_dev} {mixed_st.st_ino} {str(mapped_mixed).replace(chr(10), r"\012")}\n'
            )

            with patch.object(r, 'PROC', proc), \
                 patch.object(r.os, 'geteuid', return_value=0), \
                 patch.object(r, 'ROOT_UID', 0):
                res = r.prune_tmp(
                    tmp_dir=tmp_dir, owner_uid=os.getuid(), now=now, apply=True,
                    mounts_reader=lambda: {'/'},
                )
            self.assertEqual(res['blocked'], [], res)
            self.assertFalse(stale_free.exists())
            self.assertTrue(open_literal.exists())
            self.assertTrue(cwd_dir.exists())
            self.assertTrue(mapped_file.exists())
            self.assertTrue(mapped_nl.exists())
            self.assertTrue(mapped_mixed.exists())
            self.assertTrue(sock_dir.exists())

            # PermissionError on /proc/<pid>/fd fails closed and removes nothing.
            stale_free2 = tmp_dir / 'stale-free-2.txt'
            stale_free2.write_bytes(b'g' * 4096)
            os.utime(stale_free2, (old_3d, old_3d))
            orig_iterdir = pathlib.Path.iterdir

            def deny_fd(self_path):
                if self_path == p42 / 'fd':
                    raise PermissionError('denied')
                return orig_iterdir(self_path)

            with patch.object(r, 'PROC', proc), \
                 patch.object(r.os, 'geteuid', return_value=0), \
                 patch.object(r, 'ROOT_UID', 0), \
                 patch.object(pathlib.Path, 'iterdir', deny_fd):
                denied = r.prune_tmp(
                    tmp_dir=tmp_dir, owner_uid=os.getuid(), now=now, apply=True,
                    mounts_reader=lambda: {'/'},
                )
            self.assertTrue(denied['blocked'])
            self.assertTrue(stale_free2.exists())

    def test_prune_tmp_prunes_only_old_idle_claude_session_scratch_dirs(self):
        now = 1_790_000_000.0
        old_3d = now - 3 * 86400
        recent_6h = now - 6 * 3600
        uid = os.getuid()
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            tmp_dir = root / 'tmp'
            proc = root / 'proc'
            claude_state = root / 'claude-state'
            tmp_dir.mkdir()
            proc.mkdir()
            (claude_state / 'sessions').mkdir(parents=True)
            (claude_state / 'projects' / '-home-j3w1-analysts').mkdir(parents=True)

            claude_root = tmp_dir / f'claude-{uid}'
            sessions = claude_root / 's'
            sessions.mkdir(parents=True)

            # Non-session siblings under claude-<uid> MUST stay untouched even when >24h old.
            sibling_dir = claude_root / 'bash-edit-diff'
            sibling_dir.mkdir()
            sibling_file = sibling_dir / 'diff.txt'
            sibling_file.write_text('keep')
            sibling_json = claude_root / 'cache-break-state.json'
            sibling_json.write_text('{}')
            for p in (sibling_file, sibling_dir, sibling_json):
                os.utime(p, (old_3d, old_3d))

            # Unrelated claude-* dir MUST stay untouched even with s/<session>.
            other_claude = tmp_dir / 'claude-other' / 's' / '111'
            other_claude.mkdir(parents=True)
            (other_claude / 'blob').write_bytes(b'o' * 4096)
            for p in (other_claude / 'blob', other_claude, other_claude.parent, other_claude.parent.parent):
                os.utime(p, (old_3d, old_3d))

            # 1. Old idle ended session dir (>24h everywhere, no live session/cwd/open file) -> removed.
            old_idle = sessions / '100001'
            (old_idle / 'scratchpad').mkdir(parents=True)
            idle_blob = old_idle / 'scratchpad' / 'dump.bin'
            idle_blob.write_bytes(b'x' * 8192)
            for p in (idle_blob, old_idle / 'scratchpad', old_idle):
                os.utime(p, (old_3d, old_3d))
            # Stale session record for an exited PID (not in proc/) does NOT protect old_idle.
            (claude_state / 'sessions' / '99999.json').write_text(json.dumps({
                'pid': 99999, 'sessionId': 'dead-session-100001',
            }))
            (claude_state / 'projects' / '-home-j3w1-analysts' / 'dead-session-100001.jsonl').write_text(
                json.dumps({'scratchpadDirectory': f'/tmp/claude-{uid}/s/100001/scratchpad'}) + '\n'
            )

            # 2. Fresh session dir (<24h) -> kept.
            fresh_dir = sessions / '100002'
            (fresh_dir / 'scratchpad').mkdir(parents=True)
            fresh_blob = fresh_dir / 'scratchpad' / 'note.txt'
            fresh_blob.write_text('fresh')
            for p in (fresh_blob, fresh_dir / 'scratchpad', fresh_dir):
                os.utime(p, (recent_6h, recent_6h))

            # 3. Old session root with a fresh nested file (<24h newest mtime inside) -> kept.
            old_root_fresh_child = sessions / '100003'
            (old_root_fresh_child / 'scratchpad').mkdir(parents=True)
            nested_fresh = old_root_fresh_child / 'scratchpad' / 'active.log'
            nested_fresh.write_text('recent')
            os.utime(nested_fresh, (recent_6h, recent_6h))
            os.utime(old_root_fresh_child / 'scratchpad', (old_3d, old_3d))
            os.utime(old_root_fresh_child, (old_3d, old_3d))

            # 4. Old session dir held as a live process cwd -> kept.
            live_cwd = sessions / '100004'
            (live_cwd / 'scratchpad').mkdir(parents=True)
            cwd_blob = live_cwd / 'scratchpad' / 'data.txt'
            cwd_blob.write_text('cwd')
            for p in (cwd_blob, live_cwd / 'scratchpad', live_cwd):
                os.utime(p, (old_3d, old_3d))

            # 5. Old session dir with an open file held by a live process -> kept.
            open_file_dir = sessions / '100005'
            (open_file_dir / 'scratchpad').mkdir(parents=True)
            held_file = open_file_dir / 'scratchpad' / 'held.log'
            held_file.write_text('open')
            for p in (held_file, open_file_dir / 'scratchpad', open_file_dir):
                os.utime(p, (old_3d, old_3d))

            # 6. Idle-but-alive session (>24h old, NO open fd or cwd, tied to a live claude PID) -> kept.
            idle_but_alive = sessions / '100006'
            (idle_but_alive / 'scratchpad').mkdir(parents=True)
            plan_file = idle_but_alive / 'scratchpad' / 'plan.md'
            plan_file.write_text('parked analyst plan')
            for p in (plan_file, idle_but_alive / 'scratchpad', idle_but_alive):
                os.utime(p, (old_3d, old_3d))
            live_pid_dir = proc / '4242'
            live_pid_dir.mkdir()
            (live_pid_dir / 'stat').write_text('4242 (claude) S ' + '0 ' * 18 + '12345 0\n')
            (live_pid_dir / 'comm').write_text('claude\n')
            (claude_state / 'sessions' / '4242.json').write_text(json.dumps({
                'pid': 4242, 'sessionId': 'live-analyst-100006',
            }))
            (claude_state / 'projects' / '-home-j3w1-analysts' / 'live-analyst-100006.jsonl').write_text(
                json.dumps({'type': 'attachment', 'attachment': {
                    'scratchpadDirectory': f'/tmp/claude-{uid}/s/100006/scratchpad',
                }}) + '\n'
            )

            # 7. Regular file directly under s/ -> kept.
            stray_file = sessions / 'note.txt'
            stray_file.write_text('keep')
            os.utime(stray_file, (old_3d, old_3d))

            os.utime(sessions, (old_3d, old_3d))
            os.utime(claude_root, (old_3d, old_3d))

            lsof_out = f'p201\nn{live_cwd / "scratchpad"}\np202\nn{held_file}\n'

            dry = r.prune_tmp(
                tmp_dir=tmp_dir, owner_uid=uid, now=now, apply=False,
                open_paths_runner=lambda: (0, lsof_out, ''),
                mounts_reader=lambda: {'/'},
                proc=proc, claude_state_dir=claude_state,
            )
            self.assertEqual([row['path'] for row in dry['would_remove']], [str(old_idle)])
            self.assertTrue(old_idle.exists())

            res = r.prune_tmp(
                tmp_dir=tmp_dir, owner_uid=uid, now=now, apply=True,
                open_paths_runner=lambda: (0, lsof_out, ''),
                mounts_reader=lambda: {'/'},
                proc=proc, claude_state_dir=claude_state,
            )
            self.assertEqual(res['blocked'], [], res)
            self.assertEqual([row['path'] for row in res['removed']], [str(old_idle)])
            self.assertGreater(res['bytes_removed'], 0)
            self.assertGreater(res['areas']['tmp'], 0)
            self.assertFalse(old_idle.exists())
            for kept in (claude_root, sessions, sibling_file, sibling_json, other_claude,
                         fresh_dir, old_root_fresh_child, live_cwd, open_file_dir, idle_but_alive, stray_file):
                self.assertTrue(kept.exists(), f'Expected to be kept: {kept}')

            # Fail-closed: if a live claude process has no session record, keep all s/<session> dirs.
            old_idle_2 = sessions / '100007'
            (old_idle_2 / 'scratchpad').mkdir(parents=True)
            (old_idle_2 / 'scratchpad' / 'old.bin').write_bytes(b'y' * 4096)
            for p in (old_idle_2 / 'scratchpad' / 'old.bin', old_idle_2 / 'scratchpad', old_idle_2):
                os.utime(p, (old_3d, old_3d))
            untracked_pid = proc / '4343'
            untracked_pid.mkdir()
            (untracked_pid / 'stat').write_text('4343 (claude) S ' + '0 ' * 18 + '12346 0\n')
            (untracked_pid / 'comm').write_text('claude\n')

            held = r.prune_tmp(
                tmp_dir=tmp_dir, owner_uid=uid, now=now, apply=True,
                open_paths_runner=lambda: (0, lsof_out, ''),
                mounts_reader=lambda: {'/'},
                proc=proc, claude_state_dir=claude_state,
            )
            self.assertEqual(held['removed'], [])
            self.assertTrue(old_idle_2.exists())

    def _claude_scratch_host(self, root, uid, pid, scratch_id, *, record_dir):
        """One live Claude process whose session record is in `record_dir`; returns (tmp_dir, proc, state)."""
        tmp_dir, proc, state = root / 'tmp', root / 'proc', root / 'home/.local/state/claude'
        for folder in (tmp_dir, proc / str(pid), state / 'sessions', state / 'projects/-seat', record_dir):
            folder.mkdir(parents=True, exist_ok=True)
        (proc / str(pid) / 'stat').write_text(f'{pid} (claude) S ' + '0 ' * 18 + '12345 0\n')
        (proc / str(pid) / 'comm').write_text('claude\n')
        (record_dir / f'{pid}.json').write_text(json.dumps({'pid': pid, 'sessionId': f'seat-{pid}'}))
        (state / f'projects/-seat/seat-{pid}.jsonl').write_text(
            json.dumps({'scratchpadDirectory': f'/tmp/claude-{uid}/s/{scratch_id}/scratchpad'}) + '\n')
        return tmp_dir, proc, state

    def test_live_claude_worker_under_an_orca_profile_is_kept_and_does_not_stop_pruning(self):
        # #1281: Pod starts Claude workers with an Orca profile as CLAUDE_CONFIG_DIR, so their session
        # record is not in the main state directory. That held every ended scratch dir on the host.
        now, uid = 1_790_000_000.0, os.getuid()
        old = now - 3 * 86400
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            profile = root / 'home/.config/orca/claude-profiles/0d78bb8b/home/sessions'
            tmp_dir, proc, state = self._claude_scratch_host(
                root, uid, 5151, '200001', record_dir=profile)
            live, ended = (tmp_dir / f'claude-{uid}/s/{name}' for name in ('200001', '200002'))
            for folder in (live, ended):
                folder.mkdir(parents=True)
                (folder / 'plan.md').write_text('plan')
                for item in (folder / 'plan.md', folder):
                    os.utime(item, (old, old))
            args = dict(tmp_dir=tmp_dir, owner_uid=uid, now=now, apply=True, proc=proc, claude_state_dir=state,
                        open_paths_runner=lambda: (0, '', ''), mounts_reader=lambda: {'/'})
            res = r.prune_tmp(**args)
            self.assertEqual([row['path'] for row in res['removed']], [str(ended)], res)
            self.assertEqual(res['removed'][0]['entries'], 2)
            self.assertTrue((live / 'plan.md').exists())

            # Without a record in any known place, everything is still kept.
            ended.mkdir()
            os.utime(ended, (old, old))
            (profile / '5151.json').unlink()
            self.assertEqual(r.prune_tmp(**args)['removed'], [])
            self.assertTrue(ended.exists() and live.exists())

    def _ended_and_live_scratch(self, root, uid, old):
        """The same live and ended session folders in /tmp and in the base on disk, each with one repository copy."""
        tmp_dir, proc, state = self._claude_scratch_host(root, uid, 6161, '600001',
                                                         record_dir=root / 'home/.local/state/claude/sessions')
        base = root / 'home/.cache/om/claude'
        ended_id, live_id = '0d78bb8b-1111-4222-8333-444455556666', '0d78bb8b-1111-4222-8333-777788889999'
        (proc / '6161/comm').write_text('claude\n')
        (state / 'sessions/6161.json').write_text(json.dumps({'pid': 6161, 'sessionId': live_id}))
        (state / f'projects/-seat/{live_id}.jsonl').write_text(
            json.dumps({'scratchpadDirectory': f'{base}/claude-{uid}/s/600001/scratchpad'}) + '\n')
        folders = {}
        for place in (tmp_dir, base):
            for kind, names in (('live', ('s/600001', f'-seat/{live_id}')), ('ended', ('s/600002', f'-seat/{ended_id}'))):
                for name in names:
                    copy = place / f'claude-{uid}' / name / 'copy'
                    copy.mkdir(parents=True)
                    (copy / 'theme.lock.json').write_text('{}')
                    (copy / 'link').symlink_to(root / 'outside.txt')
                    os.mkfifo(copy / 'left-by-a-test')
                    folders.setdefault(kind, []).append(copy.parent)
        (root / 'outside.txt').write_text('stays')
        for path in [*tmp_dir.rglob('*'), *base.rglob('*')]:
            os.utime(path, (old, old), follow_symlinks=False)
        return tmp_dir, proc, state, base, folders

    def test_a_finished_sessions_copies_go_and_a_live_ones_stay_in_tmp_and_on_disk(self):
        # #1281: every copy of this repository holds theme.lock.json, and that name kept it for ever.
        now, uid = 1_790_000_000.0, os.getuid()
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            tmp_dir, proc, state, base, folders = self._ended_and_live_scratch(root, uid, now - 2 * 3600)
            args = dict(tmp_dir=tmp_dir, owner_uid=uid, now=now, proc=proc, claude_state_dir=state, claude_base=base,
                        open_paths_runner=lambda: (0, '', ''), mounts_reader=lambda: {'/'})
            self.assertEqual(r.prune_tmp(**args)['removed'], [], 'two hours are not 24')
            planned = r.prune_tmp(**args, claude_idle_s=r.CLAUDE_SCRATCH_IDLE_S, apply=False)
            self.assertEqual({row['path'] for row in planned['would_remove']}, {str(p) for p in folders['ended']})
            self.assertTrue(all(p.is_dir() for p in folders['ended']))
            done = r.prune_tmp(**args, claude_idle_s=r.CLAUDE_SCRATCH_IDLE_S)
            self.assertEqual({row['path'] for row in done['removed']}, {str(p) for p in folders['ended']}, done)
            self.assertGreater(done['areas']['claude_scratch'], 0)
            self.assertFalse(any(p.exists() for p in folders['ended']))
            self.assertTrue(all((p / 'copy/theme.lock.json').is_file() for p in folders['live']))
            self.assertEqual((root / 'outside.txt').read_text(), 'stays')

    def test_the_clean_up_does_not_take_its_own_open_folder_for_a_folder_in_use(self):
        # #1281: with the real open files of this very process it kept every ended session's folder, on every run.
        now, uid = 1_790_000_000.0, os.getuid()
        with tempfile.TemporaryDirectory() as tmp, patch.object(r, 'ROOT_UID', os.geteuid()):
            root = pathlib.Path(tmp)
            tmp_dir, proc, state, base, folders = self._ended_and_live_scratch(root, uid, now - 2 * 86400)
            used, *ended = folders['ended']
            with subprocess.Popen(['/usr/bin/sleep', '60'], cwd=used) as other:
                try:
                    for pid in (os.getpid(), other.pid):
                        (proc / str(pid)).symlink_to(f'/proc/{pid}')
                    done = r.prune_tmp(tmp_dir=tmp_dir, owner_uid=uid, now=now, proc=proc, claude_state_dir=state,
                                       claude_base=base, mounts_reader=lambda: {'/'})
                finally:
                    other.kill()
            self.assertEqual({row['path'] for row in done['removed']}, {str(p) for p in ended}, done)
            self.assertTrue((used / 'copy/theme.lock.json').is_file(), 'another process works in it')
            self.assertTrue(all((p / 'copy/theme.lock.json').is_file() for p in folders['live']))

    def test_orca_is_asked_after_the_live_check_and_an_hour_is_enough(self):
        now, uid = time.time(), os.getuid()
        for stops in (True, False):
            with self.subTest(stops=stops), tempfile.TemporaryDirectory() as tmp:
                tmp_dir, proc, state, base, folders = self._ended_and_live_scratch(pathlib.Path(tmp), uid, now - 2 * 3600)
                start, real, looks = [now - 3 * 86400], r._claude_sessions_now, []

                def look(*args):
                    found = real(*args)
                    looks.append(1)
                    if stops and len(looks) == 2:      # Orca stops right after the live check of the first removal
                        start[0] = None
                    return found
                with patch.object(r, '_orca_start', side_effect=lambda: start[0]), \
                        patch.object(r, '_owner_uid', return_value=uid), patch.object(r, '_claude_sessions_now', look):
                    res = r.root_tmp_hygiene(claude_base=base, tmp_dir=tmp_dir, proc=proc, claude_state_dir=state,
                                             open_paths_runner=lambda: (0, '', ''), mounts_reader=lambda: {'/'})
                self.assertEqual([p.exists() for p in folders['ended']], [stops] * 4, res)
                self.assertEqual(any('Orca stopped or started' in row['reason'] for row in res['kept']), stops)

    def test_a_round_says_what_held_it_and_when_it_freed_nothing(self):
        now, uid = time.time(), os.getuid()
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            tmp_dir, proc, state, base, folders = self._ended_and_live_scratch(root, uid, now - 2 * 86400)
            args = dict(tmp_dir=tmp_dir, owner_uid=uid, proc=proc, claude_state_dir=state, claude_base=base,
                        open_paths_runner=lambda: (0, '', ''), mounts_reader=lambda: {'/'})
            (state / 'sessions/6161.json').unlink()
            (proc / '6161/cwd').symlink_to('/home/j3w1/worktrees/theme/sidebar')
            (proc / 'uptime').write_text('5000.0 1.0\n')
            (proc / '6161/environ').write_bytes(b'ORCA_AGENT_HOOK_TOKEN=secret\0ORCA_TERMINAL_HANDLE=term_ab-1\0')
            held = r.scratch_round(r.prune_tmp(**args), now=now, uid=uid, proc=proc, places=(tmp_dir, base))
            self.assertEqual({k: held[k] for k in ('removed', 'left', 'pid', 'folder', 'tab')},
                             {'removed': 0, 'left': 8, 'pid': 6161, 'folder': '/home/j3w1/worktrees/theme/sidebar',
                              'tab': 'term_ab-1'})
            self.assertIn('no session record', held['reason'])
            self.assertEqual(held['ticks'], 12345)
            self.assertAlmostEqual(held['started'], now - 5000 + 12345 / os.sysconf('SC_CLK_TCK'), places=3)
            self.assertNotIn('secret', json.dumps(held))
            # Nothing held it as a whole, yet every ended folder stayed: that is what the old fault looked like.
            row = {'path': f'{tmp_dir}/claude-{uid}/s/1', 'reason': 'Directory entry is held open by a live process.'}
            stuck = r.scratch_round({'kept': [row] * 12, 'removed': [], 'blocked': []}, now=now, uid=uid, proc=proc, places=())
            self.assertEqual((stuck['removed'], stuck['left'], stuck['pid']), (0, 12, None))
            # An inventory that fails stops the whole round: that counts like a session that holds it.
            broken = {'kept': [], 'removed': [], 'blocked': [{'path': '/tmp', 'reason': 'Live process open-file descriptors are '
                                                              'unreadable. Keeping /tmp entries.'}]}
            lost = r.scratch_round(broken, now=now, uid=uid, proc=proc, places=(tmp_dir, base))
            self.assertEqual((lost['left'], lost['pid']), (8, None))
            self.assertIn('unreadable', lost['reason'])
            down = {'kept': [{'path': 'x', 'reason': 'Orca is not running, or its start is unknown. Keeping Claude session '
                              'scratch dirs.'}], 'removed': [], 'blocked': []}
            self.assertEqual(r.scratch_round(down, now=now, uid=uid, proc=proc, places=(tmp_dir, base))['left'], 0)
            self.assertEqual(r.scratch_round(broken, now=now - 2 * 86400 + 60, uid=uid, proc=proc, places=(tmp_dir, base))['left'],
                             0, 'changed within the hour')
            fine = [dict(row, reason=why) for why in ('Belongs to a live Claude session.', 'Unsaved work in x: changed files.',
                                                      'Directory contains a recently modified entry.')]
            self.assertEqual(r.scratch_round({'kept': fine * 9, 'removed': [], 'blocked': []}, now=now, uid=uid, proc=proc,
                                             places=())['left'], 0)

    def test_the_hourly_round_prints_its_report_and_leaves_its_result_for_watch(self):
        report = {'kept': [], 'removed': [{'path': f'/tmp/claude-{os.getuid()}/s/1'}], 'blocked': [], 'bytes_removed': 7}
        with tempfile.TemporaryDirectory() as tmp:
            place = pathlib.Path(tmp) / 'scratch-round.json'
            for target, apply in ((place, True), (place / 'cannot/be', True), (place, False)):
                with self.subTest(target=target.name, apply=apply), patch('om_core.SCRATCH_ROUND', target), \
                        patch.object(r, 'root_hygiene', return_value={'pacman': {}}), patch('builtins.print') as shown, \
                        patch.object(r, 'root_tmp_hygiene', return_value=report), \
                        patch.object(r, '_owner_uid', return_value=os.getuid()):
                    before = place.read_bytes() if place.exists() else None
                    r.hourly_root_round(apply=apply)
                    self.assertEqual(json.loads(shown.call_args_list[0].args[0])['bytes_removed'], 7)
                    if before is None:
                        self.assertEqual(json.loads(place.read_text())['removed'], 1)
                    else:
                        self.assertEqual(place.read_bytes(), before)

    def test_a_failed_look_is_repeated_and_twenty_in_a_row_end_the_round(self):
        # #1281: one failed look at the live sessions was remembered, and kept 558 ended folders in a row.
        now, uid = 1_790_000_000.0, os.getuid()
        gone = 'Live Claude session 6161 transcript is missing.'
        for case, bad, removed in (('one failure later', {2}, 4), ('failure at the start', {1, 2, 3}, 4),
                                   ('never again', set(range(2, 99)), 0), ('never at all', set(range(1, 99)), 0)):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                tmp_dir, proc, state, base, folders = self._ended_and_live_scratch(pathlib.Path(tmp), uid, now - 2 * 86400)
                seen, find, looks, pauses = r._claude_sessions_now, r._discover_live_claude_session_dirs, [], []
                asked = []

                def look(*args, **kw):
                    looks.append(1)
                    return (set(), False, gone) if len(looks) in bad else find(*args, **kw)

                def list_(*args):               # the list changes once, before the first removal, and then stays as it is
                    asked.append(1)
                    return {'before'} if len(asked) == 1 else seen(*args)
                with patch.object(r, '_discover_live_claude_session_dirs', look), \
                        patch.object(r, '_claude_sessions_now', list_), patch.object(r, '_pause', pauses.append):
                    res = r.prune_tmp(tmp_dir=tmp_dir, owner_uid=uid, now=now, proc=proc, claude_state_dir=state, claude_base=base,
                                      open_paths_runner=lambda: (0, '', ''), mounts_reader=lambda: {'/'})
                self.assertEqual(len(res['removed']), removed, res)
                self.assertTrue(all((p / 'copy/theme.lock.json').is_file() for p in folders['live']))
                self.assertTrue(all(pause >= 1 for pause in pauses), 'at most one look a second')
                facts = r.scratch_round(res, now=now, uid=uid, proc=proc, places=(tmp_dir, base))
                if removed:
                    self.assertEqual((len(pauses), facts['reason'], facts['left']), (len(bad), '', 0))
                else:                           # 20 looks, then neither /tmp nor the disk folder is tried again
                    self.assertEqual(len(looks), 20 + min(bad) - 1)
                    self.assertLess(sum(pauses), 180)
                    self.assertTrue(all(p.is_dir() for p in folders['ended']))
                    self.assertIn(gone, facts['reason'])
                    self.assertIn('20 times in a row', facts['reason'])
                    self.assertEqual((facts['pid'], facts['left']), (6161, 8))

    def test_unsaved_work_is_looked_for_again_after_a_new_look_at_the_sessions(self):
        # A look can wait minutes; meanwhile a lead may delete the branch that held a copy's commits.
        now, uid = 1_790_000_000.0, os.getuid()
        for second in ('commits exist in no checkout.', subprocess.CalledProcessError(1, 'git'), ''):
            with self.subTest(second=second), tempfile.TemporaryDirectory() as tmp:
                tmp_dir, proc, state, base, folders = self._ended_and_live_scratch(pathlib.Path(tmp), uid, now - 2 * 86400)
                seen, asked, checked = r._claude_sessions_now, [], []

                def list_(*args):
                    asked.append(1)
                    return {'before'} if len(asked) == 1 else seen(*args)

                def unsaved(folder, checkouts):
                    checked.append(folder)
                    if checked.count(folder) == 2 and isinstance(second, Exception):
                        raise second
                    return second if checked.count(folder) == 2 else ''
                with patch.object(r, '_claude_sessions_now', list_), patch.object(r, '_unsaved_work', unsaved):
                    res = r.prune_tmp(tmp_dir=tmp_dir, owner_uid=uid, now=now, proc=proc, claude_state_dir=state, claude_base=base,
                                      open_paths_runner=lambda: (0, '', ''), mounts_reader=lambda: {'/'})
                self.assertEqual(checked.count(checked[0]), 2)
                self.assertEqual(checked[0].exists(), bool(second), res)
                self.assertEqual(len(res['removed']), 3 if second else 4)

    def test_a_round_counts_why_folders_stayed(self):
        uid = os.getuid()
        rows = [{'path': f'/tmp/claude-{uid}/s/{n}', 'reason': why} for n, why in enumerate((
            'Belongs to a live Claude session.', 'Belongs to a live Claude session.', 'Unsaved work in /tmp/a b/c: 2 changed files.',
            'Unsaved work in /tmp/d: 11 changed files.', 'Live Claude session 6161 transcript is missing.'))]
        facts = r.scratch_round({'kept': [*rows, {'path': '/tmp/other', 'reason': 'x'}], 'removed': [], 'blocked': []},
                                now=1.0, uid=uid)
        self.assertEqual(facts['reasons'], {'Belongs to a live Claude session.': 2, 'Unsaved work': 2,
                                            'Live Claude session N transcript is missing.': 1})

    def test_every_look_of_one_round_shares_what_it_read(self):
        now, uid = 1_790_000_000.0, os.getuid()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir, proc, state, base, _ = self._ended_and_live_scratch(pathlib.Path(tmp), uid, now - 2 * 86400)
            scan, now_, memories, looks = r._scan_transcript_scratchpad_ids, r._claude_sessions_now, [], []

            def look(*args):
                looks.append(1)
                return {'changed'} if len(looks) == 2 else now_(*args)
            with patch.object(r, '_claude_sessions_now', look), patch.object(
                    r, '_scan_transcript_scratchpad_ids', lambda path, owner, known: (memories.append(known), scan(path, owner, known))[1]):
                r.prune_tmp(tmp_dir=tmp_dir, owner_uid=uid, now=now, proc=proc, claude_state_dir=state,
                            open_paths_runner=lambda: (0, '', ''), mounts_reader=lambda: {'/'})
            self.assertGreaterEqual(len(memories), 2)
            self.assertTrue(memories[0] and all(known is memories[0] for known in memories))

    def test_a_second_look_at_a_session_log_reads_only_what_is_new(self):
        # #1281: 1.7 GB of live logs were read again whenever one session started or ended.
        uid = os.getuid()

        def line(name):
            return json.dumps({'scratchpadDirectory': f'/tmp/claude-{uid}/s/{name}/scratchpad'}) + '\n'
        with tempfile.TemporaryDirectory() as tmp:
            log, known, read = pathlib.Path(tmp) / 'log.jsonl', {}, []

            def scan():
                read.clear()
                with patch.object(r.json, 'loads', side_effect=lambda raw: (read.append(raw), json.JSONDecoder().decode(
                        raw.decode()))[1]):
                    return r._scan_transcript_scratchpad_ids(log, uid, known)
            log.write_text(line('1') * 25 + '\n' + line('1') * 25)      # a blank line counts for the position too
            self.assertEqual((scan(), len(read)), ({'1'}, 50))
            self.assertEqual((scan(), len(read)), ({'1'}, 0))
            with log.open('a') as stream:
                stream.write(line('2'))
            self.assertEqual((scan(), len(read)), ({'1', '2'}, 1))
            # A half-written last line is an error each time, never skipped, and is read once it is whole.
            with log.open('a') as stream:
                stream.write(line('3')[:-9])
            for _ in range(2):
                with self.assertRaises(ValueError):
                    scan()
            with log.open('a') as stream:
                stream.write(line('3')[-9:])
            self.assertEqual(scan(), {'1', '2', '3'})
            # Anything but an append reads it all again: shorter, another file, or other bytes before the known end.
            for change in ('shorter', 'replaced', 'rewritten'):
                with self.subTest(change):
                    log.write_text(line('1') * 50)
                    scan()
                    if change == 'replaced':
                        other = log.with_name('other')
                        other.write_text(line('4') * 60)
                        other.replace(log)
                    else:
                        log.write_text(line('4') * (20 if change == 'shorter' else 60))
                    self.assertEqual(scan(), {'4'})
            # A blank last line is no proof by itself that the rest is the same.
            log.write_text(line('1') + '\n')
            scan()
            log.write_text(line('4')[:-1] + ' \n' + line('5'))
            self.assertEqual(scan(), {'4', '5'})

    def test_a_seat_waiting_after_an_orca_restart_keeps_its_scratch_for_a_day(self):
        # A sleeping or owed seat has no process, so it looks ended. Its folder is older than Orca's last start.
        now, uid = 1_790_000_000.0, os.getuid()
        for name, started, gone in (('used before the start', now - 3600, False), ('used after it', now - 6 * 3600, True),
                                    ('a day after the start', now - 86400, True)):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                old = now - (2 * 3600 if name != 'a day after the start' else 25 * 3600)
                tmp_dir, proc, state, base, folders = self._ended_and_live_scratch(pathlib.Path(tmp), uid, old)
                res = r.prune_tmp(tmp_dir=tmp_dir, owner_uid=uid, now=now, proc=proc, claude_state_dir=state,
                                  claude_base=base, open_paths_runner=lambda: (0, '', ''), mounts_reader=lambda: {'/'},
                                  claude_idle_s=3600, orca_start=lambda: started)
                self.assertEqual({row['path'] for row in res['removed']},
                                 {str(p) for p in folders['ended']} if gone else set(), res)
                self.assertEqual(sum('before Orca' in row['reason'] for row in res['kept']), 0 if gone else 4)

    def test_an_orca_restart_or_stop_during_the_run_ends_the_removals(self):
        # The run takes minutes. Seats that were live when it began have no process once Orca stops.
        now, uid = 1_790_000_000.0, os.getuid()
        for name, later in (('restarted', now), ('stopped', None)):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                tmp_dir, proc, state, base, folders = self._ended_and_live_scratch(pathlib.Path(tmp), uid, now - 5 * 3600)
                reads = []

                def orca_start():
                    reads.append(1)         # the first read begins the run, the second allows one removal
                    return now - 86400 * 3 if len(reads) < 3 else later
                res = r.prune_tmp(tmp_dir=tmp_dir, owner_uid=uid, now=now, proc=proc, claude_state_dir=state,
                                  claude_base=base, open_paths_runner=lambda: (0, '', ''), mounts_reader=lambda: {'/'},
                                  claude_idle_s=3600, orca_start=orca_start)
                self.assertEqual(len(res['removed']), 1, res)
                self.assertEqual(sum(p.exists() for p in folders['ended']), 3)

    def test_the_hourly_clean_up_asks_for_orcas_start_and_removes_no_scratch_without_it(self):
        def ask(out, rc=0):
            return r._orca_start(lambda argv: (seen.append(argv), (rc, out))[1])
        seen = []
        self.assertEqual(ask('ActiveState=active\nActiveEnterTimestamp=@1798055044\n'), 1798055044.0)
        self.assertEqual(seen[0][-1], 'orca-serve.service')
        self.assertIn('--timestamp=unix', seen[0])
        for out, rc in (('ActiveState=inactive\nActiveEnterTimestamp=@1798055044\n', 0), ('ActiveState=active\n', 0),
                        ('ActiveState=deactivating\nActiveEnterTimestamp=@1798055044\n', 0), ('', 1),
                        ('ActiveState=active\nActiveEnterTimestamp=@nan\n', 0),
                        ('ActiveState=active\nActiveEnterTimestamp=@0\n', 0),
                        ('ActiveState=active\nActiveEnterTimestamp=@1798055044\n', 1)):
            with self.subTest(out=out, rc=rc):
                self.assertIsNone(ask(out, rc))
        now, uid = time.time(), os.getuid()
        for start, gone in ((None, False), (now - 3 * 86400, True)):
            with self.subTest(start=start), tempfile.TemporaryDirectory() as tmp:
                tmp_dir, proc, state, base, folders = self._ended_and_live_scratch(pathlib.Path(tmp), uid, now - 30 * 3600)
                with patch.object(r, '_orca_start', return_value=start), patch.object(r, '_owner_uid', return_value=uid):
                    r.root_tmp_hygiene(claude_base=base, tmp_dir=tmp_dir, proc=proc, claude_state_dir=state,
                                       open_paths_runner=lambda: (0, '', ''), mounts_reader=lambda: {'/'})
                self.assertEqual([p.exists() for p in folders['ended']], [not gone] * 4)

    def test_scratch_on_disk_stays_while_open_fresh_or_with_an_unidentified_session(self):
        now, uid = 1_790_000_000.0, os.getuid()
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            tmp_dir, proc, state, base, folders = self._ended_and_live_scratch(root, uid, now - 2 * 3600)
            ended = [p for p in folders['ended'] if p.is_relative_to(base)]
            args = dict(tmp_dir=tmp_dir, owner_uid=uid, now=now, proc=proc, claude_state_dir=state, claude_base=base,
                        mounts_reader=lambda: {'/'}, claude_idle_s=r.CLAUDE_SCRATCH_IDLE_S)
            held = ended[0] / 'copy/theme.lock.json'
            os.utime(ended[1] / 'copy', (now - 60, now - 60))
            r.prune_tmp(**args, open_paths_runner=lambda: (0, f'p1\nn{held}\n', ''))
            self.assertTrue(all(p.is_dir() for p in ended))
            os.utime(ended[1] / 'copy', (now - 7200, now - 7200))
            (state / 'sessions/6161.json').unlink()
            r.prune_tmp(**args, open_paths_runner=lambda: (0, '', ''))
            self.assertTrue(all(p.is_dir() for p in ended))

    def test_a_copy_with_work_that_exists_nowhere_else_stays_and_is_named(self):
        now, uid = time.time() + 2 * 3600, os.getuid()
        git = lambda where, *argv: subprocess.run(
            ['/usr/bin/git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', '-C', str(where), *argv],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            tmp_dir, proc, state = self._claude_scratch_host(root, uid, 6262, '700001',
                                                             record_dir=root / 'home/.local/state/claude/sessions')
            checkout = root / 'home/dev/app'
            checkout.mkdir(parents=True)
            git(checkout, 'init', '-q')
            (checkout / 'a.txt').write_text('one\n')
            git(checkout, 'add', '.')
            git(checkout, 'commit', '-qm', 'one')
            scratch = tmp_dir / f'claude-{uid}/s'
            copies = {}
            for number, kind in enumerate(('clean', 'edited', 'staged', 'committed', 'untracked', 'hidden')):
                copies[kind] = scratch / f'70001{number}'
                copies[kind].mkdir(parents=True)
                git(copies[kind], 'clone', '-q', str(checkout), 'copy')
            for kind in ('edited', 'staged', 'committed'):
                (copies[kind] / 'copy/a.txt').write_text(kind + '\n')
            git(copies['staged'] / 'copy', 'add', '.')
            (copies['staged'] / 'copy/a.txt').write_text('one\n')
            git(copies['committed'] / 'copy', 'commit', '-qam', 'two')
            git(copies['committed'] / 'copy', 'checkout', '-q', '--detach', 'HEAD~1')
            (copies['untracked'] / 'copy/new.txt').write_text('new\n')
            git(copies['hidden'] / 'copy', 'update-index', '--skip-worktree', 'a.txt')
            (copies['hidden'] / 'copy/a.txt').write_text('hidden\n')
            for number, (kind, source) in enumerate((('bare-clean', checkout), ('bare', copies['committed'] / 'copy'))):
                copies[kind] = scratch / f'70002{number}'
                copies[kind].mkdir()
                git(copies[kind], 'clone', '-q', '--mirror', str(source), 'x.git')
            for number, kind in enumerate(('linked-clean', 'linked')):
                copies[kind] = scratch / f'70003{number}'
                copies[kind].mkdir()
                git(checkout, 'worktree', 'add', '-q', '--detach', str(copies[kind] / 'copy'))
            (copies['linked'] / 'copy/a.txt').write_text('linked\n')
            git(copies['linked'] / 'copy', 'commit', '-qam', 'three')
            broken = root / 'home/dev/a-broken/.git'
            broken.mkdir(parents=True)

            # Root's wrapper gives the command no stdin; the first version of this check relied on it.
            as_root = lambda argv: ['/bin/sh', '-c', '"$@" </dev/null', 'sh', *argv]
            with patch('om_core.as_owner', side_effect=as_root) as wrapper:
                res = r.prune_tmp(tmp_dir=tmp_dir, owner_uid=uid, now=now, proc=proc, claude_state_dir=state,
                                  open_paths_runner=lambda: (0, '', ''), mounts_reader=lambda: {'/'}, claude_idle_s=3600)
            wrapper.assert_called()
            gone = {str(copies[kind]) for kind in ('clean', 'bare-clean', 'linked-clean')}
            self.assertEqual({row['path'] for row in res['removed']}, gone, res)
            reasons = {row['path']: row['reason'] for row in res['kept']}
            for kind in ('edited', 'staged', 'committed', 'untracked', 'hidden', 'bare', 'linked'):
                self.assertIn(f'Unsaved work in {copies[kind]}/', reasons[str(copies[kind])])

    def test_a_session_resumed_or_a_file_opened_during_the_run_keeps_its_scratch(self):
        now, uid = 1_790_000_000.0, os.getuid()
        for event in ('resumed', 'opened', 'unreadable'):
            with self.subTest(event=event), tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                tmp_dir, proc, state, base, folders = self._ended_and_live_scratch(root, uid, now - 2 * 3600)
                target, opened = tmp_dir / f'claude-{uid}/s/600002', []

                def after_the_lookup(folder, checkouts):
                    if folder == target and event == 'resumed':
                        (proc / '6363').mkdir()
                        (proc / '6363/stat').write_text('6363 (claude) S ' + '0 ' * 18 + '777 0\n')
                        (proc / '6363/comm').write_text('claude\n')
                        (state / 'sessions/6363.json').write_text(json.dumps({'pid': 6363, 'sessionId': 'again'}))
                        (state / 'projects/-seat/again.jsonl').write_text(
                            json.dumps({'scratchpadDirectory': f'{target}/scratchpad'}) + '\n')
                    elif folder == target and event == 'opened':
                        opened.append(f'p1\nn{target}/copy/theme.lock.json\n')
                    elif folder == target:
                        (state / 'sessions/6161.json').write_text('{')
                    return ''

                with patch.object(r, '_unsaved_work', side_effect=after_the_lookup):
                    res = r.prune_tmp(tmp_dir=tmp_dir, owner_uid=uid, now=now, proc=proc, claude_state_dir=state,
                                      open_paths_runner=lambda: (0, ''.join(opened), ''), mounts_reader=lambda: {'/'},
                                      claude_base=base, claude_idle_s=3600)
                self.assertTrue((target / 'copy/theme.lock.json').is_file(), res)
                self.assertTrue(all((p / 'copy/theme.lock.json').is_file() for p in folders['live']))
                removed = {row['path'] for row in res['removed']}
                self.assertIn(str(tmp_dir / f'claude-{uid}/-seat/0d78bb8b-1111-4222-8333-444455556666'), removed)
                if event == 'unreadable':
                    self.assertEqual(len(removed), 1, 'nothing goes once a live session cannot be read')

    def test_a_live_session_is_protected_by_the_transcript_in_its_orca_profile(self):
        # #1281: a resumed session can have an old transcript in the shared directory and its current one,
        # which names another scratch folder, only in the profile.
        now, uid = 1_790_000_000.0, os.getuid()
        old = now - 3 * 86400
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home/.config/orca/claude-profiles/0d78bb8b/home'
            tmp_dir, proc, state = self._claude_scratch_host(root, uid, 8181, '500001', record_dir=home / 'sessions')
            (home / 'projects/-seat').mkdir(parents=True)
            current = home / 'projects/-seat/seat-8181.jsonl'
            current.write_text(json.dumps({'scratchpadDirectory': f'/tmp/claude-{uid}/s/500002/scratchpad'}) + '\n')
            before, live, ended = (tmp_dir / f'claude-{uid}/s/{name}' for name in ('500001', '500002', '500003'))
            for folder in (before, live, ended):
                folder.mkdir(parents=True)
                os.utime(folder, (old, old))
            res = r.prune_tmp(tmp_dir=tmp_dir, owner_uid=uid, now=now, apply=True, proc=proc, claude_state_dir=state,
                              open_paths_runner=lambda: (0, '', ''), mounts_reader=lambda: {'/'})
            self.assertEqual([row['path'] for row in res['removed']], [str(ended)], res)
            self.assertTrue(before.exists() and live.exists())

            found = lambda: r._discover_live_claude_session_dirs(uid, proc=proc, claude_state_dir=state)
            # The current transcript alone is enough, and one that cannot be read still stops everything.
            shared = state / 'projects/-seat/seat-8181.jsonl'
            text = shared.read_text()
            shared.unlink()
            self.assertEqual(found(), ({'500002'}, True, ''))
            current.write_text('not json\n')
            self.assertEqual(found()[:2], (set(), False))
            # A profile that links to the shared directory is read once.
            shared.write_text(text)
            shutil.rmtree(home / 'projects')
            (home / 'projects').symlink_to(state / 'projects')
            with patch.object(r, '_scan_transcript_scratchpad_ids', wraps=r._scan_transcript_scratchpad_ids) as scan:
                self.assertEqual(found(), ({'500001'}, True, ''))
            self.assertEqual(scan.call_count, 1)

    def test_a_stale_session_record_never_speaks_for_the_process_that_now_has_its_pid(self):
        uid = os.getuid()
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            sessions = root / 'home/.local/state/claude/sessions'
            profile = root / 'home/.config/orca/claude-profiles/0d78bb8b/home/sessions'
            _, proc, state = self._claude_scratch_host(root, uid, 7171, '400001', record_dir=sessions)
            profile.mkdir(parents=True)
            found = lambda: r._discover_live_claude_session_dirs(uid, proc=proc, claude_state_dir=state)
            record = lambda **more: json.dumps({'pid': 7171, 'sessionId': 'seat-7171'} | more)

            # A matching record counts, and a stale one beside it (its transcript is long gone) is ignored.
            (sessions / '7171.json').write_text(record(procStart='12345'))
            (profile / '7171.json').write_text(record(sessionId='gone', procStart='99'))
            self.assertEqual(found(), ({'400001'}, True, ''))
            # Two records that both fit the process are both protected.
            (profile / '7171.json').write_text(record(sessionId='seat-2', procStart='12345'))
            (state / 'projects/-seat/seat-2.jsonl').write_text(
                json.dumps({'scratchpadDirectory': f'/tmp/claude-{uid}/s/400002/scratchpad'}) + '\n')
            self.assertEqual(found(), ({'400001', '400002'}, True, ''))
            # A live Claude process with only a stale record is unknown: nothing may be pruned.
            (sessions / '7171.json').unlink()
            (profile / '7171.json').write_text(record(procStart='99'))
            self.assertEqual(found()[:2], (set(), False))
            # The same PID on a process that is not Claude holds nothing.
            (proc / '7171/comm').write_text('zsh\n')
            self.assertEqual(found(), (set(), True, ''))

    def test_node_compile_cache_is_capped_by_file_count_as_well_as_size(self):
        now = 1_790_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            cache = tmp_dir / 'node-compile-cache/v26'
            cache.mkdir(parents=True)
            chunks = [cache / f'chunk-{index}' for index in range(5)]
            for index, chunk in enumerate(chunks):
                chunk.write_bytes(b'n')
                os.utime(chunk, (now - 1000 + index, now - 1000 + index))
            args = dict(tmp_dir=tmp_dir, owner_uid=os.getuid(), now=now, mounts_reader=lambda: {'/'},
                        open_paths_runner=lambda: (0, f'p1\nn{chunks[0]}\n', ''))
            self.assertEqual(r.prune_tmp(node_compile_cache_max_files=5, **args)['removed'], [])
            res = r.prune_tmp(node_compile_cache_max_files=3, **args)
            # Oldest first, never one a process holds open.
            self.assertEqual([row['path'] for row in res['removed']], [str(chunks[1]), str(chunks[2])])
            self.assertTrue(chunks[0].exists() and chunks[3].exists() and chunks[4].exists())

    def test_live_claude_transcript_decodes_escaped_scratchpad_paths(self):
        uid = os.getuid()
        with tempfile.TemporaryDirectory() as tmp:
            transcript = pathlib.Path(tmp) / 'session.jsonl'
            record = json.dumps({'type': 'attachment', 'attachment': {
                'scratchpadDirectory': f'/tmp/claude-{uid}/s/123/scratchpad',
            }})
            transcript.write_text(record.replace('/', r'\/') + '\n')

            self.assertEqual(r._scan_transcript_scratchpad_ids(transcript, uid), {'123'})

    def test_tmp_claude_session_removal_uses_open_sessions_directory(self):
        now = 1_790_000_000.0
        old = now - 2 * 86400
        uid = os.getuid()
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            tmp_dir = root / 'tmp'
            proc = root / 'proc'
            proc.mkdir()
            sessions = tmp_dir / f'claude-{uid}' / 's'
            session = sessions / '123'
            session.mkdir(parents=True)
            os.utime(session, (old, old))
            expected = sessions.stat()
            rmdir = os.rmdir

            def checked_rmdir(path, *, dir_fd=None):
                if pathlib.Path(path).name == session.name:
                    self.assertEqual(path, session.name)
                    self.assertIsNotNone(dir_fd)
                    self.assertTrue(os.path.samestat(os.fstat(dir_fd), expected))
                rmdir(path, dir_fd=dir_fd)

            with patch.object(r.os, 'rmdir', side_effect=checked_rmdir):
                report = r.prune_tmp(
                    tmp_dir=tmp_dir, owner_uid=uid, now=now, apply=True,
                    open_paths_runner=lambda: (0, '', ''), mounts_reader=lambda: {'/'},
                    proc=proc, claude_state_dir=root / 'claude-state',
                )

            self.assertEqual([row['path'] for row in report['removed']], [str(session)])
            self.assertFalse(session.exists())

    def test_weekly_cache_hygiene_refuses_when_gate_lock_held_or_browser_running(self):
        now = 1_790_000_000.0
        old_10d = now - 10 * 86400
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            val_dir = home / '.cache/pod-030-validation.old'
            val_dir.mkdir(parents=True)
            (val_dir / 'data').write_bytes(b'v' * 4096)
            os.utime(val_dir, (old_10d, old_10d))

            lock_file = root / 'om-full-gate.lock'
            lock_file.write_text('lock')
            fd = os.open(lock_file, os.O_RDWR)
            self.addCleanup(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            cmd_runner = Mock(return_value=(0, '', ''))
            locked = r.weekly_cache_hygiene(
                home=home, now=now, apply=True, gate_lock=lock_file,
                open_objectives=set(), browser_test_checker=lambda: False, cmd_runner=cmd_runner,
            )
            self.assertEqual(locked['skipped'], 'gate_lock_held')
            self.assertTrue(locked['blocked'])
            self.assertTrue(val_dir.exists())
            cmd_runner.assert_not_called()

            fcntl.flock(fd, fcntl.LOCK_UN)
            busy = r.weekly_cache_hygiene(
                home=home, now=now, apply=True, gate_lock=lock_file,
                open_objectives=set(), browser_test_checker=lambda: True, cmd_runner=cmd_runner,
            )
            self.assertEqual(busy['skipped'], 'browser_test_running')
            self.assertTrue(val_dir.exists())
            cmd_runner.assert_not_called()

    def test_weekly_cache_hygiene_prunes_npm_pnpm_playwright_validation_and_tasks_with_cadence(self):
        now = 1_790_000_000.0
        old_10d = now - 10 * 86400
        recent_2d = now - 2 * 86400
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            cache = home / '.cache'
            (cache / 'npm').mkdir(parents=True)
            (cache / 'npm/blob').write_bytes(b'n' * 8192)
            (cache / 'pnpm').mkdir(parents=True)
            (cache / 'pnpm/blob').write_bytes(b'p' * 8192)

            # Playwright: one live project referencing chromium-1255, one stale link, one unused chromium-1243.
            pw_core = root / 'project/node_modules/playwright-core'
            pw_core.mkdir(parents=True)
            (pw_core / 'browsers.json').write_text(json.dumps({
                'browsers': [
                    {'name': 'chromium', 'revision': '1255'},
                    {'name': 'chromium-headless-shell', 'revision': '1255'},
                ]
            }))
            pw_root = cache / 'ms-playwright'
            links = pw_root / '.links'
            links.mkdir(parents=True)
            (links / 'live').write_text(str(pw_core))
            (links / 'stale').write_text(str(root / 'deleted-worktree/playwright-core'))
            pw_used = pw_root / 'chromium-1255'
            pw_used_hs = pw_root / 'chromium_headless_shell-1255'
            pw_unused = pw_root / 'chromium-1243'
            for d in (pw_used, pw_used_hs, pw_unused):
                d.mkdir(parents=True)
                (d / 'bin').write_bytes(b'b' * 4096)

            # Validation caches: >7d removed, <7d kept.
            val_old = cache / 'pod-030-validation.U3JJh9'
            val_new = cache / 'pod-031-validation.recent'
            for d, ts in ((val_old, old_10d), (val_new, recent_2d)):
                d.mkdir(parents=True)
                (d / 'artifact').write_bytes(b'v' * 4096)
                os.utime(d, (ts, ts))

            # Closed vs open task scratch.
            closed_task = cache / 'om/tasks/os/issue-999'
            open_task = cache / 'om/tasks/os/issue-1269'
            for d in (closed_task, open_task):
                d.mkdir(parents=True)
                (d / 'scratch').write_bytes(b's' * 4096)

            calls = []
            def fake_cmd(argv):
                calls.append(argv)
                if argv[:2] == ['npm', 'cache']:
                    (cache / 'npm/blob').unlink()
                elif argv[:2] == ['pnpm', 'store']:
                    (cache / 'pnpm/blob').unlink()
                return 0, 'ok', ''

            lock_file = root / 'free.lock'
            res = r.maybe_weekly_cache_hygiene(
                home=home, now=now, apply=True, gate_lock=lock_file,
                open_objectives={('os', 'issue-1269')},
                active_worktrees=set(),
                browser_test_checker=lambda: False,
                cmd_runner=fake_cmd,
            )
            self.assertIsNone(res['skipped'])
            self.assertEqual(calls, [['npm', 'cache', 'verify'], ['pnpm', 'store', 'prune']])
            self.assertTrue(pw_used.exists() and pw_used_hs.exists())
            self.assertFalse(pw_unused.exists())
            self.assertFalse(val_old.exists())
            self.assertTrue(val_new.exists())
            self.assertFalse(closed_task.exists())
            self.assertTrue(open_task.exists())
            self.assertGreater(res['areas']['npm'], 0)
            self.assertGreater(res['areas']['pnpm'], 0)
            self.assertGreater(res['areas']['playwright'], 0)
            self.assertGreater(res['areas']['validation_caches'], 0)
            self.assertGreater(res['areas']['tasks'], 0)

            # Second run 2 days later is skipped as not_due; force=True runs anyway.
            skipped = r.maybe_weekly_cache_hygiene(
                home=home, now=now + 2 * 86400, apply=True, gate_lock=lock_file,
                open_objectives=set(), browser_test_checker=lambda: False, cmd_runner=fake_cmd,
            )
            self.assertEqual(skipped['skipped'], 'not_due')
            self.assertEqual(len(calls), 2)

    def test_pod_discovery_fails_closed_on_error_or_problem_row(self):
        """F3 regression: unreadable Pod CLI or problem row keeps all task caches and transcripts."""
        now = 1_790_000_000.0
        old_35d = now - 35 * 86400
        for label, runner in (
            ('cli-error', lambda: (1, '')),
            ('malformed-json', lambda: (0, 'not-json')),
            ('problem-row', lambda: (0, json.dumps({
                'schema': 'pod-objectives/v1',
                'objectives': [{'objective': 'broken', 'repository': 'j3w1--os', 'problem': 'corrupt_log'}],
            }))),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                home = pathlib.Path(tmp) / 'home'
                task_dir = home / '.cache/om/tasks/os/orphan-like'
                task_dir.mkdir(parents=True)
                (task_dir / 'scratch').write_text('keep-when-uncertain')
                tr = home / '.local/state/claude/projects/dev/old.jsonl'
                tr.parent.mkdir(parents=True)
                tr.write_text('{}\n')
                os.utime(tr, (old_35d, old_35d))
                r.daily_user_hygiene(home=home, tmp_dir=pathlib.Path(tmp) / 'empty-tmp',
                                     now=now, apply=True, pod_runner=runner)
                self.assertTrue(task_dir.exists(), f'{label}: task cache should be kept on fail-closed')
                self.assertTrue(tr.exists(), f'{label}: transcript should be kept on fail-closed')

    def test_root_hygiene_only_prunes_the_package_cache(self):
        with (patch.object(r.os, 'geteuid', return_value=0),
              patch.object(r, 'prune_rollbacks') as rollback):
            runner = Mock(return_value=(0, 'finished: 2 packages removed', ''))
            out = r.root_hygiene(runner=runner)
        self.assertTrue(out['pacman']['ok'])
        runner.assert_called_once_with(['/usr/bin/paccache', '-rk2'])
        rollback.assert_not_called()

    def test_monitor_statvfs_disk_usage_alert_thresholds(self):
        import types
        import om_monitor as mon

        def fake_statvfs(pct_used):
            blocks = 1000
            bavail = int(round(blocks * (1.0 - pct_used / 100.0)))
            return types.SimpleNamespace(f_blocks=blocks, f_bavail=bavail, f_frsize=4096)

        with patch.object(mon.os, 'stat', side_effect=lambda p: types.SimpleNamespace(st_dev=1 if p == '/' else 2)):
            low = mon.collect_disk_usage(('/', '/home'), statvfs=lambda p: fake_statvfs(79.0))
            self.assertEqual({f['key']: f['level'] for f in low['findings']}, {'dev/disk:/': 'PASS', 'dev/disk:/home': 'PASS'})

            warn = mon.collect_disk_usage(('/',), statvfs=lambda p: fake_statvfs(82.0))
            self.assertEqual(warn['findings'][0]['level'], 'WARN')
            self.assertEqual(warn['findings'][0]['key'], 'dev/disk:/')

            crit = mon.collect_disk_usage(('/home',), statvfs=lambda p: fake_statvfs(96.0))
            self.assertEqual(crit['findings'][0]['level'], 'FAIL')
            self.assertEqual(crit['findings'][0]['key'], 'dev/disk:/home')


class RollbackKernelThreadRetentionTests(unittest.TestCase):
    """Real _process_paths() against fake /proc: kernel threads, exiting processes and unreadable live programs."""

    NOW = RollbackRetentionTests.NOW
    DAY = RollbackRetentionTests.DAY
    KTHREAD_FLAGS = 2129984  # 0x00208040 (includes PF_KTHREAD = 0x00200000, as on Linux 6.18 /proc/2/stat)
    NORMAL_FLAGS = 4194304   # 0x00400000 (PF_RANDOMIZE, no PF_KTHREAD)

    stamp = RollbackRetentionTests.stamp
    backup = RollbackRetentionTests.backup
    remove = RollbackRetentionTests.remove
    prune = RollbackRetentionTests.prune

    def setUp(self):
        real_process_paths = r._process_paths
        RollbackRetentionTests.setUp(self)
        self.proc = self.root / 'proc'
        self.proc.mkdir()
        self.dummy_target = self.root / 'dummy-target'
        self.dummy_target.write_text('fixture')
        proc_stack = contextlib.ExitStack()
        self.addCleanup(proc_stack.close)
        proc_stack.enter_context(patch.object(r, 'PROC', self.proc))
        proc_stack.enter_context(patch.object(r, '_process_paths', side_effect=real_process_paths))

    def _stat_line(self, pid, comm, *, state='S', flags=0, start_ticks=42):
        return f'{pid} ({comm}) {state} 0 0 0 0 -1 {flags} ' + ' '.join(['0'] * 12) + f' {start_ticks}\n'

    def _make_proc(self, pid, comm, *, state='S', flags=0, start_ticks=42, exe=True, fd_target=None):
        p = self.proc / str(pid)
        for name in ('fd', 'ns', 'net'):
            (p / name).mkdir(parents=True, exist_ok=True)
        (p / 'stat').write_text(self._stat_line(pid, comm, state=state, flags=flags, start_ticks=start_ticks))
        (p / 'ns/net').write_text('ns')
        (p / 'net/unix').write_text('Num RefCount Protocol Flags Type St Inode Path\n')
        (p / 'maps').write_text('')
        (p / 'cwd').symlink_to(self.dummy_target)
        (p / 'root').symlink_to(self.dummy_target)
        if exe:
            (p / 'exe').symlink_to(self.dummy_target)
        if fd_target is not None:
            (p / 'fd/3').symlink_to(fd_target)
        (p / 'environ').write_bytes(b'')
        (p / 'cmdline').write_bytes(b'')
        return p

    def test_kernel_thread_environ_esrch_allows_rollback_cleanup(self):
        kthread = self._make_proc(2, 'kthreadd', flags=self.KTHREAD_FLAGS, start_ticks=23, exe=False)
        self._make_proc(123, 'normal', flags=self.NORMAL_FLAGS, start_ticks=100)
        installed_copy = self.backup('kit', 2)
        old_copy = self.backup('kit', 60)

        original_read_bytes = pathlib.Path.read_bytes

        def kthread_esrch(path, *args, **kwargs):
            if path == kthread / 'environ':
                raise ProcessLookupError(errno.ESRCH, 'No such process', str(path))
            return original_read_bytes(path, *args, **kwargs)

        with patch.object(pathlib.Path, 'read_bytes', kthread_esrch):
            result = self.prune()

        self.assertEqual(result['blocked'], [])
        self.assertEqual([row['path'] for row in result['removed']], [str(old_copy)])
        self.assertFalse(old_copy.exists())
        self.assertTrue(installed_copy.exists())

        # PID identity change (e.g. kernel thread replaced by a normal process) still fails closed.
        def spoof_after_environ(path, *args, **kwargs):
            if path == kthread / 'environ':
                (kthread / 'stat').write_text(self._stat_line(2, 'spoof', flags=self.NORMAL_FLAGS, start_ticks=999))
                raise ProcessLookupError(errno.ESRCH, 'No such process', str(path))
            return original_read_bytes(path, *args, **kwargs)

        with patch.object(pathlib.Path, 'read_bytes', spoof_after_environ), self.assertRaises(ValueError):
            r._process_paths()

    def test_exiting_process_esrch_does_not_hold_rollback_cleanup(self):
        installed_copy = self.backup('kit', 2)
        original_read_bytes = pathlib.Path.read_bytes
        for pid, mode, age in ((456, 'gone', 60), (457, 'zombie', 61)):
            with self.subTest(mode=mode):
                exiting = self._make_proc(pid, 'short-lived', flags=self.NORMAL_FLAGS, start_ticks=500)
                old_copy = self.backup('kit', age)
                try:
                    def exit_mid_read(path, *args, **kwargs):
                        if path == exiting / 'environ':
                            if mode == 'gone':
                                (exiting / 'stat').unlink(missing_ok=True)
                            else:
                                (exiting / 'stat').write_text(
                                    self._stat_line(pid, 'short-lived', state='Z', flags=self.NORMAL_FLAGS, start_ticks=500)
                                )
                            raise ProcessLookupError(errno.ESRCH, 'No such process', str(path))
                        return original_read_bytes(path, *args, **kwargs)

                    with patch.object(pathlib.Path, 'read_bytes', exit_mid_read):
                        result = self.prune()

                    self.assertEqual(result['blocked'], [])
                    self.assertIn(str(old_copy), {row['path'] for row in result['removed']})
                    self.assertFalse(old_copy.exists())
                    self.assertTrue(installed_copy.exists())
                finally:
                    shutil.rmtree(exiting, ignore_errors=True)

    def test_unreadable_live_normal_process_holds_rollback_cleanup(self):
        live = self._make_proc(789, 'normal-live', flags=self.NORMAL_FLAGS, start_ticks=800)
        installed_copy = self.backup('kit', 2)
        old_copy = self.backup('kit', 60)
        original_read_bytes = pathlib.Path.read_bytes

        for exc in (ProcessLookupError(errno.ESRCH, 'No such process', str(live / 'environ')),
                    PermissionError(errno.EACCES, 'Permission denied', str(live / 'environ'))):
            with self.subTest(error=type(exc).__name__):
                def unreadable(path, *args, **kwargs):
                    if path == live / 'environ':
                        raise exc
                    return original_read_bytes(path, *args, **kwargs)

                with patch.object(pathlib.Path, 'read_bytes', unreadable):
                    with self.assertRaises(ValueError):
                        r._process_paths()
                    result = self.prune()

                self.assertTrue(result['blocked'])
                self.assertEqual(result['removed'], [])
                self.assertTrue(old_copy.exists())
                self.assertTrue(installed_copy.exists())

    def test_installed_release_backup_never_removed_during_kernel_thread_cleanup(self):
        kthread = self._make_proc(2, 'kthreadd', flags=self.KTHREAD_FLAGS, start_ticks=23, exe=False)
        installed_copy = self.backup('kit', 2)
        old_copy = self.backup('kit', 60)
        original_read_bytes = pathlib.Path.read_bytes

        def kthread_esrch(path, *args, **kwargs):
            if path == kthread / 'environ':
                raise ProcessLookupError(errno.ESRCH, 'No such process', str(path))
            return original_read_bytes(path, *args, **kwargs)

        with patch.object(pathlib.Path, 'read_bytes', kthread_esrch):
            result = self.prune()

        self.assertEqual(result['blocked'], [])
        self.assertEqual([row['path'] for row in result['removed']], [str(old_copy)])
        self.assertTrue(installed_copy.exists())
        self.assertFalse(old_copy.exists())

    def test_previous_release_backup_never_removed_during_kernel_thread_cleanup(self):
        kthread = self._make_proc(2, 'kthreadd', flags=self.KTHREAD_FLAGS, start_ticks=23, exe=False)
        previous_copy = self.backup('nginx', 50)
        older_copy = self.backup('nginx', 60)
        original_read_bytes = pathlib.Path.read_bytes

        def kthread_esrch(path, *args, **kwargs):
            if path == kthread / 'environ':
                raise ProcessLookupError(errno.ESRCH, 'No such process', str(path))
            return original_read_bytes(path, *args, **kwargs)

        with patch.object(pathlib.Path, 'read_bytes', kthread_esrch):
            result = self.prune()

        self.assertEqual(result['blocked'], [])
        self.assertEqual([row['path'] for row in result['removed']], [str(older_copy)])
        self.assertTrue(previous_copy.exists())
        self.assertFalse(older_copy.exists())

    def test_in_use_copy_never_removed_during_kernel_thread_cleanup(self):
        kthread = self._make_proc(2, 'kthreadd', flags=self.KTHREAD_FLAGS, start_ticks=23, exe=False)
        installed_copy = self.backup('kit', 2)
        in_use_copy = self.backup('kit', 59)
        old_copy = self.backup('kit', 60)
        self._make_proc(123, 'holder', flags=self.NORMAL_FLAGS, start_ticks=100, fd_target=in_use_copy / 'old')
        original_read_bytes = pathlib.Path.read_bytes

        def kthread_esrch(path, *args, **kwargs):
            if path == kthread / 'environ':
                raise ProcessLookupError(errno.ESRCH, 'No such process', str(path))
            return original_read_bytes(path, *args, **kwargs)

        with patch.object(pathlib.Path, 'read_bytes', kthread_esrch):
            result = self.prune()

        self.assertEqual([row['path'] for row in result['removed']], [str(old_copy)])
        self.assertFalse(old_copy.exists())
        self.assertTrue(in_use_copy.exists())
        self.assertTrue(installed_copy.exists())
        self.assertIn(str(in_use_copy), {row['path'] for row in result['blocked']})

    def test_prune_rollbacks_holds_kits_while_unretained_old_sibling_or_copy_exists(self):
        old_copy = self.backup('kit', 60)
        newer_copy = self.backup('kit', 59)
        for kind in ('om_old', 'om_stage', 'om_copy'):
            with self.subTest(kind=kind):
                marker = (self.installed.parent / '.om-old-1234567890123456789' if kind == 'om_old'
                          else self.installed.parent / '.om-stage-1234567890123456789' if kind == 'om_stage'
                          else self.base / '.kit-copy-kit-1234567890123456789')
                marker.mkdir(exist_ok=True)
                try:
                    result = self.prune()
                finally:
                    shutil.rmtree(marker, ignore_errors=True)
                self.assertTrue(old_copy.exists())
                self.assertTrue(newer_copy.exists())
                self.assertNotIn(str(old_copy), {row['path'] for row in result['removed']})

    def test_prune_rollbacks_holds_when_marker_directory_scan_fails(self):
        old_copy = self.backup('kit', 60)
        newer_copy = self.backup('kit', 59)
        real_scandir = os.scandir

        def fail_parent_scan(path='.'):
            if pathlib.Path(path) == self.installed.parent:
                raise OSError(errno.EIO, 'unreadable installed parent')
            return real_scandir(path)

        with patch.object(os, 'scandir', side_effect=fail_parent_scan):
            result = self.prune()
        self.assertTrue(old_copy.exists())
        self.assertTrue(newer_copy.exists())
        self.assertEqual(result['removed'], [])
        self.assertTrue(result['blocked'])


if __name__ == '__main__':
    unittest.main()
