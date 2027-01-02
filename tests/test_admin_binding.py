"""Mocked effect binding: what an operation was admitted under still holds at every native effect
(each step, a detached launcher, credential delivery). A cancel, a stop since it was requested
(the epoch), a changed plan, a removed setup or a copied store refuses the next effect."""
import contextlib
import unittest
import json
import fcntl
from unittest.mock import patch

import support  # noqa: F401

from test_admin import AdminCase
import om_admin as adm
import om_admin_capabilities as caps
import om_admin_credential as cred
import om_admin_families as families
import om_admin_store as st


class EffectBindingTests(AdminCase):
    def test_remote_readback_preserves_existing_family_routes(self):
        self.set_up()
        expected = {cap.id for cap in caps.CAPABILITIES
                    if cap.profile == 'govx'
                    and families.readback(cap.id) is not None}
        others = {cap.id for cap in caps.CAPABILITIES if cap.implemented}
        with patch.object(self.admin, 'launch_step', return_value={}) as run:
            for ident in sorted(others):
                with self.subTest(capability=ident):
                    run.reset_mock()
                    cap = caps.get(ident)
                    op = self.store.create({'capability': ident, 'state': 'unknown', 'args': {}, 'steps': []})
                    reply = self.admin.readback_remote(op['id'])
                    self.assertEqual('ran' if ident in expected else 'not applicable', reply['readback'])
                    if ident in expected:
                        run.assert_called_once_with(op, cap, kind='readback')
                    else:
                        run.assert_not_called()

    def test_window_resume_is_not_a_public_source_or_generic_continuation(self):
        self.set_up()
        cap = caps.get('dev.roles.resume')
        args = {'role': 'director'}
        op = self.store.create({'id': 'op-aaaaaaaaaaaa', 'capability': cap.id, 'class': cap.cls,
            'args': args, 'state': 'starting', 'epoch': self.store.state()['epoch'],
            'source': {'kind': 'orca-window', 'window': 'win-aaaaaaaaaaaa'}, 'client_ref': 'orca-role',
            'initiator': {'kind': 'admitted-continuation'},
            'orca_resume': {'manifest': 'win-aaaaaaaaaaaa', 'entry': 'director', 'seal': 'fixture-seal'}})
        with self.assertRaises(adm.Refusal) as refused:      # The recovery brings a role back itself.
            self.admin.effect_binding(op, cap)
        self.assertEqual(refused.exception.code, 'continuation')
        for extra in ({'orca_resume': op['orca_resume']}, {'verified_source': op['source']}):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, 'Unknown keys'):
                self.ask({'v': 3, 'capability': cap.id, 'args': args, 'source': {'kind': 'telegram'}, **extra})

    def test_instruction_exception_is_one_closed_capability_and_no_secret_audience(self):
        from dataclasses import replace
        self.set_up()
        # Every registry row except the single named exception keeps today's
        # unlocked full check as well as the locked consumption check.
        for cap in caps.CAPABILITIES:
            if cap.id == 'dev.orca.maintain':
                continue
            with self.subTest(capability=cap.id):
                op = self.store.create({'capability': cap.id, 'state': 'starting', 'args': {},
                    'plan_digest': 'fixture', 'plan': {}, 'steps': []})
                unit = 'om-govr-' + op['id'][3:] + '-1.service'
                self.store.update(op['id'], lambda r: r.update(steps=[{'n': 1, 'unit': unit,
                    'state': 'starting', 'credentials': [], 'delivered': []}]))
                with patch.object(adm.Admin, 'effect_binding') as checked, patch.object(
                        cred, 'owner_github_id', return_value=None):
                    cred.deliver(unit, 'step', self.store)
                self.assertEqual([call.kwargs.get('locked', False) for call in checked.call_args_list], [False, True])
        for cap, audience, instruction, unit_prefix, step_credentials in (
                (cap, *shape) for cap in (caps.get('dev.orca.maintain'),) for shape in (
                (('github-native',), 'step', 'om-govr-', []),
                ((), 'step', 'om-govx-', []), ((), 'step', 'om-govr-', ['github-native']),
                (('github-native',), 'github-native', 'om-govr-', ['github-native']))):
            with self.subTest(capability=cap.id, audience=audience, instruction=instruction, unit_prefix=unit_prefix):
                op = self.store.create({'capability': cap.id, 'state': 'starting', 'args': {},
                    'plan_digest': 'fixture', 'plan': {}, 'steps': []})
                unit = unit_prefix + op['id'][3:] + '-1.service'
                self.store.update(op['id'], lambda r: r.update(steps=[{'n': 1, 'unit': unit,
                    'state': 'starting', 'credentials': step_credentials, 'delivered': []}]))
                with patch.object(caps, 'get', return_value=replace(cap, audience=audience)), patch.object(
                        adm.Admin, 'effect_binding') as checked, patch.object(cred, 'native_payload', return_value=b'fixture'), \
                        patch.object(cred, 'owner_github_id', return_value=None):
                    cred.deliver(unit, instruction, self.store)
                self.assertEqual([call.kwargs.get('locked', False) for call in checked.call_args_list], [False, True])

    def root_instruction_step(self, capability='dev.orca.maintain'):
        op = self.store.create({'capability': capability, 'state': 'starting', 'args': {}, 'plan_digest': 'fixture',
            'plan': {}, 'steps': []})
        unit = 'om-govr-' + op['id'][3:] + '-1.service'
        self.store.update(op['id'], lambda r: r.update(steps=[{'n': 1, 'unit': unit,
            'state': 'starting', 'credentials': [], 'delivered': []}]))
        return unit

    def delivery_checks(self, unit, credential):
        """The effect_binding calls one delivery makes: [locked?, ...]."""
        with patch.object(adm.Admin, 'effect_binding') as checked, patch.object(
                cred, 'native_payload', return_value=b'fixture'), patch.object(cred, 'owner_github_id', return_value=None):
            cred.deliver(unit, credential, self.store)
        return [call.kwargs.get('locked', False) for call in checked.call_args_list]

    def launched_typed_step(self, capability, *, facts=None, **kwargs):
        cap = caps.get(capability)
        source = {'kind': 'monitor', 'by': 'fixture'}
        op = self.store.create({'capability': cap.id, 'state': 'planned', 'args': {},
            'plan_digest': 'fixture-plan', 'plan': {'facts': facts or {}}, 'source': source,
            'epoch': self.store.state()['epoch'], 'initiator': {'kind': 'typed-caller'},
            'verified_caller': {'schema': 'ce-operation-caller/v1', 'source': source, 'caller': {'role': 'lead'}}})
        with patch.object(adm.Admin, 'effect_binding'):
            self.admin.launch_step(op, cap, **kwargs)
        return self.store.read(op['id'])

    def test_new_govx_and_root_delivery_uses_the_bound_launcher_proof(self):
        self.set_up()
        for name in ('edge.health', 'dev.host.check'):
            with self.subTest(capability=name):
                op = self.launched_typed_step(name)
                unit = op['steps'][0]['unit']
                for credential in ('step', *caps.get(name).audience):
                    self.assertEqual(self.delivery_checks(unit, credential), [True])
                self.assertEqual(self.store.read(op['id'])['steps'][0]['delivered'], ['step', *caps.get(name).audience])

    def test_missing_changed_and_copied_launcher_proof_cannot_deliver_without_native_access(self):
        self.set_up()
        other = self.launched_typed_step('edge.health')
        for cause in ('missing', 'forged', 'copied', 'step', 'credentials', 'source', 'plan'):
            with self.subTest(cause=cause):
                op = self.launched_typed_step('edge.health')
                def change(current):
                    step = current['steps'][0]
                    if cause == 'missing':
                        step.pop('caller_native')
                    elif cause == 'forged':
                        step['caller_native'] = 'sha256:' + '0' * 64
                    elif cause == 'copied':
                        step['caller_native'] = other['steps'][0]['caller_native']
                    elif cause == 'step':
                        step['started_at'] = 'different'
                    elif cause == 'credentials':
                        step['credentials'].append('bundle')
                    elif cause == 'source':
                        current['source'] = {'kind': 'monitor', 'by': 'different fixture'}
                    else:
                        current['plan']['facts']['changed'] = True
                self.store.update(op['id'], change)
                with patch.object(adm.Admin, 'effect_binding',
                                  side_effect=adm.Refusal('binding', 'native read unavailable')), \
                        patch.object(cred, 'native_payload') as payload, self.assertRaises(cred.Refused):
                    cred.deliver(op['steps'][0]['unit'], 'gateway-key', self.store)
                payload.assert_not_called()
                self.assertEqual(self.store.read(op['id'])['steps'][0]['delivered'], [])

    def test_a_different_valid_launcher_proof_cannot_replace_the_one_observed_before_the_lock(self):
        self.set_up()
        op = self.launched_typed_step('edge.health')
        update = self.store.update
        def replace_and_consume(ident, consume):
            def replace(current):
                current['plan']['facts']['changed'] = True
                step = current['steps'][0]
                step['caller_native'] = cred.launcher_binding(current, caps.get(current['capability']), step)
            update(ident, replace)
            return update(ident, consume)
        with patch.object(self.store, 'update', side_effect=replace_and_consume), \
                patch.object(adm.Admin, 'effect_binding') as checked, patch.object(cred, 'native_payload') as payload, \
                self.assertRaisesRegex(cred.Refused, 'exact launcher proof changed'):
            cred.deliver(op['steps'][0]['unit'], 'gateway-key', self.store)
        checked.assert_not_called()
        payload.assert_not_called()
        self.assertEqual(self.store.read(op['id'])['steps'][0]['delivered'], [])

    def test_named_intermediate_step_and_git_bundle_keep_their_exact_shape(self):
        self.set_up()
        probe = self.launched_typed_step('git.push', kind='base')
        self.assertEqual(self.delivery_checks(probe['steps'][0]['unit'], 'step'), [True])

        def settled(op):
            op['state'] = 'running'
            op['steps'][0]['state'] = 'succeeded'
        probe = self.store.update(probe['id'], settled)
        with patch.object(adm.Admin, 'effect_binding'):
            self.admin.launch_step(probe, caps.get('git.push'), extra=('bundle',))
        wire = self.store.read(probe['id'])['steps'][1]
        with patch.object(cred, 'staged', return_value=b'fixture bundle'):
            self.assertEqual(self.delivery_checks(wire['unit'], 'bundle'), [True])
        unknown = self.launched_typed_step('edge.health', kind='fixture')
        self.assertEqual(self.delivery_checks(unknown['steps'][0]['unit'], 'step'), [False, True])

    def test_secrets_input_target_probe_delivers_only_the_bound_step(self):
        self.set_up()
        op = self.launched_typed_step('secrets.input', kind='target')
        step = op['steps'][0]
        with patch.object(adm.Admin, 'effect_binding') as checked, patch.object(
                cred, 'native_payload') as payload, patch.object(cred, 'owner_github_id', return_value=None):
            instruction = json.loads(cred.deliver(step['unit'], 'step', self.store))
        checked.assert_called_once()
        self.assertTrue(checked.call_args.kwargs['locked'])
        payload.assert_not_called()
        self.assertEqual(instruction['kind'], 'target')
        self.assertEqual(instruction['caller_native'], step['caller_native'])
        self.assertEqual(self.store.read(op['id'])['steps'][0]['delivered'], ['step'])

    def test_typed_reboot_and_maintenance_deliver_and_reprove_at_root_entry(self):
        import io
        import os
        import om_admin_exec as executor

        self.set_up()
        for capability in ('dev.reboot', 'dev.system.maintain'):
            with self.subTest(capability=capability):
                op = self.launched_typed_step(capability)
                step = op['steps'][0]
                with patch.object(adm.Admin, 'effect_binding') as delivered, patch.object(
                        cred, 'owner_github_id', return_value=None):
                    instruction = cred.deliver(step['unit'], 'step', self.store)
                delivered.assert_called_once()
                self.assertTrue(delivered.call_args.kwargs['locked'])
                self.assertEqual(json.loads(instruction)['caller_native'], step['caller_native'])

                state_dir = self.tmp / op['id']
                state_dir.mkdir()
                with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential',
                        return_value=instruction), patch.object(st, 'Store', return_value=self.store), \
                        patch.object(adm.Admin, '_effect_caller') as checked, \
                        patch.object(executor, 'run_step', return_value={}) as run, \
                        patch.object(executor, 'write_result') as recorded, \
                        patch.dict(os.environ, {'STATE_DIRECTORY': str(state_dir)}), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(executor.main([op['id'], '1']), 0)
                checks = [(call.kwargs['locked'], call.kwargs.get('native', False))
                          for call in checked.call_args_list]
                self.assertIn((False, True), checks)
                self.assertEqual(checks[-1], (True, False))
                run.assert_called_once_with(json.loads(instruction))
                self.assertEqual(recorded.call_args.args[0]['outcome'], 'succeeded')

    def test_root_entry_refuses_record_drift_and_a_replacement_launcher_proof(self):
        import io
        import om_admin_exec as executor

        self.set_up()
        for replace_proof in (False, True):
            with self.subTest(replace_proof=replace_proof):
                op = self.launched_typed_step('dev.host.check')
                with patch.object(adm.Admin, 'effect_binding'), patch.object(cred, 'owner_github_id', return_value=None):
                    instruction = cred.deliver(op['steps'][0]['unit'], 'step', self.store)

                def change(current):
                    if replace_proof:
                        step = current['steps'][0]
                        step['started_at'] = '2000-01-01T00:00:00+00:00'
                        step['caller_native'] = cred.launcher_binding(current, caps.get(current['capability']), step)
                    else:
                        current['cancel'] = {'by': 'fixture'}

                def check_caller(_op, *, locked, native=False):
                    if native:
                        self.store.update(op['id'], change)

                if replace_proof:
                    self.store.update(op['id'], change)
                with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential',
                        return_value=instruction), patch.object(st, 'Store', return_value=self.store), \
                        patch.object(adm.Admin, '_effect_caller', side_effect=check_caller) as checked, \
                        patch.object(executor, 'run_step') as run, patch.object(executor, 'write_result') as recorded, \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(executor.main([op['id'], '1']), 1)
                run.assert_not_called()
                result = recorded.call_args.args[0]
                self.assertEqual((result['code'], result['outcome']), ('binding', 'not-dispatched'))
                if replace_proof:
                    checked.assert_not_called()
                else:
                    self.assertTrue(any(call.kwargs.get('native') for call in checked.call_args_list))
                    self.assertTrue(self.store.read(op['id'])['cancel'])

    def test_pre_dispatch_refusal_is_kept_beside_the_protected_update_copy(self):
        import om_admin_exec as executor
        import om_admin_fam_dev as dev
        import om_kit

        self.set_up()
        tree = self.tmp / 'protected' / 'tree'
        tree.mkdir(parents=True)
        record = om_kit.note({'path': str(tree)}, state='verified', reason=None)
        step = {'op': 'op-aaaaaaaaaaaa', 'capability': 'dev.release.install', 'caller_native': 'fixture'}
        reason = 'The root executor could not recheck its protected caller records before dispatch.'
        with patch.object(cred, 'verify_root_launch', side_effect=cred.Refused(reason, 'binding')) as checked, \
                patch.object(dev, 'dispatch') as dispatch, patch.object(dev, '_run') as child, \
                self.assertRaises(executor.StepError) as raised:
            dev._apply_from(record, step, ('INSTALL',), (), 60)
        checked.assert_called_once_with(step, records_only=True)
        dispatch.assert_not_called()
        child.assert_not_called()
        self.assertEqual((raised.exception.code, str(raised.exception)), ('binding', reason))
        saved = json.loads((tree.parent / om_kit.RECORD_NAME).read_text())
        self.assertEqual((saved['state'], saved['reason']), ('refused', reason))
        self.assertIn(reason, (tree.parent / 'install.log').read_text())

    def test_new_root_executor_refuses_when_its_native_proof_fails_before_dispatch(self):
        import io
        import om_admin_exec as executor
        from unittest.mock import Mock
        self.set_up()
        op = self.launched_typed_step('dev.host.check')
        with patch.object(adm.Admin, 'effect_binding'):
            instructions = cred.deliver(op['steps'][0]['unit'], 'step', self.store)
        proof = json.loads(instructions)
        self.assertEqual(proof['caller_native'], op['steps'][0]['caller_native'])
        checked = Mock(side_effect=adm.Refusal('binding', 'native caller no longer verified'))
        with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential', return_value=instructions), \
                patch.object(executor, 'run_step') as run, patch.object(executor, 'write_result') as recorded, \
                patch.object(st, 'Store', return_value=self.store), patch.object(adm.Admin, 'effect_binding', checked), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(executor.main([op['id'], '1']), 1)
        run.assert_not_called()
        self.assertEqual(recorded.call_args.args[0]['outcome'], 'not-dispatched')
        checked.assert_called_once()
        self.assertFalse(checked.call_args.kwargs.get('locked', False))

    def test_typed_updates_recheck_the_records_after_preparation_before_dispatch(self):
        import io
        import os
        from types import SimpleNamespace
        import om_admin_exec as executor
        import om_admin_fam_dev as dev
        import om_maintenance_inputs as inputs

        self.set_up()
        installed = {'commit': 'a' * 40, 'version': '4.6.242'}
        cases = (
            ('dev.release.install', {'commit': installed['commit']}),
            ('dev.system.maintain', {'selected': {}, 'only': ['pnpm']}),
        )
        for capability, facts in cases:
            for cancelled in (False, True):
                with self.subTest(capability=capability, cancelled=cancelled):
                    op = self.launched_typed_step(capability, facts=dict(facts, installed=installed))
                    with patch.object(adm.Admin, 'effect_binding'):
                        instruction = cred.deliver(op['steps'][0]['unit'], 'step', self.store)
                    folder = self.tmp / op['id']
                    tree = folder / 'tree'
                    tree.mkdir(parents=True)
                    marker = folder / 'dispatch.json'
                    status = folder / 'machine-update-status.json'
                    prepared, late_checks = [], []

                    def prepare(*_, release=None, maintenance=False, copies=None):
                        self.assertIsNone(release)
                        self.assertEqual(maintenance, capability == 'dev.system.maintain')
                        prepared.append(marker.exists())
                        if cancelled:
                            self.store.update(op['id'], lambda row: row.update(cancel={'by': 'fixture'}))
                        return {'path': str(tree)}

                    def caller_binding(_op, *, locked=False, native=False):
                        if prepared:
                            late_checks.append((locked, native, marker.exists()))

                    def run_child(_argv, *, env, **_):
                        self.assertEqual(json.loads(marker.read_text())['effect'], capability)
                        status.write_text(json.dumps({'operation': op['id'], 'attempt': env.get('OM_UPDATE_ATTEMPT'),
                                                      'phase': 'accepted', 'scope': 'system'}))
                        return SimpleNamespace(returncode=0)

                    with patch.object(executor, 'trusted_path'), patch.object(executor, 'credential',
                            return_value=instruction), patch.object(st, 'Store', return_value=self.store), \
                            patch.object(adm.Admin, '_effect_caller', side_effect=caller_binding), \
                            patch.object(dev, 'installed_identity', return_value=installed), \
                            patch.object(dev, '_protected', side_effect=prepare), patch.object(inputs, 'verify'), \
                            patch.object(dev, '_transaction', return_value={'status': 'complete'}), \
                            patch.object(dev, '_var', side_effect=lambda name: folder / name), \
                            patch.object(dev, '_run', side_effect=run_child) as child, \
                            patch.dict(os.environ, {'STATE_DIRECTORY': str(folder)}), \
                            contextlib.redirect_stdout(io.StringIO()):
                        code = executor.main([op['id'], '1'])

                    result = json.loads((folder / 'result.json').read_text())
                    if cancelled:
                        child.assert_not_called()
                        self.assertFalse(marker.exists())
                        self.assertEqual((code, result['code'], result['outcome']), (1, 'binding', 'not-dispatched'))
                    else:
                        child.assert_called_once()
                        self.assertEqual((code, result['outcome']), (0, 'succeeded'))
                    self.assertEqual(prepared, [False])
                    self.assertTrue(late_checks)
                    self.assertTrue(all(check == (True, False, False) for check in late_checks))

    def test_a_root_instruction_delivery_still_refuses_a_stale_or_cancelled_operation_under_the_lock(self):
        self.set_up()
        for change in ({'state': 'cancel-requested'}, {'epoch': -1}):
            with self.subTest(change=change):
                unit = self.root_instruction_step('dev.orca.maintain')
                op_id = 'op-' + unit.split('-')[2]
                self.store.update(op_id, lambda r: r.update(change) if 'epoch' in change else None)
                if 'state' in change:
                    self.store.update(op_id, lambda r: r.update(state='cancel-requested'))
                with patch.object(cred, 'native_payload', return_value=b'fixture'), \
                        patch.object(cred, 'owner_github_id', return_value=None), self.assertRaises(cred.Refused):
                    cred.deliver(unit, 'step', self.store)
                self.assertEqual(self.store.read(op_id)['steps'][0]['delivered'], [])

    def test_a_cancel_after_the_dispatch_claim_is_too_late_and_never_settles_as_stopped(self):
        """Review R1 F1: once a step claimed its dispatch, a cancel is recorded as too late."""
        self.set_up()
        for claimed in (True, False):
            with self.subTest(claimed=claimed):
                op = self.store.create({'capability': 'dev.orca.maintain', 'state': 'starting', 'args': {'action': 'drain'},
                    'plan_digest': 'fixture', 'plan': {}, 'steps': []})
                unit = 'om-govr-' + op['id'][3:] + '-1.service'
                step = {'n': 1, 'unit': unit, 'state': 'running', 'credentials': [], 'delivered': []}
                if claimed:
                    step['dispatching'] = '2026-11-06T15:00:00+00:00'
                self.store.update(op['id'], lambda r: r.update(state='running', steps=[step]))
                cancelled = self.admin.cancel(op['id'], self.hermes())
                self.assertEqual(cancelled['state'], 'cancel-requested')
                self.assertEqual(bool(cancelled['cancel'].get('too_late')), claimed)
                root = self.tmp / ('govr-' + str(claimed))
                folder = root / (op['id'][3:] + '-1')
                folder.mkdir(parents=True)
                (folder / 'result.json').write_text(json.dumps({'ok': False, 'code': 'step_failed', 'outcome': 'failed'}))
                settled = self.admin.settle(op['id'], 1, service_result='success', state_root=root)
                self.assertEqual(settled['state'], 'failed' if claimed else 'safely-stopped')

    def test_cancel_and_stop_between_root_step_and_operation_settlement_are_too_late(self):
        self.set_up()
        for action in ('cancel', 'stop'):
            with self.subTest(action=action):
                unit = self.root_instruction_step('dev.orca.maintain')
                op_id = 'op-' + unit.split('-')[2]
                def dispatch(op):
                    op['state'] = 'running'
                    op['steps'][0].update(state='running', dispatching='2026-11-06T15:00:00+00:00')
                self.store.update(op_id, dispatch)
                root = self.tmp / action
                folder = root / (op_id[3:] + '-1')
                folder.mkdir(parents=True)
                (folder / 'result.json').write_text(json.dumps({'ok': False, 'outcome': 'failed'}))

                update = self.store.update
                landed = []
                def before_settlement_write(ident, mutate):
                    # Settlement is one write now: Cancel or Stop lands after the step ran, before that write.
                    if ident == op_id and not landed and self.store.read(op_id)['state'] == 'running':
                        landed.append(action)
                        if action == 'cancel':
                            self.admin.cancel(op_id, self.hermes())
                        else:
                            self.admin.stop('owner', 'fixture stop')
                    return update(ident, mutate)

                with patch.object(self.store, 'update', side_effect=before_settlement_write):
                    settled = self.admin.settle(op_id, 1, service_result='success', state_root=root)
                self.assertEqual(landed, [action])
                self.assertEqual(settled['state'], 'failed')
                self.assertTrue(settled['cancel'].get('too_late'))

    def test_credential_native_check_is_unlocked_and_claim_rechecks_under_lock(self):
        self.set_up()
        op = self.comment()['op']
        unit = self.store.read(op['id'])['steps'][0]['unit']
        effect = adm.Admin.effect_binding
        calls = []
        def checked(admin, current, cap, **kwargs):
            locked = kwargs.get('locked', False)
            calls.append(locked)
            with open(self.store.lock_path, 'rb') as handle:
                if locked:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        self.fail('Native caller/source validation ran while Store.lock was held')
            return effect(admin, current, cap, **kwargs)
        with patch.object(adm.Admin, 'effect_binding', checked):
            result = json.loads(cred.deliver(unit, 'step', self.store))
        self.assertEqual(result['op'], op['id'])
        self.assertEqual(calls, [False, True])
        self.assertEqual(self.store.read(op['id'])['steps'][0]['delivered'], ['step'])

    def test_maintenance_exception_never_applies_to_other_ordinal_or_readback_step(self):
        self.set_up()
        for number, kind in ((2, None), (1, 'readback')):
            with self.subTest(number=number, kind=kind):
                op = self.store.create({'capability': 'dev.orca.maintain', 'state': 'starting', 'args': {},
                    'plan_digest': 'fixture', 'plan': {}, 'steps': []})
                unit = 'om-govr-' + op['id'][3:] + '-' + str(number) + '.service'
                self.store.update(op['id'], lambda row: row.update(steps=[dict(n=number, kind=kind,
                    unit=unit, state='starting', credentials=[], delivered=[])]))
                with patch.object(adm.Admin, 'effect_binding') as checked, patch.object(cred, 'owner_github_id', return_value=None):
                    cred.deliver(unit, 'step', self.store)
                self.assertEqual([call.kwargs.get('locked', False) for call in checked.call_args_list], [False, True])

    def test_credential_claim_refuses_a_stop_during_the_unlocked_native_check(self):
        self.set_up()
        op = self.comment()['op']
        unit = self.store.read(op['id'])['steps'][0]['unit']
        effect = adm.Admin.effect_binding
        def stopped_after_native(admin, current, cap, **kwargs):
            result = effect(admin, current, cap, **kwargs)
            if not kwargs.get('locked', False):
                self.store.set_mode('stopped', by='test', reason='stop during native caller read')
            return result
        with patch.object(adm.Admin, 'effect_binding', stopped_after_native), self.assertRaises(cred.Refused):
            cred.deliver(unit, 'step', self.store)
        self.assertEqual(self.store.read(op['id'])['steps'][0]['delivered'], [])

    def planned(self, body='first', number=62):
        """A comment admitted and planned exactly as admission plans it, not started yet."""
        cap = caps.get('github.issue.comment')
        args = {'repo': 'j3w1/os', 'number': number, 'body': body}
        plan = self.admin.plan(cap, args)
        op = self.store.create({'capability': cap.id, 'class': cap.cls, 'args': args, 'state': 'requested',
                                'initiator': {'kind': 'hermes-gateway', 'unit': 'om-hermes.service', 'scope': None},
                                'source': {'kind': 'telegram', 'update_id': 900}, 'steps': [], 'plan': plan,
                                'plan_digest': adm.plan_digest(plan), 'epoch': self.store.state()['epoch']})
        return self.store.update(op['id'], lambda o: o.update(state='planned'))

    def stopped_since(self):
        """The store as it reads after a stop and resume that happened after this was requested."""
        state = self.store.state()
        return dict(state, epoch=state['epoch'] + 1)

    def test_native_effect_boundary_refuses_cancellation_during_preparation(self):
        self.set_up()
        op = self.comment()['op']
        cap = caps.get(op['capability'])
        unit = self.store.read(op['id'])['steps'][0]['unit']
        self.admin.cancel(op['id'], self.hermes())
        with self.assertRaisesRegex(adm.Refusal, 'cancel-requested'):
            self.admin.effect_binding(self.store.read(op['id']), cap)
        # The executor that was preparing gets nothing to act with: no step, no credential.
        for credential in ('step', 'github-native'):
            with self.subTest(credential), self.assertRaises(cred.Refused):
                cred.deliver(unit, credential, self.store)
        self.assertEqual(self.store.read(op['id'])['steps'][0]['delivered'], [])

    def test_cancel_uses_current_state_if_launch_wins_the_store_lock(self):
        self.set_up()
        op = self.planned()
        update = self.store.update

        def starting_before_cancel(ident, mutate):
            update(ident, lambda o: o.update(state='starting'))
            return update(ident, mutate)
        with patch.object(self.store, 'update', side_effect=starting_before_cancel):
            result = self.admin.cancel(op['id'], self.hermes())
        self.assertEqual(result['state'], 'cancel-requested')
        with self.assertRaises(st.StoreError):
            self.admin.launch_step(self.store.read(op['id']), caps.get(op['capability']))
        self.assertEqual(self.launches(), [])

    def test_queued_work_and_a_detached_launcher_refuse_after_a_stop_or_a_changed_plan(self):
        self.set_up()
        first = self.comment(body='first')['op']['id']
        queued = self.comment(body='second')
        self.assertEqual(queued['run'], 'waiting')
        second = queued['op']['id']
        self.store.update(first, lambda o: o.update(state='succeeded'))
        before = len(self.runner.argvs)
        self.store.set_mode('stopped', by='test', reason='synthetic stop')     # a stop and a resume since it queued
        self.store.set_mode('normal', by='test', reason='synthetic resume')
        self.assertEqual(self.admin.start_waiting(), [])
        self.assertEqual(len(self.runner.argvs), before)
        self.assertEqual(self.store.read(second)['state'], 'interrupted')

        cap = caps.get('github.issue.comment')
        with patch.object(families, 'launcher', return_value=lambda *a: self.fail('stale launch')):
            for change in ('epoch', 'binding'):
                with self.subTest(change):
                    op = self.planned(body='detached ' + change)
                    self.assertEqual(self.admin._start(op, cap, detached=True)['run'], 'launch-detached')
                    if change == 'epoch':
                        self.store.bump_epoch(by='test', reason='restore')
                        with self.assertRaises(adm.Refusal) as e:
                            self.admin.run_launch(op['id'])
                    else:
                        with patch.object(families, 'planner', return_value=lambda *a: {'head': 'changed'}), \
                                self.assertRaises(adm.Refusal) as e:
                            self.admin.run_launch(op['id'])
                    self.assertEqual(e.exception.code, change)
                    self.assertFalse(self.store.read(op['id']).get('launch_claimed'))
                    # The refused launcher's unit exits nonzero; its ExecStopPost frees what it reserved.
                    self.assertEqual(self.admin.ended(op['id'], 'exit-code')['state'], 'interrupted')
        # Only the first comment ever reached an executor step; the rest were two refused launcher units.
        self.assertEqual(len([a for a in self.launches() if any(w.startswith('--unit=' + adm.GOVX) for w in a)]), 1)
        self.assertEqual(len([a for a in self.launches() if a[-2:-1] == ['--launch']]), 2)

    def test_the_stop_epoch_and_the_real_plan_are_checked_between_steps_and_at_delivery(self):
        self.set_up()
        op = self.comment()['op']
        cap = caps.get(op['capability'])
        unit = self.store.read(op['id'])['steps'][0]['unit']
        with patch.object(self.store, 'state', return_value=self.stopped_since()):
            with self.assertRaisesRegex(cred.Refused, 'binding'):
                cred.deliver(unit, 'step', self.store)
        self.assertEqual(self.store.read(op['id'])['steps'][0]['delivered'], [])
        step = json.loads(cred.deliver(unit, 'step', self.store))      # unchanged: delivered, once
        self.assertEqual((step['op'], step['owner_id'], step['plan_digest']), (op['id'], 4242, self.store.read(op['id'])['plan_digest']))
        self.store.update(op['id'], lambda o: o['steps'][0].update(state='succeeded'))
        op = self.store.read(op['id'])
        with patch.object(families, 'planner', return_value=lambda *a: {'head': 'changed'}):
            with self.assertRaisesRegex(adm.Refusal, 'changed since it was planned'):
                self.admin.launch_step(op, cap)
        with patch.object(self.store, 'state', return_value=self.stopped_since()):
            with self.assertRaises(adm.Refusal) as e:
                self.admin.launch_step(op, cap)
        self.assertEqual(e.exception.code, 'epoch')
        self.assertEqual(len(self.store.read(op['id'])['steps']), 1)
        self.assertEqual(len(self.launches()), 1)

    def test_policy_is_reloaded_from_disk_for_existing_admin_instance(self):
        self.set_up()
        op = self.comment()['op']
        unit = self.store.read(op['id'])['steps'][0]['unit']
        launched = len(self.launches())
        (self.tmp / 'admin.json').write_text(json.dumps({'schema_version': 1}))     # the owner binding is gone
        with self.assertRaisesRegex(cred.Refused, 'binding'):
            cred.deliver(unit, 'step', self.store)
        with self.assertRaises(adm.Refusal) as e:
            self.comment(number=63)
        self.assertEqual(e.exception.code, 'not_set_up')
        # Anything the policy should not hold, a 3.x key included (4.1.0: no compat reader), refuses admission
        # and every delivery.
        for extra in (dict(POLICY_WITH_RETIRED), dict(POLICY_WITH_RETIRED, surprise=1)):
            (self.tmp / 'admin.json').write_text(json.dumps(extra))
            with self.assertRaises(adm.Refusal) as e:
                self.comment(number=65)
            self.assertEqual(e.exception.code, 'policy')
            with self.assertRaises(cred.Refused):
                cred.deliver(unit, 'step', self.store)
        self.assertEqual(len(self.launches()), launched)

    def test_setup_and_the_store_anchor_are_part_of_every_binding(self):
        self.set_up()
        op = self.comment()['op']
        cap = caps.get(op['capability'])
        unit = self.store.read(op['id'])['steps'][0]['unit']
        record = self.store.read(op['id'])
        (self.tmp / 'anchor/instance').write_text('somebody-else\n')      # restored or copied
        with self.assertRaises(adm.Refusal) as e:
            self.admin.effect_binding(record, cap)
        self.assertEqual(e.exception.code, 'store')
        with self.assertRaises(cred.Refused):
            cred.deliver(unit, 'step', self.store)
        (self.tmp / 'anchor/instance').write_text(self.store.meta()['instance'] + '\n')
        self.store.update_state(lambda s: s.update(setup=None))
        with self.assertRaises(adm.Refusal) as e:
            self.admin.effect_binding(record, cap)
        self.assertEqual(e.exception.code, 'not_set_up')
        with self.assertRaises(cred.Refused):
            cred.deliver(unit, 'step', self.store)
        self.assertEqual(self.store.read(op['id'])['steps'][0]['delivered'], [])

    def test_an_instruction_binds_its_requester_and_a_chat_source_its_own_chat(self):
        # What replaced an approval's requester scope: the source is verified per request and recorded
        # with the operation; a chat's instruction is that chat's alone.
        self.set_up()
        args = {'summary': 'Synthetic owner request.'}
        chats = [dict(self.hermes('hermes-chat'), unit='om-hermes-chat-' + n * 12 + '.service') for n in 'ab']
        ops = [self.ask({'v': 3, 'capability': 'work.handover', 'args': args, 'source': {'kind': 'chat'}},
                        chat)['op']['id'] for chat in chats]
        self.assertNotEqual(*ops)
        self.assertEqual([self.store.read(o)['source']['unit'] for o in ops], [c['unit'] for c in chats])
        with self.assertRaises(adm.Refusal) as e:
            self.ask({'v': 3, 'capability': 'work.handover', 'args': args, 'source': {'kind': 'chat'}})
        self.assertEqual(e.exception.code, 'source')
        self.assertEqual(len(self.store.list()), 2)


