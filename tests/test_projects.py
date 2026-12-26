"""The repository registry: add, rename and unregister."""
from contextlib import redirect_stdout
import io
import json
import pathlib
import tempfile
import unittest
from unittest.mock import Mock, patch

import support
import ce_core as c
import ce_orca_maintenance as orca
import ce_policy as p
import ce_projects as w


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.t=tempfile.TemporaryDirectory();self.home=pathlib.Path(self.t.name)/'home';self.home.mkdir();self.cfg={'repos':['demo-intake'],'writable_profiles':['.cache']}
        self.stack=[]
        for obj,key,val in [(c,'HOME',self.home),(c,'CONFIG',pathlib.Path(self.t.name)/'config.json'),(w,'DROPINS',pathlib.Path(self.t.name)/'dropins')]:
            q=patch.object(obj,key,val);q.start();self.stack.append(q)
        c.atomic(c.CONFIG,json.dumps(self.cfg));w.DROPINS.mkdir()
        for k,v in p.orca_dropins(self.cfg,self.home).items():c.atomic(w.DROPINS/k,v)
        self.q=patch.object(c,'user_dir',side_effect=lambda path:path.mkdir(parents=True,exist_ok=True));self.q.start()
        self.read_orca = Mock(side_effect=self.orca_reply())
        reader=patch.object(orca, 'owner_reader', return_value=self.read_orca)
        reader.start();self.stack.append(reader)
    def tearDown(self):
        self.q.stop()
        for x in reversed(self.stack):x.stop()
        self.t.cleanup()
    def test_duplicate_no_files_or_services_changed(self):
        before={x.name:x.read_bytes() for x in w.DROPINS.iterdir()};plan=w.plan('add-repo','demo-intake',self.cfg)
        with patch.object(c,'run') as run:self.assertFalse(w.update(self.cfg,plan));run.assert_not_called()
        self.assertEqual(before,{x.name:x.read_bytes() for x in w.DROPINS.iterdir()})
    def test_typo_suggestion(self):self.assertIn('demo-intake',w.plan('add-repo','demo-instake',self.cfg)['suggestions'])
    def test_owner_prefix_rejected(self):
        with self.assertRaises(ValueError):w.plan('add-repo','j3w1/demo-intake',self.cfg)
    def test_add_writes_no_orca_policy_and_needs_no_reload(self):
        unrelated=w.DROPINS/'owner.conf';unrelated.parent.mkdir(parents=True,exist_ok=True)
        unrelated.write_text('# owner setting retained')
        before={x.name:x.read_bytes() for x in w.DROPINS.iterdir()}
        with patch.object(c,'run') as run:
            w.update(self.cfg,w.plan('add-repo','demo',self.cfg))
        self.assertEqual(before,{x.name:x.read_bytes() for x in w.DROPINS.iterdir()})
        run.assert_not_called()
    def test_broken_orca_policy_blocks_registration(self):
        (w.DROPINS/p.INVARIANT_FILE).write_text('[Service]\nReadWritePaths=/home/j3w1\n')
        with self.assertRaises(ValueError):w.update(self.cfg,w.plan('add-repo','demo',self.cfg))
        self.assertFalse((self.home/'dev/demo').exists())
    def test_add_rollback(self):
        original=c.CONFIG.read_text()
        with patch.object(c,'atomic',side_effect=[RuntimeError('config write failed'),None]):
            with self.assertRaises(RuntimeError):w.update(self.cfg,w.plan('add-repo','demo',self.cfg))
        self.assertEqual(json.loads(c.CONFIG.read_text()),json.loads(original));self.assertFalse((self.home/'dev/demo').exists())
    def test_unregister_nonempty_refused(self):
        root=w.directories('demo-intake')[0];root.mkdir(parents=True);(root/'keep').write_text('data')
        with self.assertRaises(ValueError):w.plan('unregister','demo-intake',self.cfg)
        self.assertTrue((root/'keep').exists())
    def test_unregister_empty(self):
        for x in w.directories('demo-intake'):x.mkdir(parents=True)
        change=w.plan('unregister','demo-intake',self.cfg)
        with patch.object(w,'assert_unused'),patch.object(c,'run'):w.update(self.cfg,change)
        self.assertEqual(self.cfg['repos'],[]);self.assertFalse(w.directories('demo-intake')[0].exists())
    def systemd(self, orca='active', units=(), where=None):
        """Orca's state, the CE worker units and where each works, as systemctl would answer."""
        def capture(cmd, *a, **k):
            if cmd[:2] == ['systemctl', 'is-active']:
                return (0 if orca == 'active' else 3), orca + '\n'
            if cmd[:2] == ['systemctl', 'show']:
                return (where or {}).get(cmd[-1], (1, ''))
            raise AssertionError('unexpected command: ' + ' '.join(cmd))
        return [patch.object(c, 'records', return_value=[]), patch.object(c, 'capture', side_effect=capture),
                patch.object(c, 'list_agent_units', return_value=(0, '', list(units))), patch.object(c, 'run')]

    def test_unregister_of_empty_roots_runs_beside_orca_and_unrelated_workers(self):
        for x in w.directories('demo-intake'):x.mkdir(parents=True)
        theme = (0, str(self.home / 'dev/theme') + '\n')
        mocks = self.systemd(units=['ce-agent-1.service'], where={'ce-agent-1.service': theme})
        with mocks[0], mocks[1], mocks[2], mocks[3]:
            self.assertTrue(w.update(self.cfg, w.plan('unregister', 'demo-intake', self.cfg)))
        self.assertEqual(json.loads(c.CONFIG.read_text())['repos'], [])
        self.assertFalse((w.DROPINS / p.PROJECT_FILE).exists())
        self.assertFalse(any(x.exists() for x in w.directories('demo-intake')))

    def test_unregister_refuses_a_worker_inside_the_roots_or_one_it_cannot_read(self):
        for x in w.directories('demo-intake'):x.mkdir(parents=True)
        inside = (0, str(self.home / 'worktrees/demo-intake/task') + '\n')
        for where, words in (({'ce-agent-1.service': inside}, 'works in'), ({}, 'Cannot read where')):
            with self.subTest(words):
                mocks = self.systemd(units=['ce-agent-1.service'], where=where)
                with mocks[0], mocks[1], mocks[2], mocks[3], self.assertRaises(ValueError) as e:
                    w.update(self.cfg, w.plan('unregister', 'demo-intake', self.cfg))
                self.assertIn(words, str(e.exception))
                self.assertEqual(json.loads(c.CONFIG.read_text())['repos'], ['demo-intake'])
                self.assertTrue(all(x.exists() for x in w.directories('demo-intake')))

    @staticmethod
    def orca_reply(**overrides):
        replies = {
            'setups': {'setups': []},
            'list': {'totalCount': 0, 'truncated': False,
                     'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}},
            'setup-delete': {},
            **overrides,
        }

        def read(group, action, *args):
            key = group if group in ('terminal', 'worktree') and group in overrides else action
            result = replies[key]
            if result is None:
                return {'ok': False, 'code': 'orca_unavailable'}
            if action == 'list':
                field = group + 's'
                result = {**replies['list'], field: [], **result}
            return {'ok': True, 'result': result}

        return read

    def unregister_with_orca(self, **replies):
        change = w.plan('unregister', 'demo-intake', self.cfg)
        self.read_orca.reset_mock()
        self.read_orca.side_effect = self.orca_reply(**replies)
        with patch.object(w, 'assert_unused'):
            return w.update(self.cfg, change)

    def test_unregister_removes_the_exact_local_setup(self):
        root, worktrees = w.directories('demo-intake')
        for path in (root, worktrees):
            path.mkdir(parents=True)
        self.assertTrue(self.unregister_with_orca(setups={'setups': [
            {'id': 'sibling', 'path': str(root) + '-old', 'hostId': 'local'},
            {'id': 'remote-setup', 'path': str(root), 'hostId': 'ssh:example'},
            {'id': 'local-setup', 'path': str(root), 'hostId': 'local', 'repoId': 'native-repo'},
        ]}))
        self.read_orca.assert_any_call('project', 'setup-delete', '--setup', 'local-setup',
                                       '--host', 'local', '--environment', 'local', '--force')
        self.assertEqual(json.loads(c.CONFIG.read_text())['repos'], [])
        self.assertFalse(root.exists() or worktrees.exists())

    def test_unregister_with_no_exact_local_setup_owes_no_cleanup(self):
        root, worktrees = w.directories('demo-intake')
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertTrue(self.unregister_with_orca(setups={'setups': [
                {'id': 'sibling', 'path': str(root) + '-old', 'hostId': 'local'},
                {'id': 'remote-setup', 'path': str(root), 'hostId': 'ssh:example'},
            ]}, worktree={'worktrees': [
                {'id': 'sibling-tree', 'path': str(worktrees) + '-old/task', 'hostId': 'local'},
            ], 'totalCount': 1}, terminal={'terminals': [
                {'handle': 'term-remote', 'worktreePath': str(worktrees / 'task'), 'executionHostId': 'ssh:example'},
            ], 'totalCount': 1}))
        self.assertEqual(json.loads(c.CONFIG.read_text())['repos'], [])
        self.assertNotIn('Orca cleanup still owed', out.getvalue())
        self.assertFalse(any(call.args[1] == 'setup-delete' for call in self.read_orca.call_args_list))

    def test_unregister_refuses_an_ambiguous_setup_or_a_listed_workspace(self):
        root, worktrees = w.directories('demo-intake')
        for path in (root, worktrees):
            path.mkdir(parents=True)
        setup = {'id': 'local-setup', 'path': str(root), 'hostId': 'local', 'repoId': 'native-repo'}
        external = str(self.home / 'external-worktree')
        for message, overrides in (
            ('several Orca setups', {'setups': {'setups': [setup, {**setup, 'id': 'other-setup'}]}}),
            (external, {'worktree': {'worktrees': [
                {'id': 'workspace', 'path': external, 'repoId': 'native-repo', 'hostId': 'local'}],
                'totalCount': 1}}),
            ('term-live', {'terminal': {'terminals': [
                {'handle': 'term-live', 'worktreePath': str(worktrees / 'task'),
                 'worktreeId': 'native-repo::' + external, 'executionHostId': 'local'}],
                'totalCount': 1}}),
        ):
            with self.subTest(message=message):
                replies = {'setups': {'setups': [setup]}, **overrides}
                with self.assertRaisesRegex(ValueError, message):
                    self.unregister_with_orca(**replies)
                self.assertFalse(any(call.args[1] == 'setup-delete'
                                     for call in self.read_orca.call_args_list))
                self.assertEqual(json.loads(c.CONFIG.read_text())['repos'], ['demo-intake'])
                self.assertTrue(root.is_dir() and worktrees.is_dir())

    def test_unregister_prints_the_owed_command_when_orca_is_unreadable(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertTrue(self.unregister_with_orca(setups=None))
        self.assertEqual(json.loads(c.CONFIG.read_text())['repos'], [])
        self.assertIn('orca project setups --host local', out.getvalue())
        self.assertIn('orca project setup-delete --setup ID --host local', out.getvalue())
        self.assertIn('Orca inventory was incomplete', out.getvalue())
        self.assertFalse(any(call.args[1] == 'setup-delete' for call in self.read_orca.call_args_list))

    def test_unregister_leaves_the_command_owed_when_safe_deletion_is_unavailable(self):
        root = w.directories('demo-intake')[0]
        setups = {'setups': [{'id': 'local-setup', 'path': str(root), 'hostId': 'local'}]}
        for replies, attempted in (({'worktree': {'truncated': True}}, False),
                                   ({'worktree': {'hostScope': {'hostIds': [], 'omittedHostIds': ['local']}}}, False),
                                   ({'terminal': {'totalCount': 1}}, False),
                                   ({'setup-delete': None}, True)):
            with self.subTest(replies=replies):
                self.cfg['repos'] = ['demo-intake']
                c.atomic(c.CONFIG, json.dumps(self.cfg))
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertTrue(self.unregister_with_orca(setups=setups, **replies))
                self.assertEqual(json.loads(c.CONFIG.read_text())['repos'], [])
                self.assertIn('orca project setup-delete --setup local-setup --host local', out.getvalue())
                if not attempted:
                    self.assertIn('Orca inventory was incomplete', out.getvalue())
                self.assertIn('orca project setups --host local --environment local --json', out.getvalue())
                self.assertEqual(any(call.args[1] == 'setup-delete'
                                     for call in self.read_orca.call_args_list), attempted)

    def test_rename_still_needs_orca_stopped_and_no_worker(self):
        for x in w.directories('demo-intake'):x.mkdir(parents=True)
        for orca, units, words in (('active', (), 'Stop/drain Orca first'), ('inactive', ['ce-agent-1.service'], 'worker units exist')):
            with self.subTest(words):
                mocks = self.systemd(orca=orca, units=units)
                with mocks[0], mocks[1], mocks[2], mocks[3], self.assertRaises(ValueError) as e:
                    w.update(self.cfg, w.plan('rename', 'demo-intake', self.cfg, 'renamed'))
                self.assertIn(words, str(e.exception))
                self.assertEqual(json.loads(c.CONFIG.read_text())['repos'], ['demo-intake'])

    def test_rename_empty(self):
        for x in w.directories('demo-intake'):x.mkdir(parents=True)
        with patch.object(w,'assert_unused'),patch.object(c,'run'):w.update(self.cfg,w.plan('rename','demo-intake',self.cfg,'renamed'))
        self.assertEqual(self.cfg['repos'],['renamed']);self.assertTrue(w.directories('renamed')[0].exists())
    def test_rename_into_registered_refused(self):
        cfg={'repos':['demo-intake','demo'],'writable_profiles':[]}
        with self.assertRaises(ValueError):w.plan('rename','demo',cfg,'demo-intake')
    def test_unregistered_existing_directory_refused(self):
        (self.home/'dev/demo').mkdir(parents=True)
        with self.assertRaises(ValueError):w.plan('add-repo','demo',self.cfg)
    def test_symlink_unregister_refused(self):
        (self.home/'dev').mkdir();(self.home/'dev/demo-intake').symlink_to(self.home)
        with self.assertRaises(ValueError):w.plan('unregister','demo-intake',self.cfg)


class AdditionalRegistryTests(unittest.TestCase):
    def test_case_collision_refused(self):
        import ce_projects as w
        with self.assertRaises(ValueError):w.plan('add-repo','Example.com',{'repos':['example.com']})


if __name__ == '__main__':
    unittest.main()
