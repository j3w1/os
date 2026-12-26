"""The workspace contract engine: one finding list, one blocking matrix.

Mocked: a temporary home, no live services. Every row of MATRIX is walked, so a
capability that a finding silently stopped blocking would fail here rather than
be discovered by an agent creating a worktree it should not have.
"""
import contextlib, io, json, os, pathlib, shutil, subprocess, sys, tempfile, unittest
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path; owner guard)
from support import ROOT, WorkspaceHome
import ce_project_contract as contract
import ce_projects as w
import ce_worktree
import ce_orca as orca
import ce_core as c
from ce_dev import model


def ids(findings):
    return [f.id for f in findings]


def by_id(findings, fid):
    return [f for f in findings if f.id == fid]


class MatrixTests(unittest.TestCase):
    def setUp(self):
        self.ws = WorkspaceHome()

    def tearDown(self):
        self.ws.cleanup()

    def inspect(self, **over):
        kw = self.ws.kwargs(); kw.update(over)
        return contract.inspect(**kw)

    def test_a_clean_home_passes_every_domain_and_blocks_nothing(self):
        f = self.inspect()
        self.assertEqual(contract.summary(f), {'layout': 'PASS', 'authority': 'PASS', 'runtime_policy': 'PASS', 'advisory': 'INFO'})
        self.assertEqual(contract.exit_code(f), 0)
        for cap in contract.ALL:
            self.assertEqual(contract.blockers(f, cap), [])
        self.assertIn('workspace', ids(f))

    def test_every_matrix_row_names_a_known_domain_and_capabilities(self):
        for fid, (domain, statuses, caps, repair) in contract.MATRIX.items():
            with self.subTest(fid):
                self.assertIn(domain, contract.DOMAINS)
                self.assertTrue(set(caps) <= set(contract.ALL))
                self.assertTrue(set(statuses) <= set(contract.SEVERITY))

    def test_missing_dev_blocks_everything(self):
        (self.ws.home / 'dev' / 'demo-intake').rmdir(); (self.ws.home / 'dev').rmdir()
        f = self.inspect()
        row = by_id(f, 'workspace-parent')[0]
        self.assertEqual(row.status, 'FAIL'); self.assertEqual(set(row.blocks), set(contract.ALL))
        self.assertEqual(contract.exit_code(f), 2)

    def test_symlinked_dev_is_a_layout_failure(self):
        real = pathlib.Path(self.ws.t.name) / 'elsewhere'; real.mkdir()
        (self.ws.home / 'dev' / 'demo-intake').rmdir(); (self.ws.home / 'dev').rmdir()
        (self.ws.home / 'dev').symlink_to(real)
        self.assertEqual(by_id(self.inspect(), 'workspace-parent')[0].status, 'FAIL')

    def test_mutable_worktrees_parent_blocks_everything(self):
        os.chmod(self.ws.home / 'worktrees', 0o777)
        row = by_id(self.inspect(), 'mutable-workspace-parent')[0]
        self.assertEqual(set(row.blocks), set(contract.ALL))
        self.assertEqual(row.domain, 'authority')

    def test_a_parent_owned_by_an_untrusted_account_is_mutable(self):
        row = by_id(self.inspect(trusted_uids=(0,)), 'mutable-workspace-parent')
        self.assertTrue(row, 'a parent the appliance does not own is not a trusted parent')

    def test_missing_registered_root_blocks_topology_only(self):
        (self.ws.home / 'worktrees' / 'demo-intake').rmdir()
        row = by_id(self.inspect(), 'registered-root')[0]
        self.assertEqual(set(row.blocks), set(contract.TOPOLOGY))
        self.assertNotIn(contract.POLICY_RECONCILE, row.blocks)

    def test_unregistered_root_blocks_topology_only(self):
        (self.ws.home / 'dev' / 'stray').mkdir()
        row = by_id(self.inspect(), 'unregistered-dev')[0]
        self.assertEqual(set(row.blocks), set(contract.TOPOLOGY))

    def test_unexpected_home_entry_warns_without_blocking_any_operation(self):
        entries = [self.ws.home / name for name in ('.android', 'random')]
        for entry in entries:
            entry.mkdir()
        rows = by_id(self.inspect(), 'unexpected-home-entry')
        self.assertCountEqual([row.subject for row in rows], [str(entry) for entry in entries])
        for row in rows:
            self.assertEqual((row.status, row.domain, row.blocks), ('WARN', contract.ADVISORY, ()))

    def test_forbidden_root_blocks_topology_only(self):
        (self.ws.home / 'repos').mkdir()
        row = by_id(self.inspect(), 'forbidden-root')[0]
        self.assertEqual(set(row.blocks), set(contract.TOPOLOGY))

    def test_misplaced_worktree_blocks_layout_mutation_not_reconcile(self):
        root = self.ws.git_repo('demo-intake')
        outside = pathlib.Path(self.ws.t.name) / 'outside'
        subprocess.run(['git', '-C', str(root), 'worktree', 'add', '-q', str(outside), '-b', 'x'], check=True,
                       env=dict(os.environ, HOME=str(self.ws.home)))
        f = self.inspect()
        row = by_id(f, 'misplaced-worktree')[0]
        self.assertEqual(row.subject, str(outside.resolve()))
        self.assertEqual(set(row.blocks), set(contract.TOPOLOGY))
        self.assertEqual(contract.blockers(f, contract.POLICY_RECONCILE), [])
        self.assertEqual(contract.exit_code(f), 2)

    def test_a_worktree_in_its_registered_root_is_in_place(self):
        root = self.ws.git_repo('demo-intake')
        dest = self.ws.home / 'worktrees' / 'demo-intake' / 'task'
        subprocess.run(['git', '-C', str(root), 'worktree', 'add', '-q', str(dest), '-b', 'task'], check=True,
                       env=dict(os.environ, HOME=str(self.ws.home)))
        self.assertEqual(by_id(self.inspect(), 'misplaced-worktree'), [])

    def test_git_inspection_failure_is_not_tested_and_blocks_nothing(self):
        self.ws.git_repo('demo-intake')
        with patch.object(contract, '_git_worktree_paths', return_value=None):
            f = self.inspect()
        row = by_id(f, 'git-worktrees')[0]
        self.assertEqual(row.status, 'NOT_TESTED'); self.assertEqual(row.blocks, ())
        self.assertEqual(contract.exit_code(f), 1)

    def test_git_runs_as_the_owner_so_a_root_guard_can_read_the_checkout(self):
        self.ws.git_repo('demo-intake')
        seen = []
        with patch.object(contract.c, 'as_owner', side_effect=lambda cmd: seen.append(cmd) or cmd):
            self.inspect()
        self.assertTrue(seen and seen[0][:3] == ['git', '-C', str(self.ws.home / 'dev' / 'demo-intake')])

    def test_mutable_authority_blocks_everything(self):
        os.chmod(self.ws.agents, 0o666)
        row = by_id(self.inspect(), 'mutable-authority')[0]
        self.assertEqual(set(row.blocks), set(contract.ALL))
        self.assertEqual(row.domain, 'authority')

    def test_missing_authority_is_a_failure_not_a_traceback(self):
        self.ws.agents.unlink()
        row = by_id(self.inspect(), 'authority-missing')[0]
        self.assertEqual(row.status, 'FAIL'); self.assertEqual(set(row.blocks), set(contract.ALL))

    def test_retired_project_dropin_is_reported_and_its_repair_is_not_blocked(self):
        self.ws.dropins.mkdir(exist_ok=True)
        (self.ws.dropins/'50-ce-projects.conf').write_text('[Service]\nReadWritePaths=/home/j3w1/dev/demo\n')
        findings=self.inspect()
        self.assertEqual(by_id(findings,'orca-invariant-policy')[0].status,'FAIL')
        self.assertEqual(contract.blockers(findings,contract.POLICY_RECONCILE),[])

    def test_invariant_dropin_drift_is_a_failure_that_blocks_activation(self):
        (self.ws.dropins / '10-ce-security.conf').write_text('[Service]\nNoNewPrivileges=no\n')
        f = self.inspect()
        row = by_id(f, 'orca-invariant-policy')[0]
        self.assertEqual(row.status, 'FAIL')
        self.assertEqual(set(row.blocks), {contract.REGISTRY_MUTATION, contract.ORCA_ACTIVATION})
        self.assertEqual(contract.blockers(f, contract.POLICY_RECONCILE), [], 'its own repair stays allowed')
        self.assertEqual(contract.exit_code(f), 1, 'runtime policy is not the home layout')

    def test_absent_dropin_directory_means_no_policy_findings(self):
        f = self.inspect(dropins=pathlib.Path(self.ws.t.name) / 'nope')
        self.assertEqual(by_id(f, 'orca-workspace-policy') + by_id(f, 'orca-invariant-policy'), [])

    def test_deep_tool_state_warning_blocks_nothing(self):
        (self.ws.home / '.config' / 'plugin' / '.git').mkdir(parents=True)
        f = contract.inspect(True, **self.ws.kwargs())
        row = by_id(f, 'git-in-tool-state')[0]
        self.assertEqual((row.status, row.domain, row.blocks), ('WARN', 'advisory', ()))
        self.assertEqual(contract.exit_code(f), 1)
        self.assertEqual(by_id(self.inspect(), 'git-in-tool-state'), [], 'only with deep')

    def test_registered_root_state_is_informational(self):
        row = by_id(self.inspect(), 'registered-root-state')[0]
        self.assertEqual(row.status, 'INFO'); self.assertEqual(json.loads(row.detail), {'demo-intake': 'EMPTY'})

    def test_unknown_capability_is_an_error_not_a_pass(self):
        with self.assertRaises(ValueError):
            contract.blockers([], 'delete_everything')


class EnforceTests(unittest.TestCase):
    def setUp(self):
        self.ws = WorkspaceHome()

    def tearDown(self):
        self.ws.cleanup()

    def test_enforce_refuses_with_the_finding_and_its_repair(self):
        (self.ws.home / 'repos').mkdir()
        f = contract.inspect(**self.ws.kwargs())
        with self.assertRaises(model.Refused) as e:
            contract.enforce(contract.WORKTREE_MUTATION, findings=f)
        msg = str(e.exception)
        self.assertIn('worktree_mutation', msg); self.assertIn('forbidden-root', msg)
        self.assertIn('omctl projects check', msg)
        self.assertIs(contract.enforce(contract.POLICY_RECONCILE, findings=f), f)

    def test_enforce_inspects_the_live_host_when_given_nothing(self):
        with patch.object(contract, 'inspect', return_value=[]) as ins:
            contract.enforce(contract.REGISTRY_MUTATION)
        ins.assert_called_once_with(False)


