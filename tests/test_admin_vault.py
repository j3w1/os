"""Ordinary vault rows, mocked: broker contract, protected owner reply, notices and value-free records.

The actual admission and root executor run against the existing fake relay and systemd runner. No live service
or vault is contacted; every value is synthetic. A1's create acknowledgement is modeled until W1 lands it.
"""
import base64
import json
import unittest
from unittest.mock import patch

import support  # noqa: F401
import om_admin as adm
import om_admin_capabilities as caps
import om_admin_fam_owner as fam
import om_admin_families as families
import om_secrets as secrets
import om_vault_api as api
from test_admin_capabilities_pm import Case, PROMPT, NOW, TELEGRAM
from test_telegram_relay import AuthCase

MAIN_DOMAIN = api.DOMAINS[0]
TARGET = f'{MAIN_DOMAIN}:dev:/om-fixtures/EXAMPLE'
ITEM = 'v1111111111111111'


class VaultBroker:
    """The shared interface plus amendments A1/A2; keeps values only in the fake's in-memory requests."""
    def __init__(self):
        self.requests, self.faults = [], {}
        self.plan_code, self.partial, self.alias_target = None, False, TARGET
        self.echo = False

    def exchange(self, payload, *, on_dispatch=None):
        if on_dispatch:
            on_dispatch()
        req = json.loads(payload)
        self.requests.append(req)
        operation = req['operation']
        required, optional, callers = api.OPERATIONS[operation]
        optional = set(optional) | ({'acknowledge_unknown'} if operation == 'vault.create' else set())
        assert 'hermes' in callers
        assert required <= set(req)
        assert set(req) <= required | optional | api.COMMON_OPTIONAL | {'operation'}
        fault = self.faults.get(operation)
        if fault == 'lost':
            raise OSError('synthetic disconnect')
        if fault:
            return json.dumps({'ok': False, 'code': fault}).encode()
        target = req.get('target') or self.alias_target
        if 'target_ref' in req:
            target = api.canonical(**api.from_ref(req['target_ref']))
        if operation == 'vault.tree':
            answer = {'schema': api.TREE_SCHEMA, 'observed_at': NOW, 'source': 'live', 'caller': 'hermes',
                      'complete': not self.partial,
                      'partial': [{'domain': 'providers', 'reason': 'denied'}] if self.partial else [],
                      'domains': [{'domain': MAIN_DOMAIN, 'writable': True, 'environments': [
                          {'environment': 'dev', 'complete': True, 'reserved_hidden': 1,
                           'folders': [{'path': '/empty', 'keys': 0, 'addressable': True, 'ops': ['create']}],
                           'keys': [{'target': TARGET, 'target_ref': api.target_ref(TARGET), 'path': '/om-fixtures',
                                     'key': 'EXAMPLE', 'id': 'fixture-id', 'version': 1, 'addressable': True,
                                     'aliases': 'unmapped', 'ops': ['set', 'delete']}]}]}],
                      'excluded': [{'domain': 'owner-recovery', 'reason': 'excluded'}], 'unresolved': [],
                      'recovery': {'items': 1, 'oldest_purge_after': NOW}, 'password_manager': {'aliases': [], 'see': 'pm'}}
        elif operation == 'vault.plan':
            answer = {'op': req['op'], 'target': target, 'target_ref': api.target_ref(target),
                      'exists': req['op'] != 'create', 'version': 1, 'expected_version_ok': True,
                      'folders_missing': [], 'blocking': [], 'recovery_room': True,
                      'allowed': self.plan_code != 'not_granted', 'code': self.plan_code}
            if req['op'] == 'restore':
                answer['item'] = req['item']
        elif operation == 'vault.recovery':
            answer = {'items': [{'id': ITEM, 'target': TARGET, 'op': 'delete', 'version': 1, 'saved_at': NOW,
                                 'purge_after': NOW, 'by': 'hermes', 'outcome': 'applied', 'restored': False}]}
        else:
            if 'value_b64' in req:
                api.value_from_b64(req['value_b64'])
            answer = {'target': target, 'op': operation[6:], 'version_before': 1, 'version_after': None if operation == 'vault.delete' else 2,
                      'concurrent_change': False, 'metadata_preserved': True, 'recovery_item': ITEM,
                      'journal_id': 'fixture-journal'}
        if self.echo:
            answer['nested'] = {'value': TELEGRAM, 'value_b64': api.to_b64(TELEGRAM), 'note': TELEGRAM}
        return json.dumps({'ok': True, 'result': answer}).encode()


