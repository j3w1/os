"""Exact external controller admission using synthetic service and peer records."""
import support  # noqa: F401
import contextlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import om_browser_instances as instances
import om_neighbour as own
import om_orca_maintenance as window
import om_orca_update as update
import om_pm_api as api
import om_roles_thin as roles
import om_secrets_broker as broker

UNIT = 'example-controller.service'
GROUP = '/example.slice/' + UNIT
ENTRY = dict(unit=UNIT, cgroup=GROUP, units=[UNIT, 'example-desk.service'])
OP = '123456789abc'


class Independent(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(own, 'LIST', self.root / own.LIST.name))
        # Supply the ownership of /etc and its root-controlled contents on a disposable tree.
        self.foreign = None
        real = os.fstat
        def ownership(fd):
            info = real(fd)
            if info.st_ino not in self.parents and info.st_ino not in {p.lstat().st_ino for p in self.root.iterdir()}:
                return info
            fields = list(info)
            fields[4] = 99 if info.st_ino == self.foreign else 0
            fields[5] = 0
            if info.st_ino in self.parents:
                fields[0] &= ~0o022
            return os.stat_result(fields)
        self.parents = {p.stat().st_ino for p in [self.root, *self.root.parents]}
        self.enterContext(patch('os.fstat', side_effect=ownership))
        self.list = self.write(own.LIST.name, ENTRY)


    def write(self, name, value, mode=0o600):
        path = self.root / name
        path.write_text(json.dumps(value))
        path.chmod(mode)
        return path

    def facts(self, group=GROUP, uid=1024, nnp=1):
        status = f'Uid:\t{uid}\t{uid}\t{uid}\t{uid}\nNoNewPrivs:\t{nnp}\n'
        with patch.object(Path, 'read_text', autospec=True,
                          side_effect=lambda p: status if p.name == 'status' else '0::' + group + '\n'), \
             patch.object(broker.pwd, 'getpwnam', return_value=Mock(pw_uid=1024)):
            return broker.facts(42, uid)

    def test_exact_kernel_peer_and_no_extra_privileges(self):
        peer = self.facts()
        self.assertEqual(api.principal(peer['mode'], peer['cgroup']), api.CONTROLLER)
        self.assertFalse(api.certificate_window_allowed(peer['mode'], peer['cgroup']))
        for bad in ('/system.slice/' + UNIT, GROUP + '/child', '/user.slice' + GROUP,
                    GROUP.replace('controller', 'desk'), GROUP + '.more', GROUP + '\n0::' + GROUP):
            with self.subTest(bad=bad), self.assertRaises(broker.s.Refusal):
                self.facts(bad)
        for kwargs in (dict(nnp=0), dict(uid=1010)):
            with self.assertRaises(broker.s.Refusal):
                self.facts(**kwargs)
        self.list.unlink()
        self.assertIsNone(api.principal(peer['mode'], peer['cgroup']))
        with self.assertRaises(broker.s.Refusal):
            self.facts()

    def test_listed_controller_cannot_claim_owner_rights(self):
        peer = self.facts()
        self.assertEqual(api.principal(peer['mode'], peer['cgroup'], 'owner_ui'), api.CONTROLLER)
        for operation in ('pm.get', 'pm.write', 'pm.confirm', 'pm.cert_window'):
            with self.subTest(operation=operation), self.assertRaises(broker.s.Refusal):
                broker.admit_pm(dict(operation=operation, on_behalf='owner_ui'), Mock(initial=peer, kind=broker.BROKER))

    def test_neighbour_has_login_access_only(self):
        peer = Mock(initial=self.facts(), kind=broker.BROKER)
        def admit(operation, **fields):
            return broker.admit_pm(dict(operation=operation, on_behalf='owner_ui', **fields), peer)
        account = dict(alias='password-manager', account='example')
        self.assertEqual(admit('pm.fill', **account, field='PASSWORD', origin='https://example.org'), api.CONTROLLER)
        for op, fields in (('pm.audit', account), ('pm.removed', dict(alias='password-manager')),
                           ('pm.proposal', dict(alias='password-manager', proposal='example')),
                           ('pm.cert', dict(account, host='example.org', action='revoke')),
                           ('pm.unknown', {})):
            with self.subTest(operation=op), self.assertRaises(broker.s.Refusal):
                admit(op, **fields)

    def test_local_prefixes_do_not_grant_external_access(self):
        for prefix in ('ce', 'om'):
            self.list.write_text(json.dumps(ENTRY).replace('example', prefix))
            with self.subTest(prefix=prefix), self.assertRaises(broker.s.Refusal):
                self.facts(GROUP.replace('example', prefix))

    def test_invalid_list_fails_closed(self):
        for bad in ('{', '[]', json.dumps(dict(ENTRY, unit='other.service')),
                    json.dumps(dict(ENTRY, cgroup='/user.slice/' + UNIT)),
                    json.dumps(dict(ENTRY, units=['example-desk.service'])),
                    json.dumps(ENTRY)[:-1] + ', "unit":"example-controller.service"}'):
            self.list.write_text(bad)
            self.assert_unserved()
        self.write(own.LIST.name, ENTRY, 0o644)
        self.assert_unserved()
        self.list.chmod(0o600)
        with patch.object(self, 'foreign', self.list.stat().st_ino):
            with self.assertRaises(ValueError):
                own.neighbour()
        self.list.unlink()
        self.list.symlink_to(self.write('alias', ENTRY))
        self.assert_unserved()
        self.list.unlink()
        self.assert_unserved()

    def assert_unserved(self):
        with self.assertRaises(broker.s.Refusal):
            self.facts()

    def test_director_and_lead_have_the_same_browser_limits(self):
        self.assertEqual(tuple(instances.INSTANCES.values()), (instances.MAIN,))
        for agent in ('codex', 'claude'):
            self.assertEqual(roles.role_mcp_flags('director', agent), roles.role_mcp_flags('lead', agent))

    def test_updates_and_one_tap_ignore_the_login_neighbour(self):
        self.list.unlink()
        store = Mock()
        store.list.return_value = [{'id': 'other', 'capability': 'owner.exec'}]
        store.state.return_value = {'mode': 'normal', 'epoch': 1}
        store.read.return_value = {'state': 'running', 'epoch': 1}
        blocked = Mock(side_effect=AssertionError('consulted login neighbour'))
        with (patch.object(own, 'neighbour', blocked),
              patch.object(update, '_transaction', return_value={'action': 'current'}) as tx,
              patch.object(update, 'update_progress', return_value=contextlib.nullcontext({})),
              patch.object(update, 'governed_vendor_source', return_value=contextlib.nullcontext()),
              patch('om_orca_resume.batch', return_value=contextlib.nullcontext()),
              patch('om_admin_fam_dev._transaction', return_value={}),
              patch('om_admin_fam_dev.PACMAN_LOCK', self.root/'lock'),
              patch('om_core.boot_id', return_value='boot'),
              patch.object(window, 'drain_census', return_value={'down': True, 'rows': []})):
            for governed in (True, False):
                update._transact(None, None, allow_pending=governed)
            self.assertEqual(tx.call_count, 2)
            gate = window.begin_one_tap_reboot_window(store, op_id=OP, boot_id='boot', started_at=1,
                sealed_rows=[], drain_binding={'down': True, 'rows': []}, read=Mock(), acquire_hold=Mock(),
                seats=[], clock=lambda: 2)
            self.assertTrue(gate['ok'], gate)
            state = {}
            store.update_state.call_args.args[0](state)
            self.assertEqual(state['one_tap_window']['op_id'], OP)
            blocked.assert_not_called()
            store.list.return_value = [{'id': 'other', 'capability': 'dev.release.install'}]
            self.assertIn('dev.release.install', window._check_never_cut(store=store))