class GuardTests(unittest.TestCase):
    """Protection belongs to the commands that can damage the layout, not to a
    doctor an agent may never run."""

    def misplaced(self):
        return [contract.finding('misplaced-worktree', 'FAIL', '/home/x/foo', '/home/x/foo')]

    def worktree_main(self, argv, findings):
        commands = []
        with patch.object(ce_worktree, 'require_host'), patch('os.geteuid', return_value=1000), \
             patch('pwd.getpwuid', return_value=type('U', (), {'pw_name': 'j3w1'})()), \
             patch.object(ce_worktree, 'config', return_value={'repos': ['demo']}), \
             patch.object(ce_worktree, 'run', side_effect=lambda cmd, **k: commands.append(list(cmd))), \
             patch.object(ce_worktree, 'capture', return_value=(0, '')), \
             patch.object(ce_worktree, 'caller_context', return_value='owner shell'), \
             patch.object(ce_worktree, 'project_lead', return_value='/home/j3w1/worktrees/demo/lead'), \
             patch('ce_orca_names.validate_parent', return_value='id:wt-lead'), \
             patch('ce_orca_names.created', return_value={'ok': True}), \
             patch.object(contract, 'inspect', return_value=findings), \
             tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            home = pathlib.Path(d); (home / 'dev' / 'demo').mkdir(parents=True); (home / 'worktrees' / 'demo').mkdir(parents=True)
            with patch.object(ce_worktree, 'HOME', home):
                try:
                    ce_worktree.main(argv)
                except model.Refused as e:
                    return e, commands
        return None, commands

    def test_worktree_add_is_refused_by_a_misplaced_worktree_before_git_runs(self):
        err, commands = self.worktree_main(['add', 'demo', 'task', 'apply'], self.misplaced())
        self.assertIsInstance(err, model.Refused); self.assertIn('worktree_mutation', str(err))
        self.assertEqual([c_ for c_ in commands if 'worktree' in c_], [], 'nothing was created')

    def test_tasks_add_runs_beside_ordinary_home_clutter_but_refuses_structural_damage(self):
        ws=WorkspaceHome()
        try:
            (ws.home/'Downloads').mkdir()
            findings=contract.inspect(**ws.kwargs())
            err,commands=self.worktree_main(['add','demo','task','apply'],findings)
            self.assertIsNone(err)
            self.assertTrue(any('worktree' in cmd for cmd in commands))
            self.assertEqual(by_id(findings,'unexpected-home-entry')[0].status,'WARN')
            (ws.home/'repos').mkdir()
            err,commands=self.worktree_main(['add','demo','task','apply'],contract.inspect(**ws.kwargs()))
            self.assertIsInstance(err,model.Refused)
            self.assertFalse(any('worktree' in cmd for cmd in commands))
        finally:ws.cleanup()

    def test_worktree_add_plan_is_never_guarded(self):
        err, commands = self.worktree_main(['add', 'demo', 'task'], self.misplaced())
        self.assertIsNone(err)

    def test_worktree_add_proceeds_when_only_policy_drifts(self):
        drift = [contract.finding('orca-workspace-policy', 'DRIFT', 'x', '50-ce-projects.conf')]
        err, commands = self.worktree_main(['add', 'demo', 'task', 'apply'], drift)
        self.assertIsNone(err); self.assertTrue(any('worktree' in c_ for c_ in commands))

    def test_registry_mutation_is_refused_before_the_lock(self):
        locked = []
        with patch.object(w.c, 'require_host'), patch.object(w.c, 'config', return_value={'repos': [], 'writable_profiles': [], 'home_entries': []}), \
             patch.object(w, 'plan', return_value={'action': 'add-repo', 'repo': 'x', 'paths': []}), \
             patch.object(w.c, 'lock', side_effect=lambda p: locked.append(p)), \
             patch.object(contract, 'inspect', return_value=self.misplaced()), \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(model.Refused) as e:
                w.main(['add-repo', 'x', 'apply'])
        self.assertIn('workspace_registry_mutation', str(e.exception)); self.assertEqual(locked, [])

    def test_registry_mutation_inspects_the_dropins_the_registry_module_names(self):
        with patch.object(w.c, 'require_host'), patch.object(w.c, 'config', return_value={'repos': []}), \
             patch.object(w, 'plan', return_value={'action': 'add-repo', 'repo': 'x', 'paths': []}), \
             patch.object(contract, 'inspect', return_value=self.misplaced()) as ins, \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(model.Refused):
                w.main(['add-repo', 'x', 'apply'])
        self.assertEqual(ins.call_args.kwargs, {'dropins': w.DROPINS})

    def test_policy_reconcile_is_allowed_while_workspace_policy_drifts(self):
        drift = [contract.finding('orca-workspace-policy', 'DRIFT', 'x', '50-ce-projects.conf')]
        with patch.object(contract, 'inspect', return_value=drift):
            orca._guard('workspace_policy_reconcile'); orca._guard('workspace_policy_generation')
            with self.assertRaises(model.Refused):
                orca._guard('workspace_registry_mutation')

    def test_policy_generation_is_refused_before_any_file_is_read(self):
        with patch.object(orca, '_guard', side_effect=model.Refused('blocked')), patch.object(orca, 'config') as cfg:
            with self.assertRaises(model.Refused):
                orca._write_policy()
        cfg.assert_not_called()

    def test_activation_is_refused_before_the_service_is_touched(self):
        with patch.object(orca, 'lifecycle_guard'), patch.object(orca, '_guard', side_effect=model.Refused('blocked')), \
             patch.object(orca, 'run') as run:
            with self.assertRaises(model.Refused):
                orca.activate_now('restart')
        run.assert_not_called()

    def test_activation_is_blocked_by_broken_invariant_policy_not_by_workspace_drift(self):
        bad = [contract.finding('orca-invariant-policy', 'FAIL', 'x', '10-ce-security.conf')]
        drift = [contract.finding('orca-workspace-policy', 'DRIFT', 'x', '50-ce-projects.conf')]
        with patch.object(contract, 'inspect', return_value=bad):
            with self.assertRaises(model.Refused):
                orca._guard('orca_activation')
        with patch.object(contract, 'inspect', return_value=drift):
            orca._guard('orca_activation')

    def test_doctor_and_guard_share_one_finding_list(self):
        ws = WorkspaceHome()
        try:
            (ws.home / 'random').mkdir()
            findings = contract.inspect(**ws.kwargs())
            rows = contract.rows(findings)
            self.assertEqual([r['check'] for r in rows], [f.id for f in findings])
            self.assertEqual(contract.blockers(findings, contract.WORKTREE_MUTATION), [])
            self.assertEqual(by_id(findings,'unexpected-home-entry')[0].status,'WARN')
        finally:
            ws.cleanup()


class RendererTests(unittest.TestCase):
    def setUp(self):
        self.ws = WorkspaceHome()

    def tearDown(self):
        self.ws.cleanup()

    def test_rows_keep_the_shape_the_doctor_and_console_read(self):
        rows = contract.rows(contract.inspect(**self.ws.kwargs()))
        self.assertEqual(set(rows[0]), {'level', 'check', 'detail'})
        state = [r for r in rows if r['check'] == 'registered-root-state'][0]
        self.assertIsInstance(state['detail'], dict)

    def test_workspace_audit_is_the_contract_engine(self):
        """The doctor renders the same findings the guards enforce; there is no second rule set."""
        with patch.object(contract, 'inspect', return_value=[contract.finding('workspace', 'PASS', 'ok')]) as ins:
            rows = w.audit(True)
        self.assertEqual(rows, [{'level': 'PASS', 'check': 'workspace', 'detail': 'ok'}])
        self.assertEqual(ins.call_args.args, (True,)); self.assertEqual(ins.call_args.kwargs, {'dropins': w.DROPINS})

    def test_payload_is_schema_2_with_a_domain_summary(self):
        d = contract.payload(contract.inspect(**self.ws.kwargs()))
        self.assertEqual(d['schema_version'], 2)
        self.assertEqual(set(d['summary']), set(contract.DOMAINS))
        self.assertEqual(set(d['findings'][0]), {'id', 'domain', 'status', 'detail', 'subject', 'blocks', 'repairable_by'})

    def test_render_groups_by_domain_and_names_blocked_operations(self):
        (self.ws.dropins / '50-ce-projects.conf').write_text('x')
        text = contract.render(contract.inspect(**self.ws.kwargs()))
        self.assertIn('HOME / PROJECT LAYOUT', text); self.assertIn('ORCA PROJECT POLICY', text)
        self.assertIn('Runtime policy: FAIL', text); self.assertIn('Layout:         PASS', text)
        self.assertIn('workspace_registry_mutation', text)
        self.assertIn('orca_activation', text)

    def test_drift_is_graded_as_a_warning_with_its_own_glyph(self):
        self.assertEqual(contract.SEVERITY[contract.DRIFT], contract.SEVERITY[contract.WARN])
        self.assertIs(contract.GLYPH, c.GLYPHS_BY_LEVEL)
        self.assertNotEqual(contract.GLYPH[contract.DRIFT], contract.GLYPH[contract.WARN])


class BaselineTests(unittest.TestCase):
    def test_new_violations_are_those_absent_from_the_baseline(self):
        before = [contract.finding('misplaced-worktree', 'FAIL', 'a', '/a')]
        after = before + [contract.finding('forbidden-root', 'FAIL', 'b', '/b'),
                          contract.finding('git-in-tool-state', 'WARN', 'c', '/c')]
        new = contract.new_violations(contract.baseline(before), contract.baseline(after))
        self.assertEqual(new, [['forbidden-root', '/b']])
        self.assertEqual(contract.new_violations(contract.baseline(after), contract.baseline(before)), [])