class VaultCase(Case):
    def setUp(self):
        super().setUp()
        self.broker = VaultBroker()
        # Existing om_secrets gains the new codes in W1; this isolated track uses their shared contract.
        self.codes = patch.object(secrets, 'CODES', secrets.CODES | api.CODES)
        self.codes.start()
        self.addCleanup(self.codes.stop)
        self.transport = patch.object(secrets, 'exchange', side_effect=self.broker.exchange)
        self.transport.start()
        self.addCleanup(self.transport.stop)
        real = fam._input_target
        self.pin = patch.object(fam, '_input_target', side_effect=lambda step: real(step, self.store))
        self.pin.start()
        self.addCleanup(self.pin.stop)

    def enrol(self, **args):
        return self.row('secrets.input', {'target': TARGET, 'op': 'set', **args})


class RowTests(VaultCase):
    def test_rows_are_root_steps_and_never_take_or_return_ephemeral_values(self):
        for cid in caps.VAULT_ROWS:
            cap = caps.get(cid)
            self.assertEqual((cap.profile, cap.family, cap.implemented), ('root', 'X', '4.6.0'))
            self.assertIn(cid, families.steps())
            self.assertFalse(cap.ephemeral_in or cap.ephemeral_out)
            self.assertFalse(any(f.kind == 'value' for f in cap.inputs.values()))
            self.assertIn('owner.exec', cap.note)
            self.assertIn('--stdin apply', cap.note)

    def test_all_target_forms_and_strict_shapes(self):
        for form in ({'target': TARGET}, {'target_ref': api.target_ref(TARGET)}, {'alias': 'ops-admin', 'name': 'EXAMPLE'}):
            for cid in ('secrets.input', 'secrets.delete', 'secrets.plan'):
                args = dict(form, **({'op': 'create'} if cid != 'secrets.delete' else {}))
                self.assertEqual(caps.get(cid).validate(args), args)
        for args, code in (({'op': 'set'}, 'unknown_target'),
                           ({'op': 'set', 'target': TARGET, 'alias': 'ops-admin', 'name': 'EXAMPLE'}, 'ambiguous'),
                           ({'op': 'set', 'target': 'owner-recovery:dev:/EXAMPLE'}, 'excluded'),
                           ({'op': 'set', 'target': f'{MAIN_DOMAIN}:dev:/INFISICAL_TEST'}, 'excluded'),
                           ({'op': 'set', 'target': TARGET, 'project_id': 'fixture'}, 'unknown_key'),
                           ({'op': 'set', 'alias': 'password-manager', 'name': 'EXAMPLE'}, 'excluded'),
                           ({'op': 'create', 'target': TARGET, 'expected_version': 2}, 'shape')):
            with self.subTest(args=args), self.assertRaises(caps.Invalid) as caught:
                caps.get('secrets.input').validate(args)
            self.assertEqual(caught.exception.code, code)

    def test_reads_keep_complete_broker_metadata_and_partial_is_honest(self):
        self.broker.partial = True
        tree = self.row('secrets.tree')
        data = tree['result']['data']
        self.assertFalse(data['complete'])
        self.assertEqual(data['schema'], api.TREE_SCHEMA)
        self.assertEqual(data['domains'][0]['environments'][0]['folders'][0]['keys'], 0)
        self.assertEqual(data['domains'][0]['environments'][0]['keys'][0]['aliases'], 'unmapped')
        self.assertIn('partial', tree['result']['verdict'])
        plan = self.row('secrets.plan', {'op': 'restore', 'item': ITEM})
        recovery = self.row('secrets.recovery', {'domain': MAIN_DOMAIN})
        self.assertEqual(plan['result']['data']['target'], TARGET)
        self.assertEqual(recovery['result']['data']['items'][0]['id'], ITEM)
        self.assertClean(tree, plan, recovery)

    def test_every_request_is_labelled_with_its_operation_id(self):
        for cid, args in (('secrets.tree', {}), ('secrets.plan', {'op': 'set', 'target': TARGET}),
                          ('secrets.delete', {'target': TARGET, 'expected_version': 1}),
                          ('secrets.recovery', {}), ('secrets.restore', {'item': ITEM, 'acknowledge_unknown': True})):
            reply = self.row(cid, args)
            self.assertEqual(self.requests()[-1]['label'], reply['op']['id'])
            self.assertEqual(self.store.read(reply['op']['id'])['state'], 'succeeded')
            self.assertClean(reply)

    def test_delete_notice_precedes_broker_and_never_asks_for_a_reply(self):
        sequence = []
        plain = self.admin.relay
        def relay(req):
            sequence.append(req['op'])
            return plain(req)
        self.admin.relay = relay
        exchange = self.broker.exchange
        with patch.object(secrets, 'exchange', side_effect=lambda p, **kw: (sequence.append('broker'), exchange(p, **kw))[1]):
            reply = self.row('secrets.delete', {'target': TARGET})
        self.assertLess(sequence.index('notice.send'), sequence.index('broker'))
        self.assertNotIn('input.request', sequence)
        self.assertIn('provider revocation', self.admin.result(reply['op']['id'], 1)['verdict'])

    def test_no_value_in_records_answers_or_logs_even_if_broker_echoes_value_keys(self):
        self.broker.echo = True
        for cid, args in (('secrets.tree', {}), ('secrets.delete', {'target': TARGET}),
                          ('secrets.plan', {'op': 'set', 'target': TARGET}), ('secrets.recovery', {}),
                          ('secrets.restore', {'item': ITEM})):
            self.assertClean(self.row(cid, args))


