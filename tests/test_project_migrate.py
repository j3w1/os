"""Renaming an occupied registration in one rollback-safe transaction."""
import contextlib
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import support
from support import ROOT
import om_core as c
import om_projects as w


class WorkspaceMigrationTests(unittest.TestCase):
    """Mocked filesystem transaction; no live registration or service is touched."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.config = self.home / 'config.json'
        self.dropins = self.home / 'absent-dropins'
        self.ledger = self.home / 'project-migrations.jsonl'
        self.reloads = []
        self.cfg = {'version': 2, 'owner': c.OWNER, 'repos': ['demo'],
                    'writable_profiles': ['.local/state/demo', '.cache'],
                    'home_entries': ['dev', 'worktrees']}
        for parent in ('dev', 'worktrees'):
            (self.home / parent / 'demo').mkdir(parents=True)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(c, 'HOME', self.home))
        self.stack.enter_context(patch.object(c, 'CONFIG', self.config))
        # The generated Orca drop-ins belong to the real machine; the fixture must not
        # read them, and must not pretend they were reconciled either.
        self.stack.enter_context(patch.object(w, 'DROPINS', self.dropins))
        # The completed-migration ledger and systemd belong to the real machine. The fixture
        # records both instead of touching them, and asserts on what it recorded.
        self.stack.enter_context(patch.object(w, 'MIGRATIONS', self.ledger))
        # uidgid() resolves the owner through the machine's user database, so a mocked test
        # that leaves it real only passes where j3w1 exists. CI is not that machine.
        self.stack.enter_context(patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())))
        # The real rule is uid 0 owning both the record and its directory; the fixture owns a
        # temp directory instead, and a separate test pins the shipped constant to root.
        self.stack.enter_context(patch.object(w, 'MIGRATIONS_OWNER', os.getuid()))
        self.real_daemon_reload = w.daemon_reload
        self.stack.enter_context(patch.object(
            w, 'daemon_reload', side_effect=lambda check=True: self.reloads.append(check)))
        self.write_config()

    def write_config(self, exact=None):
        self.config.write_text(exact if exact is not None else json.dumps(self.cfg, indent=2) + '\n')

    def git(self, *args, cwd=None, repo='demo'):
        return subprocess.run(['git', '-C', str(cwd or self.home / 'dev' / repo), *args],
                              capture_output=True, text=True, check=True)

    def seed_repository(self, repo='demo'):
        root = self.home / 'dev' / repo
        self.git('init', '-q', '-b', 'main', repo=repo)
        (root / 'file.txt').write_text('content\n')
        self.git('add', '-A', repo=repo)
        self.git('-c', 'user.email=t@example.invalid', '-c', 'user.name=t',
                 'commit', '-qm', 'seed', repo=repo)
        linked = self.home / 'worktrees' / repo / 'task'
        self.git('worktree', 'add', '-q', '-b', 'agent/task', str(linked), repo=repo)
        return root, linked

    def placeholder(self, name='renamed'):
        if name not in self.cfg['repos']: self.cfg['repos'].append(name)
        for path in w.directories(name): path.mkdir(parents=True, exist_ok=True)
        self.write_config()

    def apply(self, old='demo', new='renamed'):
        change = w.migrate_plan(old, new, self.cfg)
        with patch.object(w, 'assert_unused'):
            self.assertTrue(w.migrate(self.cfg, change))
        return change

    def assert_old_restored_and_placeholder_empty(self, old='demo', new='renamed'):
        self.assertTrue((self.home / 'dev' / old / 'file.txt').is_file())
        self.assertTrue((self.home / 'worktrees' / old / 'task').is_dir())
        for path in w.directories(new):
            self.assertTrue(path.is_dir(), path)
            self.assertFalse(any(path.iterdir()), path)

    def test_occupied_source_moves_to_unused_target_and_repairs_worktrees(self):
        root, linked = self.seed_repository()
        change = w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertEqual(change['action'], 'migrate')
        self.assertEqual(change['target_registration'], 'absent')
        self.assertEqual(change['target_action'], 'populate')
        self.assertIs(change['data_merge'], False)
        self.assertEqual(change['profiles'], [['.local/state/demo', '.local/state/renamed']])
        self.assertIn(str(linked), change['linked_worktrees'])
        with patch.object(w, 'assert_unused'):
            self.assertTrue(w.migrate(self.cfg, change))
        self.assertEqual(self.cfg['repos'], ['renamed'])
        self.assertEqual(self.cfg['writable_profiles'], ['.local/state/renamed', '.cache'])
        moved_root = self.home / 'dev' / 'renamed'
        moved_linked = self.home / 'worktrees' / 'renamed' / 'task'
        self.assertFalse(root.exists())
        self.assertTrue((moved_root / 'file.txt').is_file())
        common = self.git('rev-parse', '--path-format=absolute', '--git-common-dir',
                          cwd=moved_linked).stdout.strip()
        self.assertTrue(common.startswith(str(moved_root)), common)
        self.assertEqual(self.git('rev-parse', '--abbrev-ref', 'HEAD',
                                  cwd=moved_linked).stdout.strip(), 'agent/task')

    def test_registered_empty_target_is_absorbed_without_a_data_merge(self):
        self.seed_repository()
        self.placeholder()
        change = w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertEqual(change['target_registration'], 'registered_empty_placeholder')
        self.assertEqual(change['target_action'], 'absorb')
        self.assertIs(change['data_merge'], False)
        self.apply()
        self.assertEqual(self.cfg['repos'], ['renamed'])
        self.assertTrue((self.home / 'dev/renamed/file.txt').is_file())

    def test_apply_replay_cannot_bypass_the_owner_gate(self):
        self.seed_repository(); self.placeholder(); calls = []
        def require_host(host, root=True):
            calls.append(root)
            if root: raise ValueError('owner required')
        with patch.object(c, 'config', return_value=self.cfg), \
             patch.object(c, 'require_host', side_effect=require_host), \
             self.assertRaises(ValueError) as caught:
            w.main(['migrate', 'demo', 'renamed', 'apply'])
        self.assertIn('owner required', str(caught.exception))
        self.assertEqual(calls, [False, True])
        self.assert_old_restored_and_placeholder_empty()

    def _nonempty_target_refuses(self, index):
        self.seed_repository(); self.placeholder()
        keep = w.directories('renamed')[index] / 'keep'
        keep.write_bytes(b'do not merge\x00')
        with self.assertRaises(ValueError) as caught:
            w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertIn('Never merge two registrations', str(caught.exception))
        self.assertEqual(keep.read_bytes(), b'do not merge\x00')

    def test_nonempty_target_dev_root_refuses(self):
        self._nonempty_target_refuses(0)

    def test_nonempty_target_worktree_root_refuses(self):
        self._nonempty_target_refuses(1)

    def test_the_managed_roots_are_the_checkout_and_the_worktrees(self):
        self.assertEqual(w.directories('demo'), [self.home / 'dev/demo', self.home / 'worktrees/demo'])

    def test_a_foreign_owned_managed_root_is_refused(self):
        """The ownership condition is the reason a sandbox cannot smuggle a root in.

        It has to be proved by a test, not by the fixture happening to own its own temp
        directory: with uidgid() answering truthfully on the dev box, deleting the check
        leaves every other migration test green.
        """
        root, linked = self.seed_repository()
        self.placeholder()
        # Both halves of the identity, because a root that is j3w1's by user and another
        # group's by group is exactly the shape a shared group would produce.
        for owner in ((os.getuid() + 1, os.getgid()), (os.getuid(), os.getgid() + 1)):
            with patch.object(c, 'uidgid', return_value=owner), \
                 self.assertRaises(ValueError) as caught:
                w.migrate_plan('demo', 'renamed', self.cfg)
            self.assertIn(f'not owned by {c.OWNER}', str(caught.exception))
        self.assertTrue((root / 'file.txt').is_file())
        self.assertFalse((self.home / 'dev/renamed/file.txt').exists())

    def test_a_foreign_owned_target_placeholder_is_refused(self):
        self.seed_repository(); self.placeholder()
        real_stat = os.lstat
        foreign = self.home / 'worktrees/renamed'
        def lie(path, **kw):
            info = real_stat(path, **kw)
            if pathlib.Path(path) == foreign:
                return os.stat_result(tuple(info)[:4] + (info.st_uid + 1,) + tuple(info)[5:])
            return info
        with patch.object(w.os, 'lstat', lie), self.assertRaises(ValueError) as caught:
            w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertIn(f'not owned by {c.OWNER}', str(caught.exception))
        self.assertIn(str(foreign), str(caught.exception))

    def test_target_symlink_refuses(self):
        self.seed_repository(); self.placeholder()
        target = w.directories('renamed')[0]
        target.rmdir(); target.symlink_to(self.home / 'dev/demo')
        with self.assertRaises(ValueError) as caught:
            w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertIn('symlink', str(caught.exception))

    def test_active_preview_refuses_before_a_move(self):
        self.seed_repository(); self.placeholder(); before = self.config.read_bytes()
        change = w.migrate_plan('demo', 'renamed', self.cfg)
        with patch.object(c, 'records', return_value=[{'project': 'demo', 'id': 'live'}]), \
             self.assertRaises(ValueError) as caught:
            w.migrate(self.cfg, change)
        self.assertIn('Preview live', str(caught.exception))
        self.assertEqual(self.config.read_bytes(), before)
        self.assert_old_restored_and_placeholder_empty()

    def test_active_worker_refuses_before_a_move(self):
        self.seed_repository(); self.placeholder(); before = self.config.read_bytes()
        change = w.migrate_plan('demo', 'renamed', self.cfg)
        real_capture = c.capture
        def service_capture(argv, timeout=20):
            if argv[:2] == ['systemctl', 'is-active']: return 3, 'inactive'
            if argv[:2] == ['systemctl', 'list-units']: return 0, 'om-agent-deadbeef.service loaded active running'
            return real_capture(argv, timeout)
        with patch.object(c, 'records', return_value=[]), patch.object(c, 'capture', side_effect=service_capture), \
             self.assertRaises(ValueError) as caught:
            w.migrate(self.cfg, change)
        self.assertIn('OS worker units exist', str(caught.exception))
        self.assertEqual(self.config.read_bytes(), before)
        self.assert_old_restored_and_placeholder_empty()

    def test_a_worktree_outside_the_registered_root_blocks_the_migration(self):
        root, _ = self.seed_repository()
        stray = self.home / 'stray'
        self.git('worktree', 'add', '-q', '-b', 'agent/stray', str(stray))
        with self.assertRaises(ValueError) as caught:
            w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertIn('outside the registered root', str(caught.exception))

    def test_dirty_and_uncommitted_source_work_survives_byte_for_byte(self):
        root, linked = self.seed_repository()
        tracked = b'modified\x00tracked\n'; untracked = b'new\xffbytes\n'; worktree = b'linked dirty\x00\n'
        (root / 'file.txt').write_bytes(tracked)
        (root / 'untracked.bin').write_bytes(untracked)
        (linked / 'linked.bin').write_bytes(worktree)
        change = w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertIs(change['source_dirty'], True)
        self.apply()
        self.assertEqual((self.home / 'dev/renamed/file.txt').read_bytes(), tracked)
        self.assertEqual((self.home / 'dev/renamed/untracked.bin').read_bytes(), untracked)
        self.assertEqual((self.home / 'worktrees/renamed/task/linked.bin').read_bytes(), worktree)

    def test_old_and_new_writable_profiles_converge_uniquely_in_order(self):
        self.seed_repository(); self.placeholder()
        self.cfg['writable_profiles'] = ['.local/state/demo', '.config/renamed',
                                         '.local/state/renamed', '.local/share/renamed']
        self.write_config(); self.apply()
        self.assertEqual(self.cfg['writable_profiles'],
                         ['.local/state/renamed', '.config/renamed', '.local/share/renamed'])

    def test_failure_before_filesystem_move_changes_nothing(self):
        root, linked = self.seed_repository(); self.placeholder()
        exact = json.dumps(self.cfg, separators=(',', ':')) + '  \n'
        self.write_config(exact); before_inodes = [path.stat().st_ino for path in w.directories('renamed')]
        change = w.migrate_plan('demo', 'renamed', self.cfg)
        with patch.object(w, 'assert_unused', side_effect=ValueError('worker appeared')), \
             self.assertRaises(ValueError):
            w.migrate(self.cfg, change)
        self.assertEqual(self.config.read_text(), exact)
        self.assertEqual([path.stat().st_ino for path in w.directories('renamed')], before_inodes)
        self.assertTrue((root / 'file.txt').is_file()); self.assertTrue(linked.is_dir())

    def test_failure_during_move_rolls_back_both_sides(self):
        self.seed_repository(); self.placeholder(); before = self.config.read_bytes()
        change = w.migrate_plan('demo', 'renamed', self.cfg); real_move = w.move_path; calls = 0
        def fail_second(source, target):
            nonlocal calls
            calls += 1
            if calls == 2: raise OSError('injected second move failure')
            return real_move(source, target)
        with patch.object(w, 'assert_unused'), patch.object(w, 'move_path', side_effect=fail_second), \
             self.assertRaises(OSError):
            w.migrate(self.cfg, change)
        self.assertEqual(self.config.read_bytes(), before)
        self.assert_old_restored_and_placeholder_empty()

    def test_git_repair_failure_restores_both_sides(self):
        root, linked = self.seed_repository()
        self.placeholder(); before = self.config.read_bytes(); change = w.migrate_plan('demo', 'renamed', self.cfg)
        real_repair = w.repair_worktrees; calls = 0
        def fail_once(*args, **kw):
            nonlocal calls
            calls += 1
            if calls == 1: raise ValueError('injected repair failure')
            return real_repair(*args, **kw)
        with patch.object(w, 'assert_unused'), patch.object(w, 'repair_worktrees', side_effect=fail_once), \
             self.assertRaises(ValueError):
            w.migrate(self.cfg, change)
        self.assertEqual(self.config.read_bytes(), before)
        self.assert_old_restored_and_placeholder_empty()
        self.assertEqual(self.git('rev-parse', '--verify', 'HEAD', cwd=linked).returncode, 0)

    def test_migration_never_writes_orca_policy_even_if_a_writer_would_fail(self):
        self.seed_repository();self.placeholder();self.dropins.mkdir()
        marker=self.dropins/'owner.conf';marker.write_text('# unrelated owner configuration')
        original=c.atomic
        def registry_only(path,*args,**kwargs):
            if self.dropins in pathlib.Path(path).parents:raise AssertionError('registry rewrote Orca policy')
            return original(path,*args,**kwargs)
        with patch.object(c,'atomic',side_effect=registry_only):self.apply()
        self.assertEqual(marker.read_text(),'# unrelated owner configuration')
        self.assertEqual(self.reloads,[])

    def test_config_write_failure_restores_both_sides(self):
        self.seed_repository(); self.placeholder(); before = self.config.read_bytes()
        change = w.migrate_plan('demo', 'renamed', self.cfg)
        real_atomic = c.atomic; failed = False
        def fail_config(path, text, mode=0o644):
            nonlocal failed
            if path == self.config and not failed:
                failed = True
                raise OSError('injected config write failure')
            return real_atomic(path, text, mode)
        with patch.object(w, 'assert_unused'), patch.object(c, 'atomic', side_effect=fail_config), \
             self.assertRaises(OSError):
            w.migrate(self.cfg, change)
        self.assertEqual(self.config.read_bytes(), before)
        self.assert_old_restored_and_placeholder_empty()

    def test_completed_exact_replay_is_a_clear_noop(self):
        self.seed_repository(); self.placeholder(); self.apply()
        replay = w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertEqual(replay['action'], 'noop')
        self.assertEqual(replay['target_registration'], 'registered_completed')
        self.assertEqual(replay['target_action'], 'none')
        self.assertIs(replay['data_merge'], False)
        self.assertIn('already complete', replay['reason'])

    def test_ambiguous_partial_migration_refuses_instead_of_claiming_noop(self):
        self.seed_repository(); self.placeholder(); self.apply()
        (self.home / 'worktrees/demo').mkdir()
        with self.assertRaises(ValueError) as caught:
            w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertIn('Ambiguous partial migration', str(caught.exception))

    def test_stale_prunable_worktree_refuses_before_any_move(self):
        root, linked = self.seed_repository()
        shutil.rmtree(linked)
        with self.assertRaises(ValueError) as caught:
            w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertIn('stale worktrees', str(caught.exception))
        self.assertIn('worktree prune', str(caught.exception))
        self.assertTrue((root / 'file.txt').is_file())
        self.assertFalse((self.home / 'dev/renamed').exists())

    def test_unknown_entry_under_the_worktree_root_refuses(self):
        self.seed_repository()
        stranger = self.home / 'worktrees/demo/not-a-worktree'
        stranger.mkdir(); (stranger / 'keep.txt').write_bytes(b'keep\x00')
        with self.assertRaises(ValueError) as caught:
            w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertIn('does not list as worktrees', str(caught.exception))
        self.assertEqual((stranger / 'keep.txt').read_bytes(), b'keep\x00')

    def test_source_on_an_unborn_branch_still_migrates_and_verifies(self):
        self.git('init', '-q', '-b', 'main')
        (self.home / 'dev/demo/draft.txt').write_bytes(b'draft\x00')
        self.apply()
        self.assertEqual((self.home / 'dev/renamed/draft.txt').read_bytes(), b'draft\x00')
        self.assertEqual(self.cfg['repos'], ['renamed'])

    def test_completed_migration_is_recorded_for_the_replay_proof(self):
        self.seed_repository(); self.placeholder(); self.apply()
        entries = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertEqual([(e['from'], e['to']) for e in entries], [('demo', 'renamed')])
        self.assertEqual(stat.S_IMODE(self.ledger.stat().st_mode), 0o644)
        self.ledger.chmod(0o666)
        with self.assertRaises(ValueError) as caught: w.recorded_migrations()
        self.assertIn('group/other writable', str(caught.exception))

    def test_unrecorded_absent_source_is_refused_not_called_complete(self):
        self.seed_repository()
        with self.assertRaises(ValueError) as caught:
            w.migrate_plan('typo-name', 'demo', self.cfg)
        self.assertIn('Not registered: typo-name', str(caught.exception))
        self.assertIn('not a replay', str(caught.exception))

    def test_registered_target_missing_a_root_names_that_root(self):
        self.seed_repository(); self.placeholder()
        (self.home / 'worktrees/renamed').rmdir()
        with self.assertRaises(ValueError) as caught:
            w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertIn('placeholder roots are missing', str(caught.exception))
        self.assertIn(str(self.home / 'worktrees/renamed'), str(caught.exception))

    def test_restored_but_unverified_rollback_is_not_called_incomplete(self):
        root, linked = self.seed_repository()
        self.placeholder(); before = self.config.read_bytes()
        change = w.migrate_plan('demo', 'renamed', self.cfg)
        with patch.object(w, 'assert_unused'), \
             patch.object(w, 'verify_worktrees', side_effect=ValueError('injected verification failure')), \
             self.assertRaises(RuntimeError) as caught:
            w.migrate(self.cfg, change)
        message = str(caught.exception)
        self.assertNotIn('rollback incomplete', message)
        self.assertIn('were restored', message)
        self.assertIn('did not verify', message)
        self.assertEqual(self.config.read_bytes(), before)
        self.assert_old_restored_and_placeholder_empty()
        self.assertEqual(self.git('rev-parse', '--verify', 'HEAD', cwd=linked).returncode, 0)

    def test_migration_does_not_regenerate_or_reload_orca_policy(self):
        self.seed_repository();self.placeholder();self.dropins.mkdir()
        self.apply()
        self.assertEqual(self.reloads,[])
        self.assertEqual(list(self.dropins.iterdir()),[])

    def test_daemon_reload_routes_checked_and_best_effort_calls(self):
        reload_unit = ['systemctl', 'daemon-reload']
        with patch.object(c, 'run') as run, patch.object(c, 'capture', return_value=(0, '')) as capture:
            self.real_daemon_reload()
            run.assert_called_once_with(reload_unit); capture.assert_not_called()
        with patch.object(c, 'run') as run, patch.object(c, 'capture', return_value=(0, '')) as capture:
            self.real_daemon_reload(check=False)
            capture.assert_called_once_with(reload_unit); run.assert_not_called()

    def test_unwritable_record_leaves_the_completed_migration_alone(self):
        self.seed_repository(); self.placeholder()
        change = w.migrate_plan('demo', 'renamed', self.cfg)
        with patch.object(w, 'assert_unused'), \
             patch.object(w, 'record_migration', side_effect=OSError('injected record failure')), \
             self.assertRaises(RuntimeError) as caught:
            w.migrate(self.cfg, change)
        self.assertIn('no repair is needed', str(caught.exception))
        self.assertTrue((self.home / 'dev/renamed/file.txt').is_file())
        self.assertFalse((self.home / 'dev/demo').exists())
        self.assertEqual(json.loads(self.config.read_text())['repos'], ['renamed'])

    def test_unsafe_or_malformed_record_refuses_instead_of_being_believed(self):
        self.ledger.write_text('not json\n')
        with self.assertRaises(ValueError) as caught: w.recorded_migrations()
        self.assertIn('malformed', str(caught.exception))
        self.ledger.unlink(); self.ledger.symlink_to(self.home / 'elsewhere.jsonl')
        with self.assertRaises(ValueError) as caught: w.recorded_migrations()
        self.assertIn('symlink', str(caught.exception))

    def test_record_owned_by_another_account_is_not_read_as_evidence(self):
        self.ledger.write_text('{}\n')
        real_stat = pathlib.Path.stat
        def foreign(path, **kw):
            info = real_stat(path, **kw)
            if path == self.ledger:
                return os.stat_result(tuple(info)[:4] + (info.st_uid + 1,) + tuple(info)[5:])
            return info
        with patch.object(pathlib.Path, 'stat', foreign), self.assertRaises(ValueError) as caught:
            w.recorded_migrations()
        self.assertIn('is not owned by uid', str(caught.exception))
        self.assertIn('refusing to read it as evidence', str(caught.exception))

    def test_replay_refuses_when_the_recorded_target_was_rebuilt(self):
        self.seed_repository(); self.placeholder(); self.apply()
        recorded = os.lstat(self.home / 'dev/renamed')
        # Each root is rebuilt while the old one still exists, so the new directory can never get the old inode
        # back. Removing it first and then making it again sometimes reused the inode on hosted CI: the "rebuilt"
        # root then matched the record, and the test exercised nothing (main ef4ca29, run 38366799943).
        for root in (self.home / 'dev/renamed', self.home / 'worktrees/renamed'):
            aside = root.with_name(root.name + '.rebuilt-old')
            root.rename(aside)
            root.mkdir()
            shutil.rmtree(aside)
        rebuilt = os.lstat(self.home / 'dev/renamed')
        self.assertNotEqual((rebuilt.st_dev, rebuilt.st_ino), (recorded.st_dev, recorded.st_ino),
                            'the rebuilt root is another directory than the one the migration recorded')
        self.git('init', '-q', '-b', 'main', repo='renamed')
        (self.home / 'dev/renamed/other.txt').write_text('unrelated\n')
        self.git('add', '-A', repo='renamed')
        self.git('-c', 'user.email=t@example.invalid', '-c', 'user.name=t',
                 'commit', '-qm', 'unrelated', repo='renamed')
        with self.assertRaises(ValueError) as caught:
            w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertIn('Not registered: demo', str(caught.exception))
        self.assertIn('of the present', str(caught.exception))

    def test_interrupted_restore_is_diagnosed_before_the_replay_record(self):
        self.seed_repository(); self.placeholder(); self.apply()
        for new_path, old_path in zip(w.directories('renamed'), w.directories('demo')):
            new_path.rename(old_path)
        with self.assertRaises(ValueError) as caught:
            w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertIn('Ambiguous partial migration', str(caught.exception))
        self.assertIn('managed OLD roots remain', str(caught.exception))

    def test_the_record_defends_the_replay_against_later_unrelated_drift(self):
        self.seed_repository(); self.placeholder(); self.apply()
        (self.home / 'worktrees/renamed/stray').mkdir()
        replay = w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertEqual(replay['action'], 'noop')
        self.assertEqual(replay['target_registration'], 'registered_completed')

    def test_an_unrecorded_state_is_diagnosed_as_precisely_as_it_can_be(self):
        self.seed_repository(); self.placeholder(); self.apply()
        (self.home / 'worktrees/renamed/stray').mkdir()
        self.ledger.unlink()
        with self.assertRaises(ValueError) as caught:
            w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertIn('Ambiguous partial migration', str(caught.exception))
        self.assertIn('does not list as worktrees', str(caught.exception))

    def test_the_shipped_record_owner_is_root(self):
        self.assertEqual(w.__dict__['MIGRATIONS_OWNER'], os.getuid())
        self.assertEqual(w.MIGRATIONS, self.ledger)
        source = (ROOT / 'kit/lib/om_projects.py').read_text()
        self.assertIn('MIGRATIONS_OWNER=0', source)
        self.assertIn("MIGRATIONS=c.VAR/'project-migrations.jsonl'", source)
        self.assertEqual(c.VAR, pathlib.Path('/var/lib/om'))

    def test_an_unreadable_head_refuses_before_anything_moves(self):
        root, linked = self.seed_repository()
        real_capture = c.capture
        def blind(args, timeout=20):
            if 'rev-parse' in args and '--verify' in args: return 128, 'fatal: injected probe failure'
            if 'symbolic-ref' in args: return 128, 'fatal: injected probe failure'
            return real_capture(args, timeout)
        with patch.object(c, 'capture', side_effect=blind), self.assertRaises(ValueError) as caught:
            w.migrate_plan('demo', 'renamed', self.cfg)
        self.assertIn('Cannot read the current commit', str(caught.exception))
        self.assertTrue((root / 'file.txt').is_file())
        self.assertFalse((self.home / 'dev/renamed').exists())

    def test_git_answers_survive_noise_on_the_merged_stream(self):
        root, linked = self.seed_repository()
        real_capture = c.capture
        def noisy(args, timeout=20):
            rc, out = real_capture(args, timeout)
            if 'rev-parse' in args:
                return rc, 'warning: injected leading noise\n' + out + '\nrunuser: injected trailing noise'
            return rc, out
        with patch.object(c, 'capture', side_effect=noisy):
            heads = w.worktree_heads([root, linked])
            self.assertTrue(all(re.fullmatch(r'[0-9a-f]{40}', head) for head in heads.values()), heads)
            w.verify_worktrees('demo', [linked], heads)

    def test_both_rollback_outcomes_are_reported_when_both_happen(self):
        self.seed_repository(); self.placeholder()
        change = w.migrate_plan('demo', 'renamed', self.cfg)
        real_mkdir = pathlib.Path.mkdir
        def fail_placeholder(path, *args, **kw):
            if path == self.home / 'dev/renamed': raise OSError('injected placeholder restore failure')
            return real_mkdir(path, *args, **kw)
        with patch.object(w, 'assert_unused'), \
             patch.object(w, 'verify_worktrees', side_effect=ValueError('injected verification failure')), \
             patch.object(pathlib.Path, 'mkdir', fail_placeholder), \
             self.assertRaises(RuntimeError) as caught:
            w.migrate(self.cfg, change)
        message = str(caught.exception)
        self.assertIn('rollback incomplete', message)
        self.assertIn('restored but not verified', message)

    def test_a_worktree_that_lost_its_branch_is_not_called_verified(self):
        root, linked = self.seed_repository()
        heads = w.worktree_heads([root, linked])
        self.assertIsNotNone(heads['linked:task'])
        self.git('update-ref', '-d', 'refs/heads/agent/task')
        self.assertEqual(subprocess.run(['git', '-C', str(linked), 'rev-parse', '--verify', 'HEAD'],
                                        capture_output=True).returncode, 128)
        with self.assertRaises(ValueError) as caught:
            w.verify_worktrees('demo', [linked], heads)
        self.assertIn('no longer carries the commit', str(caught.exception))

    def test_failed_verification_restores_registry_without_touching_orca(self):
        self.seed_repository();self.placeholder();self.dropins.mkdir()
        change=w.migrate_plan('demo','renamed',self.cfg)
        with patch.object(w,'assert_unused'), \
             patch.object(w,'daemon_reload',side_effect=AssertionError('registry touched Orca')) as reload, \
             patch.object(w,'verify_worktrees',side_effect=ValueError('injected verification failure')), \
             self.assertRaises((ValueError,RuntimeError)):
            w.migrate(self.cfg,change)
        reload.assert_not_called()
        self.assert_old_restored_and_placeholder_empty()


if __name__ == '__main__':
    unittest.main()