class OrcaGenerationTests(unittest.TestCase):
    """Which policy the live process runs under, distinct from what is staged."""

    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.rec = pathlib.Path(self.t.name) / 'orca-generation.json'
        self.q = patch.object(orca, 'GENERATION', self.rec); self.q.start()

    def tearDown(self):
        self.q.stop(); self.t.cleanup()

    def facts(self, inv='abc', active='active', started='5000000'):
        return {'InvocationID': inv, 'ActiveState': active, 'MainPID': '7', 'ActiveEnterTimestampMonotonic': started}

    def test_record_for_the_current_invocation_wins(self):
        self.rec.write_text(json.dumps({'generation': 'g1', 'invocation_id': 'abc'}))
        with patch.object(orca, 'disk_generation', return_value='g2'):
            r = orca.running_generation(self.facts())
        self.assertEqual((r['generation'], r['basis']), ('g1', 'record'))

    def test_a_record_from_another_invocation_is_not_trusted(self):
        self.rec.write_text(json.dumps({'generation': 'g1', 'invocation_id': 'old'}))
        with patch.object(orca, 'disk_generation', return_value='g2'), \
             patch.object(orca, '_policy_mtime_monotonic', return_value=9.0):
            r = orca.running_generation(self.facts(started='5000000'))
        self.assertEqual(r['generation'], None); self.assertEqual(r['basis'], None)

    def test_a_start_after_the_last_policy_write_derives_running_from_disk(self):
        with patch.object(orca, 'disk_generation', return_value='g2'), \
             patch.object(orca, '_policy_mtime_monotonic', return_value=4.0):
            r = orca.running_generation(self.facts(started='5000000'))
        self.assertEqual((r['generation'], r['basis']), ('g2', 'start-time'))

    def test_a_stopped_service_runs_nothing(self):
        r = orca.running_generation(self.facts(active='inactive'))
        self.assertEqual((r['active'], r['generation']), (False, None))

    def test_a_refused_probe_is_unknown_not_stopped(self):
        with patch.object(orca, '_service_facts', return_value=None):
            r = orca.running_generation()
        self.assertEqual(r['active'], None)

    def test_policy_state_distinguishes_pending_activation_from_drift(self):
        cases = [('g', 'g', {'generation': 'g', 'basis': 'record', 'active': True}, 'CURRENT'),
                 ('g', 'g', {'generation': 'old', 'basis': 'record', 'active': True}, 'PENDING_ACTIVATION'),
                 ('g', 'h', {'generation': 'h', 'basis': 'record', 'active': True}, 'DRIFT'),
                 ('g', 'g', {'generation': None, 'basis': None, 'active': False}, 'STOPPED'),
                 ('g', 'g', {'generation': None, 'basis': None, 'active': True}, 'NOT_TESTED'),
                 ('g', None, {'generation': None, 'basis': None, 'active': True}, 'UNCONFIGURED')]
        for expected, disk, running, state in cases:
            with self.subTest(state), patch.object(orca, 'expected_generation', return_value=expected), \
                 patch.object(orca, 'disk_generation', return_value=disk), \
                 patch.object(orca, 'running_generation', return_value=dict(running, invocation_id='i')), \
                 patch.object(orca, 'pending', return_value=None):
                self.assertEqual(orca.policy_state()['state'], state)

    def test_activate_now_records_the_generation_it_loaded(self):
        # No staged marker (a positive absence), as in the policy_state test above. The marker path points at an
        # absent temporary file so nothing touches the host's marker.
        pending = pathlib.Path(self.t.name) / 'pending.json'
        with patch.object(orca, 'PENDING', pending), patch.object(orca, 'pending', return_value=None), \
             patch('ce_orca_window._service', return_value={'ActiveState': 'inactive', 'MainPID': '0', 'ControlGroup': ''}), \
             patch('ce_orca_window._write_once'), \
             patch.object(orca, 'lifecycle_guard'), \
             patch.object(orca, 'status', return_value={'inspected': True, 'errors': []}), \
             patch.object(orca, 'run'), patch.object(orca, 'latest_ready', return_value={}), \
             patch.object(orca, '_guard'), \
             patch.object(orca, '_service_facts', return_value=self.facts(inv='live')), \
             patch.object(orca, 'disk_generation', return_value='g9'), \
             patch('pathlib.Path.read_text', return_value='boot\n'), \
             contextlib.redirect_stdout(io.StringIO()):
            orca.activate_now('restart')
        rec = json.loads(self.rec.read_text())
        self.assertEqual((rec['generation'], rec['invocation_id'], rec['action']), ('g9', 'live', 'restart'))

    def test_activate_now_refuses_an_unreadable_marker_before_any_unit_command(self):
        # The original placeholder marker, read by the real reader: unreadable is unknown, never 'nothing pending'.
        import ce_orca_window
        pending = pathlib.Path(self.t.name) / 'pending.json'; pending.write_text('{}')
        with patch.object(orca, 'PENDING', pending), patch.object(orca, 'lifecycle_guard'), \
             patch.object(orca, 'status', return_value={'inspected': True, 'errors': []}), \
             patch.object(orca, 'run') as run, patch.object(orca, 'latest_ready', return_value={}), \
             patch.object(orca, '_guard'), \
             patch.object(orca, '_service_facts', return_value=self.facts(inv='live')), \
             patch.object(orca, 'disk_generation', return_value='g9'), \
             patch('pathlib.Path.read_text', return_value='boot\n'), \
             contextlib.redirect_stdout(io.StringIO()), self.assertRaises(ce_orca_window.Unknown):
            orca.activate_now('restart')
        run.assert_not_called()
        self.assertFalse(self.rec.exists(), 'no generation record without an activation')

    def test_an_unwritable_record_does_not_fail_a_real_activation(self):
        with patch.object(orca, 'GENERATION', pathlib.Path('/proc/nope/x')), \
             patch.object(orca, '_service_facts', return_value={}), patch.object(orca, 'disk_generation', return_value='g'), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            orca.record_generation('start')
        self.assertIn('NOT_TESTED', out.getvalue())


class ActivationFindingTests(unittest.TestCase):
    def test_pending_activation_is_distinct_from_drift(self):
        pending = {'state': 'PENDING_ACTIVATION', 'disk': 'new', 'running': {'generation': 'old'}}
        f = contract.activation_findings({}, pending)[0]
        self.assertEqual((f.id, f.status, f.domain, f.blocks), ('orca-policy-activation', 'WARN', 'runtime_policy', ()))
        self.assertIn('activate apply', f.repairable_by or 'sudo omctl host orca activate apply')
        self.assertEqual(contract.summary([f])['runtime_policy'], 'WARN')
        self.assertEqual(contract.exit_code([f]), 1)

    def test_current_stopped_and_unknown_states(self):
        for state, status in (('CURRENT', 'PASS'), ('STOPPED', 'INFO'), ('NOT_TESTED', 'NOT_TESTED')):
            with self.subTest(state):
                f = contract.activation_findings({}, {'state': state, 'running': {}})[0]
                self.assertEqual(f.status, status)
        self.assertEqual(contract.activation_findings({}, {'state': 'DRIFT', 'running': {}}), [], 'the file comparison already reports drift')

    def test_a_failed_live_inspection_is_not_tested(self):
        with patch.dict(sys.modules, {'ce_orca': None}):
            f = contract.activation_findings({})[0]
        self.assertEqual(f.status, 'NOT_TESTED')

    def test_the_live_state_comes_from_ce_orca_when_not_supplied(self):
        ws = WorkspaceHome()
        try:
            kw = ws.kwargs(); kw.pop('policy')
            with patch.object(orca, 'policy_state', return_value={'state': 'CURRENT', 'running': {'generation': 'g'}}) as ps:
                f = contract.inspect(**kw)
            ps.assert_called_once_with(ws.cfg)
            self.assertEqual(by_id(f, 'orca-policy-activation')[0].status, 'PASS')
        finally:
            ws.cleanup()


class DoctorRendererTests(unittest.TestCase):
    def setUp(self):
        self.ws = WorkspaceHome()

    def tearDown(self):
        self.ws.cleanup()

    def doctor(self, *argv):
        out = io.StringIO(); real = contract.inspect
        with patch.object(contract, 'inspect', side_effect=lambda deep=False, **kw: real(deep, **self.ws.kwargs())), \
             patch.object(contract, 'sidebar_findings', return_value=[]), contextlib.redirect_stdout(out):
            code = w.audit_main(list(argv))
        return code, out.getvalue()

    def test_json_is_schema_2(self):
        code, out = self.doctor('--json')
        d = json.loads(out)
        self.assertEqual(d['schema_version'], 2); self.assertEqual(d['summary']['layout'], 'PASS')
        self.assertEqual(code, 0)

    def test_text_is_grouped_with_a_summary(self):
        code, out = self.doctor()
        self.assertIn('OS PROJECT CHECK', out); self.assertIn('Summary', out); self.assertIn('No operation is blocked.', out)

    def test_exit_2_only_for_layout_or_authority_failure(self):
        (self.ws.home / 'repos').mkdir()
        self.assertEqual(self.doctor()[0], 2)

    def test_retired_orca_restrictions_are_runtime_attention(self):
        (self.ws.dropins / '50-ce-projects.conf').write_text('x')
        code, out = self.doctor()
        self.assertEqual(code, 1); self.assertIn('Runtime policy: FAIL', out); self.assertIn('Layout:         PASS', out)

    def test_exit_1_for_ordinary_home_clutter(self):
        (self.ws.home/'Downloads').mkdir()
        code,out=self.doctor()
        self.assertEqual(code,1)
        self.assertIn('! unexpected-home-entry',out)
        self.assertIn('No operation is blocked.',out)

    def test_the_doctor_has_no_private_pending_activation_rule(self):
        """The contract supplies the activation row and the doctor never reads
        orca-pending.json itself, so one place decides what pending means."""
        src = (ROOT / 'kit/lib/ce_doctor.py').read_text()
        self.assertNotIn('orca-pending.json', src); self.assertNotIn('orca-pending-activation', src)
        self.assertIn('ce_projects.audit(', src)

    def test_the_audit_timer_unit_treats_drift_as_success(self):
        unit = (ROOT / 'kit/templates/ce-project-audit.service').read_text()
        self.assertIn('SuccessExitStatus=1', unit)


class RootStateSentenceTests(unittest.TestCase):
    def test_the_root_state_advisory_reads_as_counts_and_names_only_the_odd_ones(self):
        states = {'a': 'GIT', 'b': 'GIT', 'c': 'EMPTY', 'd': 'NO HEAD'}
        f = contract.finding('registered-root-state', contract.INFO, json.dumps(states, sort_keys=True))
        text = contract.render([f])
        self.assertIn('4 registered roots: 2 GIT; 1 EMPTY (c); 1 NO HEAD (d)', text)
        self.assertNotIn('{', text)
        self.assertEqual(contract.rows([f])[0]['detail'], states, '--json keeps the map')


GIT_ENV = {'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_AUTHOR_NAME': 't',
           'GIT_AUTHOR_EMAIL': 't@example.invalid', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid',
           'PATH': '/usr/bin:/bin'}
CODEX_CACHE = '.local/state/codex/.tmp/plugins'
ORCA_CACHE = '.config/orca/codex-runtime-home/home/.tmp/plugins'


