"""Mocked private devpts lifecycle: synthetic files only; no mounts, users or units."""
import json
import os
import pathlib
import stat
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import support
import om_core as c
import om_owner_pts as pts
import om_policy
import om_agent
import om_protected_tree
import om_admin_fam_git
import om_hermes_update
import om_hermes_paths


class OwnerPtsLifecycleTests(unittest.TestCase):
    UNIT = 'om-verify-boundary-synthetic.service'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        self.base = self.root / 'owner-pts'
        for target, value in (('BASE', self.base), ('TRUSTED_UID', os.getuid())):
            p = patch.object(pts, target, value)
            p.start(); self.addCleanup(p.stop)
        for target, value in (('mount', None), ('unmount', None), ('mounted_device', 73), ('mount_rows', [])):
            p = patch.object(pts, target, return_value=value)
            setattr(self, target, p.start()); self.addCleanup(p.stop)

    def doc(self):
        return json.loads((self.base / (self.UNIT + '.json')).read_text())

    def test_fresh_mount_and_cleanup_are_bound_to_one_private_record(self):
        pts.prepare(self.UNIT)
        self.mount.assert_called_once()
        self.assertEqual(self.mount.call_args.args[1], self.UNIT)
        self.assertEqual(self.doc(), {'unit': self.UNIT, 'phase': 'mounted', 'device': 73})
        self.assertEqual(self.base.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.base / (self.UNIT + '.json')).stat().st_mode & 0o777, 0o600)
        pts.cleanup(self.UNIT)
        self.unmount.assert_called_once()
        self.assertFalse((self.base / self.UNIT).exists())
        self.assertFalse((self.base / (self.UNIT + '.json')).exists())
        pts.cleanup(self.UNIT)  # also safe when startup never prepared anything
        self.unmount.assert_called_once()

    def test_a_live_or_failed_preparation_is_never_reused(self):
        pts.prepare(self.UNIT)
        with self.assertRaisesRegex(ValueError, 'already exists'): pts.prepare(self.UNIT)
        self.mount.assert_called_once()
        self.assertEqual(self.doc()['phase'], 'mounted')

    def test_mount_failure_retains_state_and_never_becomes_a_successful_cleanup(self):
        self.mount.side_effect = subprocess.CalledProcessError(1, 'synthetic mount')
        with self.assertRaises(subprocess.CalledProcessError): pts.prepare(self.UNIT)
        self.assertEqual(self.doc()['phase'], 'prepare-failed')
        self.assertTrue((self.base / self.UNIT).is_dir())
        with self.assertRaisesRegex(ValueError, 'Incomplete'): pts.cleanup(self.UNIT)
        self.unmount.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'already exists'): pts.prepare(self.UNIT)

    def test_mount_validation_failure_keeps_the_record_and_mountpoint(self):
        self.mounted_device.side_effect = ValueError('not private')
        with self.assertRaisesRegex(ValueError, 'not private'): pts.prepare(self.UNIT)
        self.assertEqual(self.doc()['phase'], 'prepare-failed')
        self.assertTrue((self.base / self.UNIT).exists())
        self.unmount.assert_not_called()
    def test_an_interrupted_preparation_retains_its_incomplete_state(self):
        self.mount.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt): pts.prepare(self.UNIT)
        self.assertEqual(self.doc()['phase'], 'preparing')
        self.assertTrue((self.base / self.UNIT).exists())
        with self.assertRaisesRegex(ValueError, 'Incomplete'): pts.cleanup(self.UNIT)
        self.unmount.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'already exists'): pts.prepare(self.UNIT)

    def test_busy_unmount_retains_diagnostics_and_allows_a_checked_cleanup_retry(self):
        pts.prepare(self.UNIT)
        self.unmount.side_effect = subprocess.CalledProcessError(32, 'synthetic umount')
        with self.assertRaises(subprocess.CalledProcessError): pts.cleanup(self.UNIT)
        self.assertEqual(self.doc()['phase'], 'cleanup-failed')
        self.assertEqual(self.doc()['error'], 'CalledProcessError')
        self.assertTrue((self.base / self.UNIT).exists())
        self.unmount.side_effect = None
        pts.cleanup(self.UNIT)
        self.assertFalse((self.base / self.UNIT).exists())

    def test_changed_mount_identity_and_nonempty_directories_are_retained(self):
        pts.prepare(self.UNIT)
        self.mounted_device.return_value = 74
        with self.assertRaisesRegex(ValueError, 'identity changed'): pts.cleanup(self.UNIT)
        self.unmount.assert_not_called()
        self.mounted_device.return_value = 73
        planted = self.base / self.UNIT / 'retain'
        planted.write_text('synthetic diagnostic')
        with self.assertRaises(OSError): pts.cleanup(self.UNIT)
        self.assertEqual(planted.read_text(), 'synthetic diagnostic')
        self.assertEqual(self.doc()['phase'], 'cleanup-failed')

    def test_a_remaining_mount_is_never_unlinked(self):
        pts.prepare(self.UNIT)
        self.mount_rows.return_value = [['synthetic mount']]
        with self.assertRaisesRegex(ValueError, 'remains'): pts.cleanup(self.UNIT)
        self.assertTrue((self.base / self.UNIT).exists())
        self.assertEqual(self.doc()['phase'], 'cleanup-failed')

    def test_unit_paths_commands_shell_text_and_unknown_verbs_are_refused(self):
        for value in ('../orca-serve.service', '/dev/pts', 'om-x.service;id', 'om-x\n.service', '%n', 'sshd.service'):
            with self.subTest(value=value), self.assertRaises(ValueError): pts.prepare(value)
        self.mount.assert_not_called()
        self.assertFalse(self.base.exists())
        with patch.object(pts.os, 'geteuid', return_value=1000), self.assertRaisesRegex(ValueError, 'root'):
            pts.main(['prepare', self.UNIT])
        with patch.object(pts.os, 'geteuid', return_value=0):
            for args in (['exec', self.UNIT], ['prepare', self.UNIT, '/bin/sh'], []):
                with self.subTest(args=args), self.assertRaises(ValueError): pts.main(args)

    def test_links_and_writable_staging_are_refused_before_mount_or_unmount(self):
        outside = self.root / 'outside'
        outside.mkdir()
        self.base.symlink_to(outside)
        with self.assertRaises(OSError): pts.prepare(self.UNIT)
        self.assertEqual(list(outside.iterdir()), [])
        self.base.unlink(); self.base.mkdir(mode=0o777); self.base.chmod(0o777)
        with self.assertRaisesRegex(ValueError, 'Unsafe'): pts.prepare(self.UNIT)
        self.base.chmod(0o700)
        record = self.base / (self.UNIT + '.json')
        victim = outside / 'sentinel'; victim.write_text('retain')
        record.symlink_to(victim)
        with self.assertRaisesRegex(ValueError, 'already exists'): pts.prepare(self.UNIT)
        with self.assertRaises(OSError): pts.cleanup(self.UNIT)
        self.assertEqual(victim.read_text(), 'retain')
        self.mount.assert_not_called(); self.unmount.assert_not_called()

    def test_a_fifo_or_mismatched_record_cannot_drive_cleanup(self):
        self.base.mkdir(mode=0o700)
        record = self.base / (self.UNIT + '.json')
        os.mkfifo(record, 0o600)
        with self.assertRaisesRegex(ValueError, 'Unsafe'): pts.cleanup(self.UNIT)
        record.unlink()
        record.write_text(json.dumps({'unit': 'om-another.service', 'phase': 'mounted', 'device': 73}))
        record.chmod(0o600)
        with self.assertRaisesRegex(ValueError, 'Mismatched'): pts.cleanup(self.UNIT)
        self.unmount.assert_not_called()

    def test_mount_commands_have_fixed_options_pinned_fds_and_an_empty_environment(self):
        # Test the real command composers without executing their privileged calls.
        with patch.object(pts.subprocess, 'run') as run:
            # The original functions are retained by the patch objects' getter.
            OwnerPtsLifecycleTests.REAL_MOUNT(17, self.UNIT)
            argv, kwargs = run.call_args.args[0], run.call_args.kwargs
            self.assertEqual(argv[:6], ['/usr/bin/mount', '--no-canonicalize', '--no-mtab', '-t', 'devpts', '-o'])
            self.assertIn('newinstance,ptmxmode=0666,mode=0600,nosuid,noexec', argv)
            self.assertEqual(argv[-1], '/proc/self/fd/17/' + self.UNIT)
            self.assertEqual(kwargs['pass_fds'], (17,))
            self.assertEqual(kwargs['env'], pts.ENV)
            self.assertTrue(kwargs['check'])
            OwnerPtsLifecycleTests.REAL_UNMOUNT(17, self.UNIT)
            self.assertEqual(run.call_args.args[0], ['/usr/bin/umount', '--no-canonicalize', '--', argv[-1]])

    REAL_MOUNT = staticmethod(pts.mount)
    REAL_UNMOUNT = staticmethod(pts.unmount)