class InputTests(VaultCase):
    def test_owner_reply_is_exact_stdin_and_canonical_target_and_operation_are_in_prompt(self):
        for operation in ('create', 'set'):
            reply = self.enrol(op=operation, acknowledge_unknown=True)
            op_id = reply['op']['id']
            self.assertEqual(reply['run'], 'waiting-input')
            prompt = next(r for r in reversed(self.relay.calls) if r['op'] == 'input.request')
            self.assertEqual((prompt['account_label'], prompt['vault_op']), (TARGET, operation))
            out = self.deliver(op_id)
            self.assertEqual(out['outcome'], 'saved', out)
            request = self.requests()[-1]
            self.assertEqual((request['operation'], request['target'], request['label']), ('vault.' + operation, TARGET, op_id))
            self.assertTrue(request['acknowledge_unknown'])
            self.assertEqual(base64.b64decode(request['value_b64']).decode(), TELEGRAM)
            self.assertIsInstance(self.runner.stdins[-1], int)
            self.assertClean(reply, out)

    def test_input_outcome_drops_value_keys_and_a_failed_relay_closes_without_write(self):
        self.broker.echo = True
        reply = self.enrol()
        out = self.deliver(reply['op']['id'])
        self.assertClean(reply, out)
        self.assertEqual(out['outcome'], 'saved')
        plain = self.admin.relay
        self.admin.relay = lambda req: {'ok': False} if req['op'] == 'input.request' else plain(req)
        reply = self.enrol()
        self.assertEqual(reply['run'], 'failed')
        self.assertEqual(self.store.read(reply['op']['id'])['input']['state'], 'closed')
        self.assertEqual(len(self.requests('vault.set')), 1)
        self.assertClean(reply)

    def test_alias_is_resolved_before_prompt_and_pinned_despite_later_alias_drift(self):
        reply = self.row('secrets.input', {'alias': 'ops-admin', 'name': 'EXAMPLE', 'op': 'set'})
        self.broker.alias_target = 'providers:prod:/OTHER'
        out = self.deliver(reply['op']['id'])
        self.assertEqual(self.requests()[-1]['target'], TARGET)
        self.assertNotIn('alias', self.requests()[-1])
        self.assertEqual(out['outcome'], 'saved')
        self.assertClean(reply, out)

    def test_plan_refusal_stops_before_prompt_and_acknowledgement_only_unblocks_unknown(self):
        for code in ('conflict', 'not_granted', 'unresolved_unknown'):
            self.broker.plan_code = code
            reply = self.enrol(acknowledge_unknown=code == 'unresolved_unknown')
            self.assertEqual(reply.get('run'), 'waiting-input' if code == 'unresolved_unknown' else 'failed')
        self.assertEqual(len([r for r in self.relay.calls if r['op'] == 'input.request']), 1)
        self.assertEqual(len(self.requests('vault.set')), 0)

    def test_sealed_input_bounds_and_invalid_bytes_are_definite_and_never_logged(self):
        for raw in (b'\xffP@ss-4-sentinel', b'P@ss-4-sentinel\x00', b''):
            op_id = self.enrol()['op']['id']
            out = self.deliver(op_id, fd=__import__('om_delivery').sealed(raw))
            if raw:
                self.assertEqual(out['outcome'], 'refused')
            else:
                self.assertEqual(out['error'], 'file')
            self.assertClean(out)
        op_id = self.enrol()['op']['id']
        self.assertEqual(self.deliver(op_id, 'x' * (api.MAX_VALUE + 1))['error'], 'file')
        self.assertEqual(self.deliver(op_id, 'x' * api.MAX_VALUE)['outcome'], 'saved')

    def test_wrong_prompt_duplicate_expiry_cancel_and_stop_do_not_replay(self):
        op_id = self.enrol()['op']['id']
        self.assertEqual(self.deliver(op_id, prompt=PROMPT + 1)['error'], 'prompt')
        self.assertEqual(self.deliver(op_id)['outcome'], 'saved')
        self.assertEqual(self.deliver(op_id)['error'], 'state')
        for end in ('expired', 'cancelled', 'stop'):
            op_id = self.enrol()['op']['id']
            if end == 'stop':
                self.admin.stop('telegram-owner', '/os_stop')
            else:
                self.admin.internal({'v': 1, 'op': 'pm.input.closed', 'request_id': op_id, 'state': end}, self.RELAY)
            self.assertEqual(self.deliver(op_id)['error'], 'state')
        self.assertEqual(len(self.requests('vault.set')), 1)

    def test_no_ephemeral_value_and_no_owner_source_leave_no_operation(self):
        for req in ({'ephemeral': {'value': TELEGRAM}, 'source': {'kind': 'telegram'}}, {}):
            with self.assertRaises(adm.Refusal):
                self.admin.request({'v': 3, 'capability': 'secrets.input', 'client_ref': 'input-no',
                                    'args': {'target': TARGET, 'op': 'set'}, **req}, self.hermes())
        self.assertEqual(self.store.list(), [])

    def test_lost_or_uncertain_write_stays_unknown_and_is_never_repeated(self):
        for fault in ('lost', 'unknown_outcome', 'readback_mismatch'):
            self.broker.faults['vault.set'] = fault
            op_id = self.enrol()['op']['id']
            out = self.deliver(op_id)
            self.assertEqual(out['outcome'], 'unknown', out)
            self.assertEqual(self.store.read(op_id)['state'], 'unknown')
            self.assertEqual(self.deliver(op_id)['error'], 'state')
            self.assertClean(out)
        self.assertEqual(len(self.requests('vault.set')), 3)

    def test_definite_broker_refusal_and_missing_prompt_target_never_save(self):
        self.broker.faults['vault.set'] = 'conflict'
        op_id = self.enrol()['op']['id']
        self.assertEqual(self.deliver(op_id)['outcome'], 'refused')
        self.broker.faults.clear()
        op_id = self.enrol()['op']['id']
        self.store.update(op_id, lambda o: o['input'].pop('target'))
        self.assertEqual(self.deliver(op_id)['outcome'], 'refused')
        self.assertEqual(len(self.requests('vault.set')), 1)