class PlanProseTests(AdminCase):
    """#398 B: a capability's targets and effect prose describe it; rewording them never strands an admitted operation.

    4.6.137 renamed CE to OS in 29 capabilities' targets or effect. The theme lead's dev.quota.continue
    (op-4834b55202a9) was planned with 4.6.136's text and refused every later effect binding.
    """
    planned = EffectBindingTests.planned

    def planned_under(self, **earlier):
        """A comment admitted by an earlier release whose capability text read differently."""
        self.set_up()
        op = self.planned()
        def admitted_then(o):
            o['plan'] = dict(o['plan'], **earlier)
            o['plan_digest'] = adm.plan_digest(o['plan'])
        return self.store.update(op['id'], admitted_then)

    def test_an_operation_planned_under_earlier_prose_still_passes_its_effect_binding(self):
        cap = caps.get('github.issue.comment')
        for earlier in ({'targets': 'CE ' + cap.targets}, {'effect': 'CE ' + cap.effect},
                        {'targets': 'CE ' + cap.targets, 'effect': 'CE ' + cap.effect}):
            with self.subTest(earlier=sorted(earlier)):
                op = self.planned_under(**earlier)
                self.assertNotEqual(op['plan_digest'], adm.plan_digest(self.admin.plan(cap, op['args'], replan=True,
                                                                                       source=op['source'],
                                                                                       operation_id=op['id'])))
                self.admin.effect_binding(op, cap, replan=True)
                self.store.update(op['id'], lambda o: o.update(state='starting'))
                self.admin.effect_binding(self.store.read(op['id']), cap, replan=True)

    def test_review_a1_f2_stored_plan_integrity_is_checked_before_either_success(self):
        cap = caps.get('github.issue.comment')
        for label, damage in (('locks', lambda o: o['plan'].update(locks=['tampered-lock'])),
                              ('facts', lambda o: o['plan'].update(facts={'head': 'tampered'})),
                              ('missing plan', lambda o: o.pop('plan'))):
            with self.subTest(label):
                self.set_up()
                op = self.store.update(self.planned()['id'], damage)
                fresh = self.admin.plan(cap, op['args'], replan=True, source=op['source'], operation_id=op['id'])
                self.assertEqual(adm.plan_digest(fresh), op['plan_digest'])    # the fresh plan alone matches
                self.assertFalse(adm.same_plan(op, fresh))
                with self.assertRaises(adm.Refusal) as refused:
                    self.admin.effect_binding(op, cap, replan=True)
                self.assertEqual(refused.exception.code, 'binding')

    def test_review_a1_f3_a_family_change_refuses_and_a_plan_without_family_binds_its_release_family(self):
        from dataclasses import replace
        for capability, args in (('github.issue.comment', {'repo': 'j3w1/os', 'number': 62, 'body': 'first'}),
                                 ('github.read', None)):
            with self.subTest(capability):
                self.set_up()
                cap = caps.get(capability)
                if args is None:
                    args = dict(cap.positive[0])
                plan = self.admin.plan(cap, args)
                op = self.store.create({'capability': cap.id, 'class': cap.cls, 'args': args, 'state': 'starting',
                                        'source': {'kind': 'telegram', 'update_id': 901}, 'steps': [], 'plan': plan,
                                        'plan_digest': adm.plan_digest(plan), 'epoch': self.store.state()['epoch'],
                                        'initiator': {'kind': 'hermes-gateway', 'unit': 'om-hermes.service', 'scope': None}})
                moved = replace(cap, family='X')
                self.assertEqual(plan['family'], cap.family)
                self.assertFalse(adm.same_plan(op, self.admin.plan(moved, args, replan=True)))
                with self.assertRaises(adm.Refusal):
                    self.admin.effect_binding(op, moved, replan=True)
                self.admin.effect_binding(op, cap, replan=True)
                # Recorded before this fix: no family in the stored plan or its digest. It binds the family its
                # capability had in the release that admitted it (om_admin.RELEASED_FAMILY), and is still accepted.
                legacy = {k: v for k, v in plan.items() if k != 'family'}
                op = self.store.update(op['id'], lambda o: o.update(plan=legacy, plan_digest=adm.plan_digest(legacy)))
                self.admin.effect_binding(op, cap, replan=True)
                self.assertFalse(adm.same_plan(op, self.admin.plan(moved, args, replan=True)))
                with self.assertRaises(adm.Refusal):
                    self.admin.effect_binding(op, moved, replan=True)

    def test_review_a1_f4_an_effect_string_that_code_compares_is_not_prose(self):
        import om_admin_fam_pod as pod
        # Re-seated (#403): both capabilities are retired, so their rows are the recorded ones and the effect is
        # the literal their start compared (om_admin_fam_pod.LEGACY_EFFECT, removed with it).
        legacy = ('worktree (orca/pod-OP) → Orca terminal titled om-objective OP → prompt with --retry-request → '
                  'Run bound to that terminal → Pod objective in that worktree')
        self.assertEqual(adm.PLAN_SEMANTIC, {capability: ('effect',) for capability in pod.STARTS})
        for capability in pod.STARTS:
            with self.subTest(capability):
                cap = caps.recorded(capability)
                stored = {'capability': capability, 'class': cap.cls, 'family': cap.family, 'args': {},
                          'targets': cap.targets, 'effect': legacy, 'locks': [], 'audience': []}
                op = {'plan': stored, 'plan_digest': adm.plan_digest(stored)}
                self.assertFalse(adm.same_plan(op, dict(stored, effect='Reworded ' + legacy)))
                self.assertTrue(adm.same_plan(op, dict(stored, targets='Reworded ' + cap.targets)))

    def test_a_real_change_of_args_class_locks_audience_facts_or_the_stored_plan_still_refuses(self):
        from dataclasses import replace
        cap = caps.get('github.issue.comment')
        changed_caps = {'class': replace(cap, cls='D' if cap.cls != 'D' else 'R'),
                        'locks': replace(cap, locks=(*cap.locks, 'issue:{repo}#{number}:other')),
                        'audience': replace(cap, audience=(*cap.audience, 'fixture-credential'))}
        for label in ('args', 'class', 'locks', 'audience', 'facts', 'stored plan', 'prose type', 'prose removed'):
            with self.subTest(label):
                op = self.planned_under(targets='CE ' + cap.targets)
                current = changed_caps.get(label, cap)
                if label == 'args':
                    op = self.store.update(op['id'], lambda o: o['args'].update(body='another body'))
                elif label == 'stored plan':
                    op = self.store.update(op['id'], lambda o: o['plan'].update(locks=[]))   # no longer hashes
                elif label == 'prose type':
                    op = self.store.update(op['id'], lambda o: (o['plan'].update(targets=['CE']),
                                                                o.update(plan_digest=adm.plan_digest(o['plan']))))
                elif label == 'prose removed':
                    op = self.store.update(op['id'], lambda o: (o['plan'].pop('targets'),
                                                                o.update(plan_digest=adm.plan_digest(o['plan']))))
                planner = (patch.object(families, 'planner', return_value=lambda *a: {'head': 'changed'})
                           if label == 'facts' else contextlib.nullcontext())
                with planner, self.assertRaises(adm.Refusal) as refused:
                    self.admin.effect_binding(op, current, replan=True)
                self.assertEqual(refused.exception.code, 'binding', label)
        # Without any prose difference the ordinary exact digest comparison still decides.
        self.set_up()
        op = self.planned()
        self.assertTrue(adm.same_plan(op, self.admin.plan(cap, op['args'], replan=True)))
        self.assertFalse(adm.same_plan(dict(op, plan=None), dict(op['plan'], targets='other')))

    def test_digest_bound_capability_content_changes_only_with_a_stated_migration(self):
        """Pinned per capability: what an admitted plan binds besides its args, facts and prose.

        A change here makes every operation of that capability admitted before the release refuse its next effect.
        Change a pin only with that migration stated in CHANGELOG.md; a new capability adds its pin. Prose
        (targets, effect) is deliberately absent: rewording it is free (#398 B).
        """
        self.assertEqual(adm.PLAN_PROSE, ('targets', 'effect'))
        self.set_up()
        cap = caps.get('github.issue.comment')
        plan = self.admin.plan(cap, {'repo': 'j3w1/os', 'number': 62, 'body': 'x'})
        self.assertEqual(set(plan) - {'notice', 'facts', 'body_sha256'},
                         {'capability', 'class', 'family', 'args', 'targets', 'effect', 'locks', 'audience'})
        # Admin.plan records the family of every capability, and every capability's released family is retained for
        # plans recorded without one (review a1 F3). The released map is never edited: an id a later release removed
        # is in caps.RETIRED with the same family, and is never live again.
        live = {item.id: item.family for item in caps.CAPABILITIES}
        retired = {ident: family for ident, (_cls, family, _profile) in caps.RETIRED.items()}
        self.assertFalse(set(live) & set(retired))
        switch = caps.get('dev.roles.switch')
        switch_plan = self.admin.plan(switch, switch.positive[0])
        self.assertEqual(switch_plan['family'], 'R')
        self.assertNotIn(switch.id, adm.RELEASED_FAMILY)
        legacy_switch = {k: v for k, v in switch_plan.items() if k != 'family'}
        self.assertFalse(adm.same_plan({'plan': legacy_switch, 'plan_digest': adm.plan_digest(legacy_switch)},
                                      switch_plan))
        label_delete = caps.get('github.labels.delete')
        label_plan = self.admin.plan(label_delete, label_delete.positive[0])
        legacy_label_delete = {key: value for key, value in label_plan.items() if key != 'family'}
        self.assertFalse(adm.same_plan({'plan': legacy_label_delete, 'plan_digest': adm.plan_digest(legacy_label_delete)},
                                      label_plan))
        self.assertEqual({k: v for k, v in (live | retired).items() if k not in (
            'dev.roles.switch', 'dev.config.replace', 'github.labels.delete',
            'edge.release.install', 'edge.release.undo', 'dev.release.auto_install_on')},
            adm.RELEASED_FAMILY)
        with patch.object(families, 'planner', return_value=None):
            for item in caps.CAPABILITIES:
                args = dict(item.positive[0]) if item.positive else {}
                try:
                    plan = self.admin.plan(item, args)
                except adm.Refusal:
                    continue    # a capability that refuses planning never holds a plan
                self.assertEqual(plan['family'], item.family, item.id)
        current = {}
        for item in caps.CAPABILITIES:
            bound = {'capability': item.id, 'class': item.cls, 'family': item.family, 'locks': list(item.locks),
                     'audience': list(item.audience), 'planner': families.planner(item.id) is not None}
            current[item.id] = st.digest(bound)[7:23]
        changed = sorted(k for k in set(current) | set(PLAN_BOUND) if current.get(k) != PLAN_BOUND.get(k))
        self.assertEqual(changed, [], 'Digest-bound capability content changed; state the migration for operations '
                         'admitted before it in CHANGELOG.md, then update PLAN_BOUND: '
                         + ', '.join(k + '=' + str(current.get(k)) for k in changed))

    def test_dev_system_maintain_declares_no_github_native_audience_or_credential(self):
        """Regression for #1375 review a1.1: dev.system.maintain no longer runs ret maintenance,
        so it must not declare github-native audience or attach LoadCredential=github-native."""
        cap = caps.get('dev.system.maintain')
        self.assertEqual(cap.audience, ())
        argv = adm.launch_argv('op-0123456789ab', 1, cap, wait=False)
        self.assertFalse(any('github-native' in arg for arg in argv), argv)