class MountedDeviceTests(unittest.TestCase):
    """Reject host devpts, another filesystem, unsafe ptmx and stacked mounts."""
    def test_private_filesystem_and_ptmx_validation(self):
        unit = 'om-synthetic.service'
        row = ('1 0 0:73 / ' + str(pts.BASE / unit) + ' rw,nosuid,noexec - devpts devpts rw').split()
        directory = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0, st_dev=73, st_nlink=2)
        ptmx = SimpleNamespace(st_mode=stat.S_IFCHR | 0o666, st_dev=73, st_rdev=os.makedev(5, 2))
        outer = SimpleNamespace(st_dev=17)
        def run(rows, info=directory, node=ptmx):
            with patch.object(pts, 'mount_rows', return_value=rows), \
                 patch.object(pts.os, 'stat', side_effect=[info, node, outer]):
                return pts.mounted_device(19, unit)
        self.assertEqual(run([row]), 73)
        bad_row = list(row); bad_row[7] = 'tmpfs'
        for rows in ([], [row, row], [bad_row]):
            with self.subTest(rows=rows), self.assertRaises(ValueError): run(rows)
        for info, node in ((SimpleNamespace(**dict(vars(directory), st_dev=17)), ptmx),
                           (directory, SimpleNamespace(**dict(vars(ptmx), st_mode=stat.S_IFREG | 0o666))),
                           (directory, SimpleNamespace(**dict(vars(ptmx), st_mode=stat.S_IFCHR | 0o600))),
                           (directory, SimpleNamespace(**dict(vars(ptmx), st_rdev=os.makedev(1, 3))))):
            with self.subTest(info=info, node=node), self.assertRaises(ValueError): run([row], info, node)