class RelayInputTests(AuthCase):
    def test_exact_ordinary_prompt_and_reply_only_reaches_sealed_admission_file(self):
        self.admission.reply = lambda req: {'ok': True, 'used': True, 'outcome': 'saved', 'message': 'saved'}
        reply = self.relay.control_request({'v': 1, 'op': 'input.request', 'request_id': 'op-0123456789ab',
            'field_label': 'value', 'account_label': TARGET, 'service_label': 'create', 'vault_op': 'create',
            'expires_in_s': 600})
        prompt = self.prompt(reply)
        self.assertIn('create the value at ' + TARGET, prompt['text'])
        self.assertNotIn('Password Manager', prompt['text'])
        self.answer(TELEGRAM, prompt)
        [passed] = self.admission.received[-1]
        self.assertEqual((passed['kind'], passed['data'], passed['sealed']), ('file', TELEGRAM.encode(), True))
        self.assertIn('Saved at ' + TARGET, self.fake.messages[(1000000001, prompt['message_id'])]['text'])
        self.assert_nothing_for_hermes()
        self.assert_no_trace(TELEGRAM.strip())

    def test_vault_prompt_rejects_invalid_operation(self):
        for operation in ('delete', 'restore', 'get'):
            reply = self.relay.control_request({'v': 1, 'op': 'input.request', 'request_id': 'op-0123456789ab',
                'field_label': 'value', 'account_label': TARGET, 'service_label': operation, 'vault_op': operation,
                'expires_in_s': 600})
            self.assertFalse(reply['ok'])


if __name__ == '__main__':
    unittest.main()