#: The three gateway rows bind the restricted gateway key. Disabled pin publishing has no audience.
PLAN_BOUND = {
    'admin.capabilities': '3a02df6cea4d202f',
    'admin.op.cancel': 'bd02ca1125a7d83a',
    'admin.ops': '17e5444ae9217e4c',
    'admin.resolve': '18f680dedcaaa961',
    'admin.resume': '42e3f187810dc7d7',
    'admin.stop': '83261c01134b7586',
    'ce.evidence': 'e723f63bd3e08c9d',
    'ce.host_check': '8311e357b04f9d5b',
    'ce.net': '474262676a4618a9',
    'ce.orca': '8e4d6b4e1dcd0efb',
    'ce.previews': '78208d83073f426d',
    'ce.projects': 'e871ef8b970da0fa',
    'ce.tasks': '4c95c5ca48ede119',
    'ce.update_status': '7f5f3d6ed410fb08',
    'dev.hermes.configure': '32e3747ced8d94a1',
    'dev.hermes.restart': 'fc45063877f43b6f',
    'dev.host.check': 'c54f639fa56506d2',
    'dev.journal': 'f96d0b9154941524',
    'dev.orca.maintain': 'f954212c68d54147',
    'dev.orca.status': '7f60b3464dda1ce7',
    'dev.pins.publish': 'd140a4f2b54c236f',
    'dev.preview.down': 'dfdd283ff53dc575',
    'dev.reboot': '7eea68678ef6f86b',
    'dev.release.auto_install_on': '336697a42b7773c8',
    'dev.release.install': 'f139d9ab194e3182',
    'dev.release.plan': 'fbf9b81d474ce9b5',
    'dev.roles.park': '85d9c89ec4ff24d5',
    'dev.roles.park_idle': 'ee99ff4936f0ba7a',
    'dev.roles.reconcile': 'd8d28ea58a33ecc4',
    'dev.roles.reestablish': '30c9f1e215450a75',
    'dev.roles.resume': '8f79086258cf69bc',
    'dev.roles.retire': 'fc402f626dde9ce8',
    'dev.roles.start': '70418846180276d8',
    'dev.roles.status': '7e04efa6794aea01',
    'dev.roles.switch': '55ca60d05cee3669',
    'dev.config.replace': '25805a6879de27c7',
    'dev.system.maintain': '7dda5913d9de9c2f',
    'dev.unit.start': '4106f24742bf2e99',
    'edge.health': '4819ad781f13c66f',
    'edge.preview.list': '14418816e7f8568c',
    'edge.preview.remove': 'eb3559ab9e458265',
    'edge.release.install': '41868feaf46990c2',
    'edge.release.undo': 'a0d110cc5437fc91',
    'git.push': '88dbac72c872885a',
    'github.actions.rerun_failed': 'cfd1175300de9c34',
    'github.attribution': 'd1ca9304244a7b6a',
    'github.identity': 'efd5b71fc2288307',
    'github.issue.comment': '84c0387cb0950ded',
    'github.issue.create': 'feea51a34dc1bcfd',
    'github.issue.edit': '76c2b6f69514455e',
    'github.labels.delete': 'b7bbcc6b854e3b08',
    'github.main': 'b03780e367d6b39b',
    'github.pr.create': '5d4a5f22bd1031d1',
    'github.pr.merge': '9d7c048f64dc6633',
    'github.read': '2994624662adbadf',
    'owner.exec': '99ec699bd36b4859',
    'owner.file.send': 'ae7b439275fbe20e',
    'secrets.delete': '48376e889723ac27',
    'secrets.input': '09f5e47dc3620146',
    'secrets.plan': '74b3f01cfecdccea',
    'secrets.pm.account.add': '175aacd707d28456',
    'secrets.pm.account.edit': 'ffd45c860a9e878d',
    'secrets.pm.account.move': 'c5a90c3e51da8364',
    'secrets.pm.account.remove': '28bdcfd59c873912',
    'secrets.pm.audit': 'c22e2d30f1e08229',
    'secrets.pm.cert.list': '2a07280e52cbe242',
    'secrets.pm.cert.revoke': 'e1ba08390ffc4a87',
    'secrets.pm.default.propose': 'efb724b4a7d1b619',
    'secrets.pm.entry.add': '50aabc5de42e52a9',
    'secrets.pm.entry.remove': '406681c8bd71c6b6',
    'secrets.pm.field.remove': '44fa0784b1e42f85',
    'secrets.pm.import': '9c6d4a2ebb603492',
    'secrets.pm.note': '5775070d7f30b4ea',
    'secrets.pm.password': '33470c90582e136e',
    'secrets.pm.proposal': '5ba779ac22e59490',
    'secrets.pm.removed': '6963a99e568daae1',
    'secrets.pm.restore': '173b865de0f1cdde',
    'secrets.pm.search': 'cdd399dd7ce9fd10',
    'secrets.pm.show': '2016682a2626d289',
    'secrets.pm.sync': '4ba1d26d231de510',
    'secrets.pm.tree': '16de84d0711ea4fa',
    'secrets.pm.value': '2090def1abce2019',
    'secrets.recovery': 'bf458d00a67e4c6b',
    'secrets.restore': 'db0240f5b2f87c0f',
    'secrets.reveal': '86f70c2608df7ab7',
    'secrets.tree': '02c8d7d46504ba46',
    'work.decisions': '28b17ba79f87fb97',
    'work.handover': '66231e03d5e53530',
    'work.how_decided': '3c229295bc90b1fa',
    'work.overview': '161c570a1fc002f8',
}


POLICY_WITH_RETIRED = {'schema_version': 1, 'owner': {'login': 'j3w1', 'github_id': 4242}, 'routine_repair': []}


if __name__ == '__main__':
    unittest.main()