class ToolStateLayoutTests(unittest.TestCase):
    """SEAL #97 R11 / PES #101: Git in tool state is classified by layout. A recognised tool cache is INFO
    whatever its content; everything else stays visible with its own reason. Fixtures are real repositories;
    classification itself runs nothing and changes nothing."""

    def setUp(self):
        self.ws = WorkspaceHome()
        self.addCleanup(self.ws.t.cleanup)
        self.home = self.ws.home

    def git(self, root, *args):
        # No automatic maintenance: Git otherwise detaches it after a commit, and its lock files appear and
        # vanish under .git while a test classifies the repository (hosted CI saw it, F15).
        subprocess.run(['git', '-C', str(root), '-c', 'maintenance.auto=false', '-c', 'gc.auto=0', *args],
                       check=True, capture_output=True,
                       env=dict(GIT_ENV, HOME=str(self.home)))

    def cache(self, rel=CODEX_CACHE, marker=True):
        root = self.home / rel
        (root / 'plugins/demo').mkdir(parents=True)
        (root / 'plugins/demo/plugin.json').write_text('{}\n')
        if marker:
            (root / '.agents/plugins').mkdir(parents=True)
            (root / '.agents/plugins/marketplace.json').write_text('{"plugins": []}\n')
        self.git(root, 'init', '-q')
        self.git(root, 'add', '-A')
        self.git(root, 'commit', '-q', '-m', 'snapshot')
        return root

    def rows(self):
        return {f.subject: f for f in contract.tool_state_git(self.home)}

    def classify(self, root):
        return self.rows()[str(root)]

    def assert_warn(self, root, words):
        f = self.classify(root)
        self.assertEqual((f.status, f.domain, f.blocks), ('WARN', 'advisory', ()), f.detail)
        self.assertIn(words, f.detail)
        return f

    def test_both_configured_caches_are_informational_layout_not_verification(self):
        for rel in (CODEX_CACHE, ORCA_CACHE):
            root = self.cache(rel)
            f = self.classify(root)
            self.assertEqual((f.status, f.domain, f.blocks), ('INFO', 'advisory', ()), f.detail)
            self.assertIn('recognised layout', f.detail)
            self.assertIn('not a content or snapshot verification', f.detail)
            self.assertNotIn('verified clean', f.detail)
        findings = contract.inspect(True, **self.ws.kwargs())
        self.assertEqual(contract.exit_code(findings), 0, 'only recognised caches: nothing worth a look')

    def test_ordinary_cache_updates_stay_informational(self):
        root = self.cache()
        (root / 'plugins/demo/plugin.json').write_text('{"v": 2}\n')
        self.git(root, 'commit', '-q', '-am', 'next snapshot')
        self.assertEqual(self.classify(root).status, 'INFO', 'a new commit needs no CE review')
        self.git(root, 'checkout', '-q', '--detach', 'HEAD~1')
        self.assertEqual(self.classify(root).status, 'INFO', 'a moved HEAD')
        (root / 'plugins/demo/plugin.json').write_text('{"v": 3}\n')
        (root / 'plugins/new.json').write_text('{}\n')
        self.assertEqual(self.classify(root).status, 'INFO', 'dirty and untracked files')

    def test_unrecognised_lookalike_sibling_and_nested_repositories_stay_visible(self):
        root = self.cache()
        for rel in ('.local/state/codex/.tmp/plugins-old', '.local/state/codex/.tmp/other', '.config/tool'):
            other = self.home / rel
            other.mkdir(parents=True)
            self.git(other, 'init', '-q')
            self.assert_warn(other, 'not a recognised tool cache')
        nested = root / 'plugins/demo'
        self.git(nested, 'init', '-q')
        self.assert_warn(nested, 'not a recognised tool cache')
        self.assertEqual(self.classify(root).status, 'INFO', 'the cache itself is still recognised')

    def test_a_repository_at_a_skipped_cache_folder_name_is_still_reported(self):
        root = self.home / '.config/tool/npm'
        root.mkdir(parents=True)
        self.git(root, 'init', '-q')
        self.assert_warn(root, 'not a recognised tool cache')

    def test_redirected_or_suspicious_structure_at_a_recognised_location_is_a_warning(self):
        cases = {
            'pointer': lambda r: (shutil.rmtree(r / '.git'), (r / '.git').write_text('gitdir: /elsewhere\n')),
            'gitdir-symlink': lambda r: (shutil.move(str(r / '.git'), str(r / 'real-git')), (r / '.git').symlink_to(r / 'real-git')),
            'commondir': lambda r: (r / '.git/commondir').write_text('/elsewhere\n'),
            'alternates': lambda r: (r / '.git/objects/info/alternates').write_text('/elsewhere/objects\n'),
            'http-alternates': lambda r: (r / '.git/objects/info/http-alternates').write_text('https://x/\n'),
            'worktree': lambda r: self.git(r, 'config', 'core.worktree', '/elsewhere'),
            'bare': lambda r: self.git(r, 'config', 'core.bare', 'true'),
            'hooks': lambda r: self.git(r, 'config', 'core.hooksPath', '/tmp/hooks'),
            'fsmonitor': lambda r: self.git(r, 'config', 'core.fsmonitor', '/tmp/monitor'),
            'include': lambda r: self.git(r, 'config', 'include.path', '/tmp/extra'),
            'include-if': lambda r: self.git(r, 'config', 'includeIf.gitdir:/x/.path', '/tmp/extra'),
            'header-line': lambda r: (r / '.git/config').write_text('[core] worktree = /elsewhere\n'),
            'no-marker': lambda r: (r / '.agents/plugins/marketplace.json').unlink(),
            'group-writable': lambda r: os.chmod(r, 0o775),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.tearDown_cache()
                root = self.cache()
                change(root)
                f = self.classify(root)
                self.assertEqual(f.status, 'WARN', name + ': ' + f.detail)
                self.assertIn('Codex plugin marketplace cache location, but', f.detail)

    def test_review_findings_structure_and_configuration_variants_are_warnings(self):
        # Independent review of 0d8862f (F1-F3, F6): bare spellings, execution settings outside the old deny
        # list, redirected metadata and writable or foreign parents must never read INFO.
        def config(text):
            # The format version is present, so each case is WARN for its own reason (fourth delta review).
            text = text.replace('[core]\n', '[core]\n\trepositoryformatversion = 0\n', 1)
            return lambda r: (r / '.git/config').write_text(text)

        def outside(rel):
            def move(r):
                target = self.home / '.cache/moved' / rel.replace('/', '_')
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(r / rel), str(target))
                (r / rel).symlink_to(target)
            return move
        cases = {
            'bare quoted': config('[core]\n\tbare = "true"\n'),
            'bare commented': config('[core]\n\tbare = true # explanation\n'),
            'bare continued': config('[core]\n\tbare = tr\\\nue\n'),
            'bare last wins': config('[core]\n\tbare = false\n\tbare = "true"\n'),
            'bare key only': config('[core]\n\tbare\n'),
            'filter': config('[core]\n\tbare = false\n[filter "demo"]\n\tclean = /bin/false\n'),
            'credential helper': config('[core]\n\tbare = false\n[credential]\n\thelper = !/bin/false\n'),
            'external diff': config('[core]\n\tbare = false\n[diff]\n\texternal = /bin/false\n'),
            'subsection': config('[core "demo"]\n\tworktree = /elsewhere\n'),
            'unparseable': config('[core\n'),
            'objects linked out': outside('.git/objects'),
            'refs linked out': outside('.git/refs'),
            'HEAD linked out': outside('.git/HEAD'),
            'marker folder linked out': outside('.agents'),
            'HEAD missing': lambda r: (r / '.git/HEAD').unlink(),
            'writable parent': lambda r: os.chmod(r.parent, 0o777),
            'writable config': lambda r: os.chmod(r / '.git/config', 0o666),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.tearDown_cache()
                root = self.cache()
                change(root)
                f = self.classify(root)
                self.assertEqual(f.status, 'WARN', name + ': ' + f.detail)
        self.tearDown_cache()
        root = self.cache()
        (root / '.git/config').write_text('[core]\n\trepositoryformatversion = 0\n\tworktree = /elsewhere\n')
        self.assertIn('core.worktree', self.classify(root).detail, 'named as Git names it')

    def test_delta_review_metadata_and_syntax_findings(self):
        # Delta review of 934e363 (F1, F3, F7): Git-invalid syntax, nested metadata redirects, writable or
        # unreadable metadata folders and a writable home are warnings; Git's own false spellings are not.
        def config(raw):
            raw = raw.replace(b'[core]\n', b'[core]\n\trepositoryformatversion = 0\n', 1)
            return lambda r: (r / '.git/config').write_bytes(raw)

        def linked(rel):
            def move(r):
                target = self.home / '.cache/moved' / rel.replace('/', '_')
                target.parent.mkdir(parents=True, exist_ok=True)
                (r / rel).mkdir(parents=True, exist_ok=True)
                shutil.move(str(r / rel), str(target))
                (r / rel).symlink_to(target)
            return move

        def writable(rel):
            def change(r):
                (r / rel).mkdir(parents=True, exist_ok=True)
                os.chmod(r / rel, 0o777)
            return change
        warns = {
            'raw newline in a quoted value': config(b'[core]\nbare=false\nfilemode="tr\nue"\n'),
            'objects/info linked out': linked('.git/objects/info'),
            'objects/pack linked out': linked('.git/objects/pack'),
            'refs/heads linked out': linked('.git/refs/heads'),
            'refs/tags linked out': linked('.git/refs/tags'),
            'objects/info writable': writable('.git/objects/info'),
            'refs/heads writable': writable('.git/refs/heads'),
            'home writable': lambda r: os.chmod(self.home, 0o777),
        }
        for name, change in warns.items():
            with self.subTest(name):
                self.tearDown_cache()
                os.chmod(self.home, 0o700)
                root = self.cache()
                change(root)
                f = self.classify(root)
                self.assertEqual(f.status, 'WARN', name + ': ' + f.detail)
        os.chmod(self.home, 0o700)
        # Fifth delta review: the ordinary layout is the form Git writes, so other spellings Git also reads
        # (a byte order mark, CRLF, a continuation, quotes, upper case) are WARN by design, never INFO.
        v0 = b'\trepositoryformatversion = 0\n'
        spelled = {'byte order mark': b'\xef\xbb\xbf[core]\n' + v0 + b'\tbare = false\n',
                   'CRLF continuation': b'[core]\r\n\trepositoryformatversion = 0\r\n\tbare = fa\\\r\nlse\r\n',
                   'CRLF lines': b'[core]\r\n\trepositoryformatversion = 0\r\n\tbare = false\r\n',
                   'quoted': b'[core]\n' + v0 + b'\tbare = "false"\n',
                   'upper case': b'[core]\n' + v0 + b'\tbare = FALSE\n'}
        for name, raw in spelled.items():
            with self.subTest(name):
                self.tearDown_cache()
                root = self.cache()
                (root / '.git/config').write_bytes(raw)
                f = self.classify(root)
                self.assertEqual(f.status, 'WARN', name + ': ' + f.detail)
        self.tearDown_cache()
        root = self.cache()
        (root / '.git/config').write_bytes(b'[core]\n' + v0 + b'  bare=false\n\n')
        self.assertEqual(self.classify(root).status, 'INFO', 'indentation and spacing Git writes or ignores')

    def test_core_bare_is_info_only_as_the_canonical_false_git_also_reads_as_false(self):
        # Delta reviews (F7, F11, F1 of the third; fifth): INFO only for the spelling Git writes, false. Never
        # INFO for anything Git does not read as false; other valid spellings stay a visible WARN by design,
        # and no value is parsed as a number.
        values = ['false', 'FALSE', 'no', 'Off', '', '0', '-0', '+0', '00', '0x0', '0X00', '0k', '0M', '0g', '+0k',
                  '-0G', '" false "', '0_0', '0o0', '0x0_0', '08', '1', 'true', '0x1', '1k', 'falsey', '"false"',
                  'fal\\\nse', '0b0', '0B0G', 'fal\rse', '1' * 4301]
        root = self.cache()
        for value in values:
            with self.subTest(value=value):
                config = '[core]\n\trepositoryformatversion = 0\n\tbare = ' + value + '\n'
                (root / '.git/config').write_text(config)
                git = subprocess.run(['git', 'config', '--no-includes', '--file', str(root / '.git/config'), '--bool',
                                      '--get', 'core.bare'], capture_output=True, text=True, env=GIT_ENV)
                git_false = git.returncode == 0 and git.stdout.strip() == 'false'
                canonical = value == 'false'
                f = self.classify(root)
                self.assertEqual(f.status, 'INFO' if git_false and canonical else 'WARN',
                                 repr(value[:40]) + ' git=' + repr((git.returncode, git.stdout.strip())) + ': ' + f.detail)
                if not git_false:
                    self.assertEqual(f.status, 'WARN', 'never INFO for what Git does not read as false')

    def test_every_allowed_key_needs_its_written_value(self):
        # Fourth delta review (F12, F13, F14): key names alone are not the layout. A missing core.bare or format
        # version, a value-less key, a key set twice, a value Git refuses, an extension without format 1, a CR at
        # the end of the file, and a remote that is not plain https are WARN; a tool-written clone stays INFO.
        root = self.cache()
        base = '[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = false\n\tlogallrefupdates = true\n'
        clone = (base + '[remote "origin"]\n\turl = https://github.com/openai/plugins.git\n'
                 '\tfetch = +refs/heads/*:refs/remotes/origin/*\n[branch "main"]\n\tremote = origin\n'
                 '\tmerge = refs/heads/main\n')
        sha256 = base.replace('version = 0', 'version = 1') + '[extensions]\n\tobjectformat = sha256\n'
        for name, text in {'git init': base, 'sha256 repository': sha256}.items():
            with self.subTest(name):
                (root / '.git/config').write_text(text)
                f = self.classify(root)
                self.assertEqual(f.status, 'INFO', name + ': ' + f.detail)
        warns = {'missing bare': (b'[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n', 'does not set core.bare'),
                 'empty configuration': (b'', 'does not set core.repositoryformatversion'),
                 'missing format version': (b'[core]\n\tbare = false\n', 'does not set core.repositoryformatversion'),
                 'broken filemode': (base.encode() + b'\tfilemode = broken\n', 'core.filemode'),
                 'broken format version': (base.replace('version = 0', 'version = broken').encode(), 'repositoryformatversion'),
                 'format version 2': (base.replace('version = 0', 'version = 2').encode(), 'repositoryformatversion'),
                 'value-less bare': (b'[core]\n\trepositoryformatversion = 0\n\tbare\n', 'not in the form Git writes'),
                 'a clone (remote and branch)': (clone.encode(), 'not in the form Git writes'),
                 'a simple remote section': (base.encode() + b'[remote]\n\turl = x\n', 'has a [remote] section'),
                 # Sixth delta review (F22): an empty excluded section, before, between or after allowed ones.
                 'empty section first': (b'[remote]\n' + base.encode(), 'has a [remote] section'),
                 'empty section between': (base.encode() + b'[filter]\n[extensions]\n\tobjectformat = sha1\n',
                                           'has a [filter] section'),
                 'empty section last': (base.encode() + b'[credential]\n', 'has a [credential] section'),
                 'empty include': (base.encode() + b'[include]\n', 'includes other files'),
                 'bare twice': (base.encode() + b'[core]\n\tbare = false\n', 'more than once'),
                 'extension on format 0': (base.encode() + b'[extensions]\n\tobjectformat = sha256\n', 'format version 1'),
                 'CR at the end of the file': (base.encode() + b'\tsymlinks = false\r', 'not in the form Git writes'),
                 'ext remote': (base.encode() + b'[remote "o"]\n\turl = ext::sh -c touch% /tmp/x\n',
                                'not in the form Git writes'),
                 'http remote': (base.encode() + b'[remote "o"]\n\turl = http://example.com/x.git\n',
                                 'not in the form Git writes'),
                 'odd refspec': (base.encode() + b'[remote "o"]\n\tfetch = :refs/x\n', 'not in the form Git writes'),
                 # Fifth delta review (F17-F20): headers Git refuses, refspecs, filters, NUL subsections.
                 'space before the bracket': (base.replace('[core]', '[core ]').encode(), 'not in the form Git writes'),
                 'tab before the bracket': (base.replace('[core]', '[core\t]').encode(), 'not in the form Git writes'),
                 'subsection without a space': (base.encode() + b'[remote"origin"]\n\turl = https://e.com/x.git\n',
                                                'not in the form Git writes'),
                 'paired wildcard refspec': (base.encode() + b'[remote "o"]\n\tfetch = refs/heads/*:refs/x/main\n',
                                             'not in the form Git writes'),
                 'huge filter': (base.encode() + b'[remote "o"]\n\tpartialclonefilter = tree:' + b'9' * 30 + b'\n',
                                 'not in the form Git writes'),
                 'NUL in a subsection': (base.encode() + b'[remote "o\x00x"]\n\turl = https://e.com/x.git\n',
                                         'not in the form Git writes'),
                 'NUL in a value': (base.encode() + b'\tsymlinks = false\x00x\n', 'not in the form Git writes'),
                 'comment': (base.encode() + b'# a comment\n', 'not in the form Git writes'),
                 'non-ASCII': (base.encode() + '\tsymlinks = f\u00e4lse\n'.encode(), 'not in the form Git writes')}
        for name, (raw, words) in warns.items():
            with self.subTest(name):
                (root / '.git/config').write_bytes(raw)
                self.assert_warn(root, words)

    def test_every_informational_configuration_reads_the_same_in_git(self):
        # Fifth delta review: INFO is granted only to a strict subset of Git's syntax. Over a generated corpus
        # of spacing, key case, order and optional keys, every configuration classified INFO is read by Git
        # with exactly the same keys and values, and Git refuses nothing classified INFO.
        import itertools
        import random
        rng = random.Random(97)
        root = self.cache()
        optional = [('filemode', 'true'), ('filemode', 'false'), ('logallrefupdates', 'true'), ('ignorecase', 'false'),
                    ('symlinks', 'true'), ('precomposeunicode', 'false')]
        infos = 0
        for case in range(120):
            keys = [('repositoryformatversion', rng.choice('01')), ('bare', 'false')]
            keys += rng.sample(optional, rng.randrange(0, 3))
            keys = list({k: v for k, v in keys}.items())
            rng.shuffle(keys)
            lines = ['[core]']
            for key, value in keys:
                key = ''.join(ch.upper() if rng.random() < 0.2 else ch for ch in key)
                lines.append(rng.choice(['\t', '', '  ']) + key + rng.choice([' = ', '=', ' =\t']) + value)
            if dict(keys)['repositoryformatversion'] == '1' and rng.random() < 0.5:
                lines += ['[extensions]', '\tobjectformat = ' + rng.choice(['sha1', 'sha256'])]
            text = '\n'.join(itertools.chain(lines, [''] * rng.randrange(0, 2))) + rng.choice(['\n', ''])
            with self.subTest(case=case, text=text):
                (root / '.git/config').write_text(text)
                f = self.classify(root)
                git = subprocess.run(['git', 'config', '--no-includes', '--file', str(root / '.git/config'), '--null',
                                      '--list'], capture_output=True, env=GIT_ENV)
                if f.status != 'INFO':
                    continue
                infos += 1
                self.assertEqual(git.returncode, 0, 'Git refuses a configuration classified INFO')
                listed = sorted(tuple(item.split(b'\n', 1)) for item in git.stdout.split(b'\0') if item)
                ours = sorted((('%s.%s' % (s, k)).encode(), v.encode())
                              for s, k, v in contract.git_config_entries(text))
                self.assertEqual(listed, ours)
        self.assertGreater(infos, 60, 'the corpus exercises the informational form')

    def test_required_metadata_entries_have_their_kind(self):
        # Second delta review (F10): HEAD a folder, objects or refs a file.
        cases = {'HEAD a folder': ('.git/HEAD', True), 'objects a file': ('.git/objects', False),
                 'refs a file': ('.git/refs', False)}
        for name, (rel, folder) in cases.items():
            with self.subTest(name):
                self.tearDown_cache()
                root = self.cache()
                target = root / rel
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
                if folder:
                    target.mkdir()
                    os.chmod(target, 0o755)
                else:
                    target.write_text('x\n')
                    os.chmod(target, 0o644)
                self.assertEqual(self.classify(root).status, 'WARN', name)

    @unittest.skipIf(os.geteuid() == 0, 'root reads anything')
    def test_an_unreadable_metadata_folder_is_never_read_as_absent(self):
        # Delta review F3: an alternates file behind an unreadable folder was treated as absent.
        root = self.cache()
        (root / '.git/objects/info').mkdir(exist_ok=True)
        (root / '.git/objects/info/alternates').write_text('/outside/objects\n')
        os.chmod(root / '.git/objects/info', 0)
        self.addCleanup(os.chmod, root / '.git/objects/info', 0o755)
        f = self.classify(root)
        self.assertEqual(f.status, 'WARN', f.detail)

    def test_the_configuration_read_follows_no_link_placed_after_the_check(self):
        # Delta review F9 (advisory): the read itself refuses a link, so a swap after lstat cannot be read.
        root = self.cache()
        outside = self.home / '.cache/benign-config'
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text('[core]\n\tbare = false\n')
        (root / '.git/config').unlink()
        (root / '.git/config').symlink_to(outside)
        with self.assertRaises(OSError):
            contract._git_config_problem(root / '.git/config', os.getuid())

    def test_a_foreign_owner_anywhere_on_the_way_is_a_warning(self):
        root = self.cache()
        real = os.lstat
        for victim in (root / '.git/config', root.parent, root / '.agents/plugins/marketplace.json'):
            with self.subTest(str(victim.relative_to(self.home))):
                def lstat(path, *a, victim=victim, **k):
                    st = real(path, *a, **k)
                    if pathlib.Path(path) == victim:
                        return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, 4242, st.st_gid,
                                               st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
                    return st
                with patch('os.lstat', side_effect=lstat):
                    f = self.classify(root)
                self.assertEqual(f.status, 'WARN', f.detail)
                self.assertIn('not owned by the home owner', f.detail)

    def test_a_repository_nested_under_a_skipped_folder_name_inside_a_cache_is_reported(self):
        # Review F4: inside a recognised cache nothing is pruned.
        root = self.cache()
        nested = root / 'node_modules/other'
        nested.mkdir(parents=True)
        self.git(nested, 'init', '-q')
        self.assertEqual(self.classify(root).status, 'INFO')
        self.assert_warn(nested, 'not a recognised tool cache')

    def tearDown_cache(self):
        shutil.rmtree(self.home / '.local/state/codex', ignore_errors=True)

    def test_a_cache_reached_through_a_symbolic_link_is_still_classified_and_not_trusted(self):
        real = self.home / '.cache/elsewhere/plugins'
        real.parent.mkdir(parents=True)
        self.cache('.cache/elsewhere/plugins')
        (self.home / '.local/state/codex/.tmp').mkdir(parents=True)
        (self.home / CODEX_CACHE).symlink_to(real)
        self.assert_warn(self.home / CODEX_CACHE, 'is a symbolic link')
        shutil.rmtree(self.home / '.local/state/codex')
        (self.home / '.local/state').mkdir(exist_ok=True)
        (self.home / '.local/state/codex').symlink_to(self.home / '.cache/elsewhere-codex')
        self.cache('.cache/elsewhere-codex/.tmp/plugins')
        self.assert_warn(self.home / CODEX_CACHE, 'is a symbolic link')

    def test_a_checkout_in_the_retired_task_location_names_the_storage_contract(self):
        root = self.home / '.local/state/ce-dev/tasks/project.example.com/verify-clean/x/tree'
        root.mkdir(parents=True)
        self.git(root, 'init', '-q')
        f = self.assert_warn(root, 'retired task location')
        self.assertIn('~/.cache/ce-dev/tasks/REPO/TASK', f.detail)
        self.assertIn('~/archive/REPO', f.detail, 'review F5: the whole storage contract')
        self.assertIn('never move it to silence this check', f.detail)

    def test_the_retired_location_matches_the_installer(self):
        import ce_install
        self.assertEqual(contract.RETIRED_TASKS, ce_install.RETIRED_PROFILE)

    @unittest.skipIf(os.geteuid() == 0, 'root reads anything')
    def test_unreadable_metadata_is_an_observation_error_not_a_clean_result(self):
        root = self.cache()
        os.chmod(root / '.git/config', 0)
        self.addCleanup(os.chmod, root / '.git/config', 0o644)
        self.assert_warn(root, 'unreadable')

    def test_classification_runs_nothing_and_changes_nothing(self):
        roots = [self.cache(), self.cache(ORCA_CACHE)]
        other = self.home / '.config/tool'
        other.mkdir(parents=True)
        self.git(other, 'init', '-q')

        def snapshot():
            out = {}
            for base in roots + [other]:
                for dirpath, dirs, files in os.walk(base):
                    for name in dirs + files:
                        p = pathlib.Path(dirpath) / name
                        st = p.lstat()
                        out[str(p)] = (st.st_mode, st.st_mtime_ns, p.read_bytes() if p.is_file() and not p.is_symlink() else None)
            return out

        before = snapshot()

        def refuse(*a, **k):
            raise AssertionError('classification must execute nothing')
        with patch('subprocess.run', refuse), patch('subprocess.Popen', refuse), patch('os.system', refuse), \
                patch('os.execv', refuse), patch('os.execvp', refuse), patch('os.posix_spawn', refuse):
            rows = contract.tool_state_git(self.home)
        self.assertEqual(sorted(f.status for f in rows), ['INFO', 'INFO', 'WARN'])
        self.assertEqual(snapshot(), before, 'paths, modes, times and contents unchanged')

    def test_descriptor_use_is_bounded_on_a_large_cache(self):
        root = self.cache()
        for i in range(5000):
            (root / 'plugins/demo' / ('f%04d.json' % i)).write_text('{}\n')
        script = ('import resource, sys, pathlib; sys.path.insert(0, %r); '
                  'resource.setrlimit(resource.RLIMIT_NOFILE, (24, 24)); '
                  'import ce_project_contract as c; '
                  'print(" ".join(sorted(f.status for f in c.tool_state_git(pathlib.Path(%r)))))'
                  % (str(ROOT / 'kit/lib'), str(self.home)))
        done = subprocess.run([sys.executable, '-I', '-c', script], capture_output=True, text=True, timeout=120)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, 'INFO'), done.stderr[-800:])

    def test_tool_cache_rows_block_nothing_and_stay_out_of_session_baselines(self):
        self.cache()
        bad = self.home / '.config/tool'
        bad.mkdir(parents=True)
        self.git(bad, 'init', '-q')
        findings = contract.inspect(True, **self.ws.kwargs())
        for cap in contract.ALL:
            self.assertEqual(contract.blockers(findings, cap), [])
        self.assertNotIn('git-in-tool-state', {v[0] for v in contract.baseline(findings)['violations']})

    def test_the_doctor_counts_recognised_caches_as_information_and_gives_warnings_a_next_step(self):
        import ce_doctor
        self.assertEqual(ce_doctor.category({'check': 'git-in-tool-state', 'level': 'INFO'}), 'info')
        self.assertIsNotNone(ce_doctor.remedy({'check': 'git-in-tool-state', 'level': 'WARN'}, False))