class OwnerPtsProfileTests(unittest.TestCase):
    def test_every_installed_owner_profile_gets_literal_private_pts_and_ptmx_binds(self):
        unit = 'om-worker-synthetic.service'
        cfg = {'repos': ['demo'], 'writable_profiles': ['.cache']}
        reader = om_protected_tree.reader_argv(pathlib.Path('/synthetic/repo'), as_root=True, unit=unit)
        bundle = om_admin_fam_git.bundle_argv('demo', 'a' * 40, 'b' * 40, as_root=True, unit=unit)
        worker = om_agent.unit_argv(unit, 'bash', 'demo', pathlib.Path('/synthetic/repo'),
                                    admin=False, options=('--wait', '--pty'), cfg=cfg)
        _, observe = om_hermes_update.unit_argv('observe', c.OWNER, om_policy.invariant_props(), {}, ['/bin/true'])
        _, task = om_hermes_update.unit_argv('task', c.OWNER, om_hermes_paths.task_props(
            pathlib.Path('/synthetic/canonical'), pathlib.Path('/synthetic/worktree'), pathlib.Path('/synthetic/cache')),
            {}, ['/bin/true'])
        for argv in (reader, bundle, worker, observe, task):
            with self.subTest(argv=argv):
                actual_unit = next(a.split('=', 1)[1] for a in argv if a.startswith('--unit='))
                for prop in pts.properties(actual_unit): self.assertIn('--property=' + prop, argv)
                self.assertNotIn('%n', ' '.join(argv))  # transient D-Bus never expands specifiers
                self.assertIn(f'--uid={c.OWNER}', argv)
                self.assertIn('--property=PrivateDevices=yes', argv)
                self.assertIn('--property=PrivatePIDs=yes', argv)
        self.assertIn('--pty', worker)
        self.assertIn('--property=BindPaths=/synthetic/worktree /synthetic/cache', task)
        for argv in (reader, bundle):
            self.assertIn('--pipe', argv)
            self.assertIn('--property=PrivateNetwork=yes', argv)
        admin = om_agent.unit_argv('om-admin-synthetic', 'bash', None, pathlib.Path('/synthetic'),
                                   admin=True, options=('--wait', '--pty'))
        self.assertFalse(any('om-owner-pts' in p for p in admin))

    def test_trusted_orca_has_no_private_pts_and_confined_specifiers_still_resolve(self):
        self.assertEqual(om_policy.orca_dropins({'repos':['demo'],'writable_profiles':[]}),{})
        other='Description=keep %n verbatim'
        self.assertEqual(pts.resolve_properties([other], 'om-worker-synthetic'), [other])


if __name__ == '__main__':
    unittest.main()
