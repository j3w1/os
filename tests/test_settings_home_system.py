"""Tests for om_system.py SSH rollback home path and strict fail-closed refusals (os#2)."""
from __future__ import annotations

import copy
import os
import pathlib
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import support  # noqa: F401
import om_settings
import om_system


def _owner_settings(home: str, linux_user: str = 'alex') -> dict:
    snap = copy.deepcopy(om_settings.fallback_values())
    snap.update(
        machine_name='anvil',
        owner_name='Alex',
        linux_user=linux_user,
        github_user='alex-dev',
        home=home,
    )
    snap['gateway']['enabled'] = True
    snap['gateway']['host'] = 'gate-1'
    return snap


class SystemRollbackHomeTests(unittest.TestCase):
    def test_rollback_authorized_keys_uses_configured_home_at_call_time(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_owner_settings('/home/alex')):
            before, after = om_system._rollback_authorized_keys()
        self.assertEqual(before, om_system.ROLLBACK / 'alex/.ssh/authorized_keys')
        self.assertEqual(after, pathlib.Path('/home/alex/.ssh/authorized_keys'))

    def test_rollback_authorized_keys_refuses_home_outside_slash_home(self):
        with patch.object(om_settings, 'core_snapshot', return_value=_owner_settings('/srv/alex')):
            with self.assertRaises(ValueError) as ctx:
                om_system._rollback_authorized_keys()
        self.assertIn('Configured home /srv/alex is not under /home', str(ctx.exception))
        self.assertIn('/root/home-before-data-disk stays because the finalizer only retires backups from a /home data-disk move.', str(ctx.exception))

    def test_rollback_authorized_keys_refuses_missing_home_in_settings(self):
        for bad_snap in (
            {k: v for k, v in _owner_settings('/home/alex').items() if k != 'home'},
            _owner_settings(''),
        ):
            with self.subTest(has_home='home' in bad_snap), \
                    patch.object(om_settings, 'core_snapshot', return_value=bad_snap):
                with self.assertRaises(ValueError):
                    om_system._rollback_authorized_keys()

    def test_rollback_authorized_keys_default_machine_is_byte_for_byte_identical(self):
        default_snap = om_settings.fallback_values()
        default_home = pathlib.Path(default_snap['home'])
        rel = default_home.relative_to('/home')
        with patch.object(om_settings, 'core_snapshot', return_value=default_snap):
            before, after = om_system._rollback_authorized_keys()
        self.assertEqual(
            (before, after),
            (om_system.ROLLBACK / rel / '.ssh/authorized_keys', default_home / '.ssh/authorized_keys'),
        )

    def _run_finalize_with_home(self, home_path: pathlib.Path, *, snap: dict, owner_uid: int | None):
        seen_users: list[str] = []

        def fake_getpwnam(name: str):
            seen_users.append(name)
            if owner_uid is None:
                raise KeyError(name)
            return SimpleNamespace(pw_uid=owner_uid)

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            rollback = root / 'rollback'
            rollback.mkdir()
            marker = root / 'boot-marker'
            marker.write_text('previous-boot\n', encoding='utf-8')
            with patch.object(om_system, 'ROLLBACK', rollback), \
                    patch.object(om_system, 'BOOT_MARKER', marker), \
                    patch.object(om_system, 'home_verified', return_value=(True, 'ext4')), \
                    patch.object(om_system, 'boot_id', return_value='current-boot'), \
                    patch.object(om_system.pwd, 'getpwnam', side_effect=fake_getpwnam), \
                    patch.object(om_settings, 'core_snapshot', return_value=snap):
                rc = om_system.home_finalize(apply=False)
        return rc, seen_users

    def test_home_finalize_refuses_missing_home_in_settings(self):
        snap = {k: v for k, v in _owner_settings('/home/alex').items() if k != 'home'}
        with self.assertRaises(ValueError):
            self._run_finalize_with_home(pathlib.Path('/home/alex'), snap=snap, owner_uid=os.getuid())

    def test_home_finalize_refuses_symlink_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            real_home = root / 'real-alex'
            real_home.mkdir()
            link_home = root / 'link-alex'
            link_home.symlink_to(real_home)
            snap = _owner_settings(str(link_home))
            with self.assertRaises(ValueError) as ctx:
                self._run_finalize_with_home(link_home, snap=snap, owner_uid=os.getuid())
        self.assertIn('symlink', str(ctx.exception).lower())

    def test_home_finalize_refuses_home_owned_by_somebody_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            home_dir = pathlib.Path(tmp) / 'alex'
            home_dir.mkdir()
            other_uid = os.getuid() + 1000
            snap = _owner_settings(str(home_dir))
            with self.assertRaises(ValueError) as ctx:
                self._run_finalize_with_home(home_dir, snap=snap, owner_uid=other_uid)
        self.assertIn('not owned by alex', str(ctx.exception))

    def test_home_finalize_refuses_unknown_owner_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            home_dir = pathlib.Path(tmp) / 'alex'
            home_dir.mkdir()
            snap = _owner_settings(str(home_dir))
            with self.assertRaises(ValueError) as ctx:
                self._run_finalize_with_home(home_dir, snap=snap, owner_uid=None)
        self.assertIn("Configured owner 'alex' does not exist", str(ctx.exception))

    def test_home_finalize_plan_succeeds_for_valid_owned_home(self):
        seen_users: list[str] = []

        def fake_getpwnam(name: str):
            seen_users.append(name)
            return SimpleNamespace(pw_uid=os.getuid())

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            rollback = root / 'rollback'
            rollback.mkdir()
            marker = root / 'boot-marker'
            marker.write_text('previous-boot\n', encoding='utf-8')
            home_dir = root / 'alex-home'
            home_dir.mkdir()
            key_bytes = b'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey alex@example\n'
            before = rollback / 'alex' / '.ssh' / 'authorized_keys'
            before.parent.mkdir(parents=True)
            before.write_bytes(key_bytes)
            after = home_dir / '.ssh' / 'authorized_keys'
            after.parent.mkdir(parents=True)
            after.write_bytes(key_bytes)
            real_lstat = os.lstat

            def fake_lstat(path):
                if pathlib.Path(path) == pathlib.Path('/home/alex'):
                    return real_lstat(home_dir)
                return real_lstat(path)

            snap = _owner_settings('/home/alex')
            with patch.object(om_system, 'ROLLBACK', rollback), \
                    patch.object(om_system, 'BOOT_MARKER', marker), \
                    patch.object(om_system, 'home_verified', return_value=(True, 'ext4')), \
                    patch.object(om_system, 'boot_id', return_value='current-boot'), \
                    patch.object(om_system.os, 'lstat', side_effect=fake_lstat), \
                    patch.object(om_system.pwd, 'getpwnam', side_effect=fake_getpwnam), \
                    patch.object(om_system, '_rollback_authorized_keys', return_value=(before, after)), \
                    patch.object(om_settings, 'core_snapshot', return_value=snap), \
                    patch.object(om_system, 'echo'):
                rc = om_system.home_finalize(apply=False)
        self.assertEqual(rc, 0)
        self.assertEqual(seen_users, ['alex'])


if __name__ == '__main__':
    unittest.main()