class SidebarAdvisoryTests(unittest.TestCase):
    """#654 item 7: `omctl projects check` lists Sidebar-rule breaks; enforcement never reads Orca for them."""
    HOME = pathlib.Path('/home/j3w1')
    CFG = {'repos': ['os', 'pod']}

    def tree(self, repo, task, name, parent='p', main=False, host='local'):
        if parent == 'p':
            parent = 'os/director' if task == 'lead' else f'{repo}/lead'
        return {'path': str(self.HOME / 'worktrees' / repo / task), 'displayName': name, 'hostId': host,
                'repo': repo, 'isMainWorktree': main, 'parentWorktreeId': parent, 'worktreeId': f'{repo}/{task}',
                'address': {'worktree': f'identity:wt2:{host}:{repo}/{task}'}}

    def inventory(self, trees, tabs):
        scope = {'hostIds': ['local'], 'omittedHostIds': []}
        # Supply the ordinary ancestors when a fixture is about the child seat or tab.
        trees = list(trees)
        known = {row['worktreeId'] for row in trees}
        for repo in {row['worktreeId'].split('/')[0] for row in trees} & set(self.CFG['repos']):
            if f'{repo}/lead' not in known and any(row['parentWorktreeId'] == f'{repo}/lead' for row in trees):
                trees.append(self.tree(repo, 'lead', f'◆ Lead · {repo}'))
        if 'os/director' not in known:
            trees.append(self.tree('os', 'director', '★ Director', parent=None))

        def read(*argv):
            rows, field = (trees, 'worktrees') if argv[:2] == ('worktree', 'ps') else (tabs, 'terminals')
            return {field: rows, 'truncated': False, 'totalCount': len(rows), 'hostScope': scope}
        return read

    def findings(self, trees, tabs):
        return contract.sidebar_findings(home=self.HOME, cfg=self.CFG, native=self.inventory(trees, tabs),
                                         seats=lambda tabs, inventory, projects: ({}, []))

    def test_parents_names_and_seat_titles_are_reported(self):
        lead = str(self.HOME / 'worktrees/pod/lead')
        coord = str(self.HOME / 'worktrees/os/sidebar-rule-654')
        trees = [self.tree('os', 'director', '★ Director', parent=None),           # the top, by design
                 self.tree('pod', 'lead', '◆ Lead · pod', parent=None),                         # no parent
                 self.tree('os', 'sidebar-rule-654', 'Sidebar rule #654'),
                 self.tree('os', 'workboard-speed-609', None),                       # raw name
                 self.tree('os', 'sample-native-grant-538', 'sample-native-grant-538'),
                 self.tree('os', 'x', 'X', main=True, parent=None),                  # canonical: skipped
                 self.tree('other', 'y', None, parent=None),                                    # unregistered: skipped
                 self.tree('pod', 'laptop-2-seat', None, parent=None, host='laptop-2')]                   # not local: skipped
        tabs = [{'handle': 'term_lead', 'title': 'Lead │ opus/med │ pod', 'worktreePath': lead},
                {'handle': 'term_coord', 'title': 'Coordinator │ sol/med │ Sidebar rule #654', 'worktreePath': coord},
                {'handle': 'term_ok', 'title': 'Coordinator │ sol/med', 'worktreePath': coord},
                {'handle': 'term_worker', 'title': 'Builder │ neon/med │ Isolate OM tests', 'worktreePath': coord},
                {'handle': 'term_shell', 'title': '..-dev-analysts', 'worktreePath': coord}]
        found = self.findings(trees, tabs)
        self.assertTrue(all(f.id == 'sidebar' and f.domain == contract.ADVISORY and f.blocks == () for f in found))
        said = [(f.subject, f.detail) for f in found]
        self.assertEqual([f.status for f in found], [contract.WARN] * 5, said)
        self.assertEqual([f.subject for f in found], [
            lead, str(self.HOME / 'worktrees/os/workboard-speed-609'),
            str(self.HOME / 'worktrees/os/sample-native-grant-538'), 'term_lead', 'term_coord'])
        self.assertIn('has no Orca parent', found[0].detail)
        self.assertIn('shows a raw name: (none)', found[1].detail)
        self.assertIn('(repository, job)', found[3].detail)
        self.assertIn('repeats Sidebar rule #654', found[4].detail)

    def test_a_clean_sidebar_passes_and_an_unread_orca_is_said_not_guessed(self):
        found = self.findings([self.tree('pod', 'fix-7', 'Fix #7')], [])
        self.assertEqual([(f.id, f.status) for f in found], [('sidebar', contract.PASS)])
        for error in (ValueError('incomplete inventory'), OSError('orca-ide missing'),
                      subprocess.TimeoutExpired('orca-ide', 60)):
            def down(*argv, error=error):
                raise error
            found = contract.sidebar_findings(home=self.HOME, cfg=self.CFG, native=down)
            self.assertEqual([(f.id, f.status) for f in found], [('sidebar', contract.INFO)])
        def broken(*argv):
            raise AttributeError('a programming error')
        with self.assertRaises(AttributeError):                    # never hidden as "Orca was not read"
            contract.sidebar_findings(home=self.HOME, cfg=self.CFG, native=broken)

    def test_enforcement_never_reads_the_sidebar(self):
        ws = WorkspaceHome()
        self.addCleanup(ws.cleanup)
        with patch.object(contract, 'sidebar_findings', side_effect=AssertionError('enforcement read Orca')):
            findings = contract.enforce(contract.WORKTREE_MUTATION, findings=contract.inspect(**ws.kwargs()))
        self.assertNotIn('sidebar', [f.id for f in findings])
        self.assertEqual(contract.blockers([contract.finding('sidebar', contract.WARN, 'x')], contract.WORKTREE_MUTATION), [])

    def test_named_placement_checks_task_lab_and_pod_child(self):
        from ce_pod_reads import Row

        task = self.tree('pod', 'task', 'Task #1032')
        child = self.tree('pod', 'builder', 'Build #1032', parent=task['worktreeId'])
        lead = self.tree('pod', 'lead', '◆ Lead · pod')
        director = self.tree('os', 'director', '★ Director', parent=None)
        lab_path = str(self.HOME / '.local/share/ce-dev-analysts')
        lab = dict(director, path=lab_path, isMainWorktree=True, displayName='Lab', worktreeId='lab')
        analyst = dict(lab, path=lab_path + '/sidebar', isMainWorktree=False, displayName='Sidebar review',
                       worktreeId='analyst', parentWorktreeId='lab')
        objective = Row(objective='issue-1032', repository='j3w1/pod', worktree=task['path'], run='run_1032',
                        unaccepted=(('a1', 'task_1032', 'ctx_1032'),))
        worker = {'resource': {'worktreeId': child['worktreeId']},
                  'runId': objective.run, 'taskId': 'task_1032', 'dispatchId': 'ctx_1032'}
        reply = {'ok': True, 'result': {'workers': [worker], 'scope': {'source': 'flag', 'run': objective.run},
                                       'page': {'limit': 100, 'total': 1, 'hasMore': False, 'nextCursor': None}}}
        parents, complete = contract.sidebar_worker_parents(lambda *args: reply, [objective])
        self.assertTrue(complete)
        trees = [director, lead, task, child, lab, analyst]
        self.assertEqual(list(contract.sidebar_placement(trees, self.CFG['repos'], home=self.HOME,
                                                         worker_parents=parents)), [])
        lead['parentWorktreeId'] = None
        task['parentWorktreeId'] = director['worktreeId']
        child['parentWorktreeId'] = lead['worktreeId']
        analyst['parentWorktreeId'] = None
        found = list(contract.sidebar_placement(trees, self.CFG['repos'], home=self.HOME, worker_parents=parents))
        self.assertEqual([row.subject for row in found], [lead['path'], task['path'], child['path'], analyst['path']])
        for row, name in zip(found, ('◆ Lead · pod', 'Task #1032', 'Build #1032', 'Sidebar review')):
            self.assertTrue(row.detail.startswith(name), row.detail)
        self.assertIn('its Pod coordinator', found[2].detail)
        self.assertIn('Lab', found[3].detail)

    def test_released_workers_shared_runs_and_repo_row_parent_follow_lead_hierarchy(self):
        from ce_pod_reads import Row

        director = self.tree('os', 'director', '★ Director', parent=None)
        theme_repo = {
            'hostId': 'local', 'isArchived': False, 'isMainWorktree': True,
            'path': str(self.HOME / 'dev/theme'), 'displayName': 'theme',
            'parentWorktreeId': None, 'worktreeId': 'theme::repo',
        }
        theme_lead = self.tree('theme', 'lead', '◆ Lead · theme', parent=director['worktreeId'])
        reconcile = self.tree('theme', 'c3-17-ledger-reconcile', 'C3-17 ledger reconcile',
                              parent=theme_repo['worktreeId'])
        budget = self.tree('theme', 'job-budget-report', 'Budget report', parent=theme_lead['worktreeId'])
        retained_child = self.tree('theme', 'build-reconcile', 'Build reconcile', parent=theme_lead['worktreeId'])
        docs_base = self.tree('theme', 'job-c6-02-docs-kit-base', 'C6-02 docs kit base', parent=theme_lead['worktreeId'])
        docs_nav = self.tree('theme', 'job-c6-03-docs-nav', 'C6-03 docs nav', parent=theme_lead['worktreeId'])

        obj_reconcile = Row(
            objective='issue-257', repository='j3w1/theme', worktree=reconcile['path'], run='run_reconcile',
            assignment_records=({'assignment': 'a1', 'role': 'implement', 'void': False},),
        )
        obj_docs_base = Row(
            objective='issue-297', repository='j3w1/theme', worktree=docs_base['path'], run='run_shared',
            assignment_records=({'assignment': 'a1', 'role': 'implement', 'void': False},),
        )
        obj_docs_nav = Row(
            objective='issue-298', repository='j3w1/theme', worktree=docs_nav['path'], run='run_shared',
            assignment_records=(),
        )
        workers_by_run = {
            'run_reconcile': [
                {'runId': 'run_reconcile', 'resource': {
                    'worktreeId': 'r1::' + budget['path'],
                    'ownershipState': 'released', 'releaseState': 'released', 'retainedReason': None,
                }},
                {'runId': 'run_reconcile', 'resource': {
                    'worktreeId': retained_child['worktreeId'],
                    'ownershipState': 'owned', 'releaseState': 'retained', 'retainedReason': 'user_requested',
                }},
            ],
            'run_shared': [
                {'runId': 'run_shared', 'resource': {
                    'worktreeId': 'r1::' + docs_nav['path'],
                    'ownershipState': 'owned', 'releaseState': 'not_requested', 'retainedReason': None,
                }},
            ],
        }
        called_runs = []

        def fake_read(*args):
            run_id = args[args.index('--run') + 1]
            called_runs.append(run_id)
            workers = workers_by_run[run_id]
            return {'ok': True, 'result': {
                'workers': workers, 'scope': {'source': 'flag', 'run': run_id},
                'page': {'limit': 100, 'total': len(workers), 'hasMore': False, 'nextCursor': None},
            }}

        parents, complete = contract.sidebar_worker_parents(fake_read, [obj_reconcile, obj_docs_base, obj_docs_nav])
        self.assertFalse(complete)
        self.assertEqual(called_runs, ['run_reconcile'])
        self.assertEqual(parents, {retained_child['worktreeId']: reconcile['path']})

        repos = set(self.CFG['repos']) | {'theme'}
        trees = [director, theme_repo, theme_lead, reconcile, budget, retained_child, docs_base, docs_nav]
        found = list(contract.sidebar_placement(trees, repos, home=self.HOME,
                                                worker_parents=parents, worker_coverage=complete))
        warns = [f for f in found if f.status == contract.WARN]
        self.assertEqual([f.subject for f in warns], [reconcile['path'], retained_child['path']])
        self.assertIn('Expected ◆ Lead · theme.', warns[0].detail)
        self.assertIn('Expected its Pod coordinator.', warns[1].detail)

    def test_sidebar_findings_reads_real_tab_title_from_visual_layouts(self):
        director = self.tree('os', 'director', '★ Director', parent=None)
        lead = dict(self.tree('pod', 'lead', '◆ Lead · pod', parent=director['worktreeId']), repo='pod')
        task = self.tree('pod', 'issue-1277', 'Lean sidebar naming', parent=lead['worktreeId'])
        tab_good = {
            'handle': 'term_good', 'executionHostId': 'local', 'connected': True, 'orphaned': False,
            'worktreePath': task['path'], 'title': 'worker-task_deadbeef1234',
        }
        tab_bad = {
            'handle': 'term_bad', 'executionHostId': 'local', 'connected': True, 'orphaned': False,
            'worktreePath': task['path'], 'title': 'Coordinator │ neon/med │ stale',
        }
        visual_layouts = [{
            'worktreeId': task['worktreeId'],
            'worktreePath': task['path'],
            'root': {
                'type': 'group',
                'tabs': [
                    {'tabId': 't1', 'title': 'Coordinator │ neon/med │ #1277',
                     'panes': {'type': 'terminal', 'handle': 'term_good', 'title': 'Coordinator │ neon/med │ #1277'}},
                    {'tabId': 't2', 'title': 'worker-task_bad00001',
                     'panes': {'type': 'terminal', 'handle': 'term_bad', 'title': 'worker-task_bad00001'}},
                ],
            },
        }]
        seen_argv = []

        def fake_native(*argv):
            seen_argv.append(argv)
            if argv[:2] == ('worktree', 'ps'):
                rows = [director, lead, task]
                return {'worktrees': rows, 'totalCount': len(rows), 'truncated': False,
                        'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
            if argv[:2] == ('terminal', 'list'):
                rows = [tab_good, tab_bad]
                return {'terminals': rows, 'totalCount': len(rows), 'truncated': False,
                        'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                        'visualLayouts': visual_layouts}
            raise AssertionError(f'Unexpected call: {argv!r}')

        found = contract.sidebar_findings(
            home=self.HOME, cfg=self.CFG, native=fake_native,
            seats=lambda *_a: ({}, []), worker_parents={},
        )
        self.assertIn(('terminal', 'list', '--include-visual-layouts'), seen_argv)
        warns = [f for f in found if f.status == contract.WARN]
        self.assertEqual(len(warns), 1)
        self.assertEqual(warns[0].subject, 'term_bad')
        self.assertIn('worker-task_bad00001', warns[0].detail)

        # a1.10: empty/absent layout tab title falls back to terminals[].title, not pane title.
        visual_layouts_empty_tab = [{
            'worktreeId': task['worktreeId'],
            'worktreePath': task['path'],
            'root': {
                'type': 'group',
                'tabs': [
                    {'tabId': 't1', 'title': '',
                     'panes': {'type': 'terminal', 'handle': 'term_good', 'title': 'Coordinator │ neon/med │ #1277'}},
                ],
            },
        }]

        def fake_native_empty(*argv):
            if argv[:2] == ('worktree', 'ps'):
                rows = [director, lead, task]
                return {'worktrees': rows, 'totalCount': len(rows), 'truncated': False,
                        'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
            if argv[:2] == ('terminal', 'list'):
                rows = [tab_good]
                return {'terminals': rows, 'totalCount': len(rows), 'truncated': False,
                        'hostScope': {'hostIds': ['local'], 'omittedHostIds': []},
                        'visualLayouts': visual_layouts_empty_tab}
            raise AssertionError(f'Unexpected call: {argv!r}')

        found_empty = contract.sidebar_findings(
            home=self.HOME, cfg=self.CFG, native=fake_native_empty,
            seats=lambda *_a: ({}, []), worker_parents={},
        )
        warns_empty = [f for f in found_empty if f.status == contract.WARN]
        self.assertEqual(len(warns_empty), 1)
        self.assertEqual(warns_empty[0].subject, 'term_good')
        self.assertIn('worker-task_deadbeef1234', warns_empty[0].detail)

    def test_projects_check_shows_the_advisory(self):
        ws = WorkspaceHome()
        self.addCleanup(ws.cleanup)
        out, real = io.StringIO(), contract.inspect
        warn = [contract.finding('sidebar', contract.WARN, '/home/j3w1/worktrees/pod/lead has no Orca parent.')]
        with patch.object(contract, 'inspect', side_effect=lambda deep=False, **kw: real(deep, **ws.kwargs())), \
             patch.object(contract, 'sidebar_findings', return_value=warn), contextlib.redirect_stdout(out):
            code = w.audit_main([])
        self.assertIn('sidebar: /home/j3w1/worktrees/pod/lead has no Orca parent.', out.getvalue())
        self.assertIn('No operation is blocked.', out.getvalue())
        self.assertEqual(code, 0)                                   # advisory rows never change the exit status

    def test_sidebar_flags_lead_name_parent_and_chip_with_exact_commands(self):
        director = self.tree('os', 'director', '★ Director', parent=None)
        lead = dict(self.tree('pod', 'lead', '◆ Lead', parent=None), repo='os')
        for parent, fault in ((None, 'has no Orca parent'), ('other/lead', 'under a different Orca parent')):
            with self.subTest(parent=parent):
                lead['parentWorktreeId'] = parent
                placement, name, chip = self.findings([director, lead], [])
                self.assertEqual([f.status for f in (name, chip, placement)], [contract.WARN] * 3)
                self.assertIn('should be named ◆ Lead · pod', name.detail)
                self.assertIn('--worktree identity:wt2:local:pod/lead', name.repairable_by)
                self.assertIn("--display-name '◆ Lead · pod'", name.repairable_by)
                self.assertIn("chip label 'os'", chip.detail)
                self.assertIn('--repo path:/home/j3w1/dev/pod', chip.detail)
                self.assertIn(fault, placement.detail)
                self.assertIn('--parent-worktree id:os/director', placement.repairable_by)
                rendered = contract.render([name, chip, placement])
                self.assertIn('repair: ' + name.repairable_by, rendered)
                self.assertIn('repair: ' + placement.repairable_by, rendered)

        fixed = dict(lead, repo='pod', displayName='◆ Lead · pod', parentWorktreeId=director['worktreeId'])
        self.assertEqual([f.status for f in self.findings([director, fixed], [])], [contract.PASS])


class SidebarSeatBindingTests(unittest.TestCase):
    """#654 a3: the advisory takes a tab's seat from its protected binding before its title."""
    HOME = SidebarAdvisoryTests.HOME
    CFG = SidebarAdvisoryTests.CFG
    tree = SidebarAdvisoryTests.tree
    inventory = SidebarAdvisoryTests.inventory
    LEAD = str(HOME / 'worktrees/pod/lead')

    def tabs(self, title):
        return [{'handle': 'term_lead', 'title': title, 'worktreePath': self.LEAD},
                {'handle': 'term_shell', 'title': '..-dev-analysts', 'worktreePath': self.LEAD},
                {'handle': 'term_worker', 'title': 'build-fast · sol/med · 590:a1 Fix', 'worktreePath': self.LEAD}]

    def test_projects_check_reports_a_lead_whose_title_hides_its_role(self):
        import ce_coordinator_launch as launch
        lead_row = {'role': 'lead', 'project': 'pod', 'worktree': self.LEAD, 'terminal': 'term_lead', 'state': 'running'}
        for title in ('Lead│opus/med', 'My Pod work'):
            read = self.inventory([self.tree('pod', 'lead', '◆ Lead · pod')], self.tabs(title))
            out = io.StringIO()
            with self.subTest(title=title), patch.object(contract, 'inspect', return_value=[]), \
                    patch.object(contract, '_sidebar_workers', return_value=({}, True)), \
                    patch('ce_orca_names.orca', side_effect=lambda *argv, **kw: read(*argv)), \
                    patch.object(launch, '_read_standing_roles', side_effect=lambda project: [lead_row]), \
                    patch.object(launch, 'read_coordinator_launch', return_value=None), \
                    patch.object(c, 'HOME', self.HOME), patch.object(c, 'config', return_value=self.CFG), \
                    contextlib.redirect_stdout(out):
                code = w.audit_main(['--json'])
                rows = [row for row in json.loads(out.getvalue())['findings'] if row['id'] == 'sidebar']
                self.assertEqual(code, 0)
                self.assertEqual([(row['status'], row['subject']) for row in rows], [('WARN', 'term_lead')], rows)
                self.assertIn('breaks the tab format', rows[0]['detail'])

    def test_bound_seats_reads_records_and_direct_receipts_and_says_what_it_could_not_read(self):
        import ce_coordinator_launch as launch
        tabs = [{'handle': 'term_lead'}, {'handle': 'term_direct'}, {'handle': 'term_shell'}, {'handle': 'term_twice'}]
        records = {'pod': [{'role': 'lead', 'terminal': 'term_lead'}, {'role': 'coordinator', 'terminal': 'term_twice'},
                           {'role': 'lead', 'terminal': 'term_twice'}, {'role': 'relay', 'terminal': 'term_shell'}]}

        def standing(project):
            if project not in records:
                raise launch.Refused('analyst_placement_unknown')
            return records[project]

        with patch.object(launch, '_read_standing_roles', side_effect=standing), \
                patch.object(launch, 'coordinator_workspace', return_value=({}, ['wt', None, None])), \
                patch.object(launch, 'read_coordinator_launch',
                             side_effect=lambda tab, where: {'role': 'coordinator'} if tab['handle'] == 'term_direct' else None):
            seats, unread = contract.bound_seats(tabs, {}, {'pod', 'os'})
        self.assertEqual(seats, {'term_lead': 'lead', 'term_direct': 'coordinator'})
        self.assertEqual(unread, ['os'])

    def test_unread_records_are_said_and_titles_still_checked(self):
        read = self.inventory([self.tree('pod', 'lead', '◆ Lead')], self.tabs('Lead │ opus/med │ pod'))
        found = contract.sidebar_findings(home=self.HOME, cfg=self.CFG, native=read,
                                          seats=lambda tabs, inventory, projects: ({}, sorted(projects)))
        self.assertEqual([(f.status, f.subject) for f in found],
                         [(contract.WARN, str(self.HOME / 'worktrees/pod/lead')),
                          (contract.INFO, 'pod'), (contract.WARN, 'term_lead')])

    def test_the_bare_lab_shell_and_pod_workers_stay_out(self):
        read = self.inventory([self.tree('pod', 'lead', '◆ Lead · pod')], self.tabs('Lead │ pod · opus/med'))
        found = contract.sidebar_findings(home=self.HOME, cfg=self.CFG, native=read,
                                          seats=lambda tabs, inventory, projects: ({'term_lead': 'lead'}, []))
        self.assertEqual([f.status for f in found], [contract.PASS])


class SidebarLiveTabTitleFormatTests(unittest.TestCase):
    """#699: report-only title-shape advisory on positively live Orca terminals."""
    HOME = SidebarAdvisoryTests.HOME
    CFG = SidebarAdvisoryTests.CFG
    tree = SidebarAdvisoryTests.tree
    inventory = SidebarAdvisoryTests.inventory
    WT = str(HOME / 'worktrees/os/s001-read-696')
    LEAD = str(HOME / 'worktrees/pod/lead')

    def _tab(self, handle, title, *, worktree=None, connected=True, orphaned=False, host='local'):
        row = {
            'handle': handle,
            'title': title,
            'worktreePath': self.WT if worktree is None else worktree,
        }
        if connected is not None:
            row['connected'] = connected
        if orphaned is not None:
            row['orphaned'] = orphaned
        if host is not None:
            row['executionHostId'] = host
        return row

    def _run_projects_check(self, read, *, standing_roles=(), inspect_findings=()):
        import ce_coordinator_launch as launch
        calls = []

        def tracked(*argv, **kw):
            calls.append(argv)
            return read(*argv)

        out = io.StringIO()
        with patch.object(contract, 'inspect', return_value=list(inspect_findings)), \
                patch.object(contract, '_sidebar_workers', return_value=({}, True)), \
                patch('ce_orca_names.orca', side_effect=tracked), \
                patch.object(launch, '_read_standing_roles', return_value=list(standing_roles)), \
                patch.object(launch, 'read_coordinator_launch', return_value=None), \
                patch.object(c, 'HOME', self.HOME), patch.object(c, 'config', return_value=self.CFG), \
                contextlib.redirect_stdout(out):
            code = w.audit_main(['--json'])
        rows = [row for row in json.loads(out.getvalue())['findings'] if row['id'] == 'sidebar']
        return code, rows, calls

    def test_projects_check_reports_nonstandard_live_titles_without_worker_list_or_rename(self):
        trees = [
            self.tree('os', 's001-read-696', 'S001 read #696'),
            self.tree('pod', 'lead', '◆ Lead · pod'),
        ]
        tabs = [
            self._tab('term_a4', 'Issue 696 a4 scout deep gemini 4 neon'),
            self._tab('term_def', 'worker-task_deadbeef0001'),
            self._tab('term_std', 'Scout (deep) │ neon/med │ #696 read diagnosis'),
            self._tab('term_custom', 'Ops │ sol/med │ Custom check'),
            self._tab('term_custom_job', 'Builder │ neon/med │ Custom override'),
            self._tab('term_seat_ok', 'Lead │ pod · opus/med', worktree=self.LEAD),
            self._tab('term_coord_card', 'Coordinator │ sol/med │ ⚑ oq-0123abcd'),
        ]
        code, rows, calls = self._run_projects_check(self.inventory(trees, tabs))
        self.assertEqual(code, 0)
        self.assertEqual([argv[:2] for argv in calls], [('worktree', 'ps'), ('terminal', 'list')])
        self.assertFalse(any(argv[:2] == ('orchestration', 'worker-list') for argv in calls))
        self.assertFalse(any(argv[:2] == ('terminal', 'rename') for argv in calls))
        self.assertEqual([(r['status'], r['subject']) for r in rows],
                         [('WARN', 'term_a4'), ('WARN', 'term_def')], rows)
        for row in rows:
            self.assertTrue(row['detail'].startswith('Tab '), row['detail'])
            self.assertIn('title not in the standard format', row['detail'])
            self.assertNotIn('worker tab', row['detail'].lower())
            self.assertNotIn('dispatch', row['detail'].lower())
            self.assertEqual(row['domain'], contract.ADVISORY)
            self.assertEqual(row['blocks'], [])
        self.assertFalse(hasattr(contract, 'bound_workers'))

    def test_projects_check_keeps_protected_seat_rules_without_duplicate_warnings(self):
        trees = [self.tree('pod', 'lead', '◆ Lead · pod')]
        lead_row = {'role': 'lead', 'project': 'pod', 'worktree': self.LEAD, 'terminal': 'term_lead', 'state': 'running'}
        tabs = [
            self._tab('term_lead', 'My Pod work', worktree=self.LEAD),
            self._tab('term_coord_bad', 'Coordinator │ sol/med │ Lead', worktree=self.LEAD),
            self._tab('term_live_bad', 'Issue 696 a4 scout deep gemini 4 neon', worktree=self.LEAD),
        ]
        code, rows, calls = self._run_projects_check(self.inventory(trees, tabs), standing_roles=[lead_row])
        self.assertEqual(code, 0)
        self.assertEqual([argv[:2] for argv in calls], [('worktree', 'ps'), ('terminal', 'list')])
        self.assertEqual([(r['status'], r['subject']) for r in rows],
                         [('WARN', 'term_lead'), ('WARN', 'term_live_bad')], rows)
        self.assertIn('breaks the tab format', rows[0]['detail'])
        self.assertNotIn('title not in the standard format', rows[0]['detail'])
        self.assertIn('title not in the standard format', rows[1]['detail'])

    def test_projects_check_respects_positive_liveness_bounds_and_nonzero_health_exit(self):
        trees = [self.tree('os', 's001-read-696', 'S001 read #696')]
        raw = 'Issue 696 a4 scout deep gemini 4 neon'
        tabs = [
            self._tab('term_live', raw, connected=True, orphaned=False, host='local'),
            self._tab('term_disc', raw, connected=False, orphaned=False, host='local'),
            self._tab('term_orph', raw, connected=True, orphaned=True, host='local'),
            self._tab('term_no_conn', raw, connected=None, orphaned=False, host='local'),
            self._tab('term_no_orph', raw, connected=True, orphaned=None, host='local'),
            self._tab('term_truthy_conn', raw, connected=1, orphaned=False, host='local'),
            self._tab('term_truthy_orph', raw, connected=True, orphaned=0, host='local'),
            self._tab('term_remote', raw, connected=True, orphaned=False, host='laptop-2'),
        ]
        code_ok, rows_ok, calls_ok = self._run_projects_check(self.inventory(trees, tabs))
        self.assertEqual(code_ok, 0)
        self.assertEqual([(r['status'], r['subject']) for r in rows_ok], [('WARN', 'term_live')], rows_ok)
        self.assertEqual([argv[:2] for argv in calls_ok], [('worktree', 'ps'), ('terminal', 'list')])

        fail_finding = contract.finding('workspace', contract.FAIL, 'broken workspace', 'x')
        code_fail, rows_fail, _ = self._run_projects_check(
            self.inventory(trees, [self._tab('term_ok', 'Scout (deep) │ neon/med │ #696 read diagnosis')]),
            inspect_findings=[fail_finding],
        )
        self.assertEqual(code_fail, 2)
        self.assertEqual([(r['status'], r['id']) for r in rows_fail], [(contract.PASS, 'sidebar')])


if __name__ == '__main__':
    unittest.main()