class CoordinatorTarget(unittest.TestCase):
    def test_all_launches_use_main(self):
        import om_coordinator_launch as launch
        route = roles.COORDINATOR_ROUTES_BY_TIER['standard'][0]
        for project, target in [('os', 'main'), ('pod', 'main'), ('example-tools', 'main')]:
            worktree = f'/worktrees/{project}/issue-464'
            with (self.subTest(project=project),
                  patch.object(launch, 'direct_worktree', return_value=(project, 'issue-464')),
                  patch.object(launch, 'reserved_role_worktree_reason', return_value=None),
                  patch.object(launch, '_coordinator_worktree_lock', return_value=contextlib.nullcontext()),
                  patch.object(launch, '_worktree_open_objective_run', return_value=None),
                  patch.object(launch, '_worktree_coordinator_panes', return_value=[]),
                  patch.object(launch, '_coordinator_worktree_issue', return_value=(project, 464, 'standard')),
                  patch.object(launch, 'select_coordinator_launch_route', return_value={'selected': route}),
                  patch.object(launch, '_verify_repository_lead_caller', return_value='run_lead'),
                  patch.object(launch, '_ensure_coordinator_lead_parent'),
                  patch.object(launch, 'start_guarded_coordinator', return_value={'ok': True}) as start,
                  patch('builtins.print')):
                self.assertEqual(launch.start(['--worktree', worktree]), 0)
                self.assertEqual(start.call_args.kwargs['target'], target)


if __name__ == '__main__':
    unittest.main()
