"""Synthetic exact owner-SSH retirement; no privileged command, real card or native send."""
import support
import copy
import io
import json
import pathlib
import stat
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

import ce_admin
import ce_admin_store as st
import ce_core as c
import ce_owner_request_cli as cli
import ce_owner_requests as q
from test_owner_requests import ATTRIBUTION, Native, NOW, OWNER, Peer, SENDER, THREAD, WHO


class RetirementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = pathlib.Path(self.tmp.name)
        self.store = st.Store(self.base / 'admin', self.base / 'anchor/instance')
        self.store.init()
        self.store.update_state(lambda s: s.update(setup={'by': 'synthetic owner setup'}))
        self.policy = dict(ce_admin.POLICY_DEFAULT, owner={'login': c.OWNER, 'github_id': OWNER})
        policy = patch.object(ce_admin, 'read_policy', side_effect=lambda _: copy.deepcopy(self.policy))
        policy.start()
        self.addCleanup(policy.stop)
        self.refresh = Mock(return_value={'ok': True, 'accepted': True})
        self.admin = ce_admin.Admin(self.store, registered=['fixture'], relay=self.refresh, wall=lambda: NOW)
        self.requests = q.Requests(self.store, clock=lambda: NOW)
        self.native = Native()
        self.service = q.Service(self.admin, native=self.native, clock=lambda: NOW)
        self.principal = {'kind': 'owner', 'peer': 'owner', 'session': '42', 'tty': '/dev/pts/fixture'}
        self.context = {'euid': 0, 'loginuid': '1000', 'sudo_uid': '1000',
            'cgroup': '0::/user.slice/session-42.scope', 'tty': '/dev/pts/fixture'}
        principal = patch.object(ce_admin, 'owner_principal', side_effect=lambda: copy.deepcopy(self.principal))
        context = patch.object(q, 'principal_context', side_effect=lambda: copy.deepcopy(self.context))
        self.owner_check = principal.start()
        context.start()
        self.addCleanup(principal.stop)
        self.addCleanup(context.stop)

    def create(self, reference='historical', **changes):
        return self.requests.create(thread=copy.deepcopy(THREAD), source={'kind': 'orca',
            'supplied': copy.deepcopy(ATTRIBUTION), 'observed': copy.deepcopy(SENDER)},
            reference=reference, question='Which synthetic option?', options=['Local', 'Staging'],
            epoch=changes.pop('epoch', self.store.state()['epoch']), **changes)

    def plan(self, row):
        return cli.retire_request(self.admin, 'plan', row['id'])['expectation']

    def apply(self, row, expected=None):
        return cli.retire_request(self.admin, 'apply', row['id'], expected=expected or self.plan(row))

    def raw(self, row):
        return self.requests._path(row['id']).read_bytes()

    def answered(self, *, uncertain=False):
        row = self.create()
        self.requests.claim_card(row['id'])
        self.requests.bind_card(row['id'], nonce=row['card']['nonce'], message_id=10, owner=OWNER)
        self.requests.answer(nonce=row['card']['nonce'], message_id=10, owner=OWNER, chat=OWNER,
            source={'kind': 'telegram', 'update_id': 110, 'message_id': 10, 'date': NOW}, option=0)
        if uncertain:
            self.requests.update(row['id'], lambda r: r['delivery'].update(attempted_at=NOW,
                receipt={'request_id': r['delivery']['retry_id'], 'stage': 'input_accepted'},
                detail='synthetic native start unproved', attempts=1))
            self.requests.settle(row['id'], 'unknown')
        return self.requests.get(row['id'])

    def notice(self, reference='fixture-notice', **changes):
        return self.requests.create(thread={'project': 'fixture', 'task': 'CE fixture', 'route': 'admin'},
            source={'kind': 'ce'}, kind=changes.pop('kind', 'notice'), reference=reference,
            question='Synthetic CE notice', **changes)

    def notice_plan(self):
        return cli.retire_notices(self.admin, 'plan')

    def notice_apply(self, expected):
        return cli.retire_notices(self.admin, 'apply', expected=expected)

    def test_bulk_notice_plan_selects_only_ce_needs_you_open_and_unknown_notices(self):
        opened, unknown = self.notice(), self.notice('unknown')
        self.requests.update(unknown['id'], lambda r: r.update(state='unknown',
            delivery={**r['delivery'], 'attempted_at': NOW, 'receipt': {'telegram_message': 90}}))
        self.create()
        decision = self.notice('decision')
        self.requests.update(decision['id'], lambda r: r.update(kind='decision'))
        self.notice('owed', kind='result_owed')
        self.notice('silent', silent=True)
        ended = self.notice('ended')
        self.requests.settle(ended['id'], 'delivered', receipt={'telegram_message': 91})
        foreign = self.notice('foreign')
        self.requests.update(foreign['id'], lambda r: r.update(source={'kind': 'orca'}))
        before = {r['id']: self.raw(r) for r in self.requests.rows()}
        plan = self.notice_plan()
        ids = sorted([opened['id'], unknown['id']])
        self.assertEqual([r['id'] for r in plan['requests']], ids)
        self.assertEqual(plan['count'], 2)
        self.assertEqual(plan['expectation'], st.digest([[ident, '1'] for ident in ids]))
        for row in plan['requests']:
            self.assertEqual((row['project'], row['task'], row['age_s']), ('fixture', 'CE fixture', 0))
            self.assertIn(row['state'], ('open', 'unknown'))
        self.admin.wall = lambda: NOW + 600
        self.assertTrue(all(r['age_s'] == 600 for r in self.notice_plan()['requests']))
        self.assertEqual({r['id']: self.raw(r) for r in self.requests.rows()}, before)
        self.refresh.assert_not_called()

    def test_bulk_notice_apply_retains_receipts_and_repeats_without_writes(self):
        rows = [self.notice(), self.notice('attempted'), self.notice('received')]
        self.requests.update(rows[1]['id'], lambda r: r.update(state='unknown',
            delivery={**r['delivery'], 'attempted_at': NOW, 'receipt': {'stage': 'input_accepted'}}))
        self.requests.settle(rows[2]['id'], 'open', receipt={'telegram_message': 42})
        question, owed = self.create(), self.notice('owed', kind='result_owed')
        decision = self.notice('decision')
        self.requests.update(decision['id'], lambda r: r.update(kind='decision'))
        untouched = {r['id']: self.raw(r) for r in (question, owed, decision)}
        before = {r['id']: self.requests.get(r['id']) for r in rows}
        expected = self.notice_plan()['expectation']
        result = self.notice_apply(expected)
        self.assertEqual(result['count'], 3)
        for row in result['requests']:
            current = self.requests.get(row['id'])
            self.assertEqual(current['state'], 'superseded')
            for key in ('delivery', 'card', 'source', 'thread', 'revision', 'answer', 'answer_source'):
                self.assertEqual(current[key], before[row['id']][key])
            self.assertEqual(current['owner_retirement']['principal'], self.principal)
            self.assertEqual(current['owner_retirement']['expectation'], expected)
            self.assertTrue(current['owner_retirement']['receipt'])
        saved = {r['id']: self.raw(r) for r in self.requests.rows()}
        with patch.object(q.Requests, '_save', side_effect=AssertionError('Exact repeat writes nothing')):
            self.notice_apply(expected)
        self.assertEqual({r['id']: self.raw(r) for r in self.requests.rows()}, saved)
        for ident, value in untouched.items():
            self.assertEqual(self.requests._path(ident).read_bytes(), value)
        self.assertEqual(self.native.calls, [])
        self.refresh.assert_not_called()
        self.assertEqual({r['id'] for r in q.needs_you(self.requests.rows())}, set(untouched))

    def test_bulk_notice_changed_membership_or_revision_refuses_before_any_write(self):
        for change in ('add', 'settle', 'revision', 'kind', 'silent'):
            with self.subTest(change=change):
                row = self.notice(change)
                expected = self.notice_plan()['expectation']
                if change == 'add':
                    self.notice('added')
                else:
                    self.requests.update(row['id'], lambda r: r.update(**{
                        'settle': {'state': 'superseded'}, 'revision': {'revision': '2'},
                        'kind': {'kind': 'result_owed'}, 'silent': {'silent': True}}[change]))
                before = {r['id']: self.raw(r) for r in self.requests.rows()}
                with patch.object(q.Requests, '_save', side_effect=AssertionError('No write on stale set')):
                    with self.assertRaises(q.Refused):
                        self.notice_apply(expected)
                self.assertEqual({r['id']: self.raw(r) for r in self.requests.rows()}, before)

    def test_bulk_notice_fresh_notice_after_apply_requires_new_plan(self):
        self.notice()
        expected = self.notice_plan()['expectation']
        self.notice_apply(expected)
        self.notice('new')
        with patch.object(q.Requests, '_save', side_effect=AssertionError('No write on stale retry')):
            with self.assertRaises(q.Refused):
                self.notice_apply(expected)

    def test_bulk_notice_malformed_missing_or_read_action_expectations_refuse(self):
        self.notice()
        before = {r['id']: self.raw(r) for r in self.requests.rows()}
        for action, expected in [('apply', None), ('apply', ''), ('apply', 'sha256:' + 'A' * 64),
                                 ('apply', {}), ('plan', 'sha256:' + '0' * 64), ('show', None)]:
            with self.subTest(action=action, expected=expected), self.assertRaises(q.Refused):
                cli.retire_notices(self.admin, action, expected=expected)
        self.assertEqual({r['id']: self.raw(r) for r in self.requests.rows()}, before)

    def test_bulk_notice_empty_plan_and_repeat_need_no_request_directory(self):
        plan = self.notice_plan()
        self.assertEqual(plan['count'], 0)
        self.assertFalse(self.requests.root.exists())
        self.assertEqual(self.notice_apply(plan['expectation'])['count'], 0)
        self.assertFalse(self.requests.root.exists())

    def test_bulk_notice_exact_retry_requires_the_original_owner_session(self):
        self.notice()
        expected = self.notice_plan()['expectation']
        self.notice_apply(expected)
        self.principal['session'] = '43'
        self.context['cgroup'] = '0::/user.slice/session-43.scope'
        with patch.object(q.Requests, '_save', side_effect=AssertionError('Changed owner writes nothing')):
            with self.assertRaises(q.Refused):
                self.notice_apply(expected)

    def test_bulk_notice_concurrent_exact_applies_keep_one_receipt(self):
        from concurrent.futures import ThreadPoolExecutor
        self.notice()
        expected = self.notice_plan()['expectation']
        with ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(lambda _: self.notice_apply(expected), range(4)))
        receipts = [r['requests'][0]['retirement'] for r in replies]
        self.assertEqual(receipts, [receipts[0]] * 4)

    def test_bulk_notice_plan_refuses_non_owner_without_reading_or_writing_rows(self):
        row = self.notice()
        before = self.raw(row)
        with patch.object(ce_admin, 'owner_principal', side_effect=ce_admin.Refusal('principal', 'No SSH owner')), \
                patch.object(q.Requests, 'retire_notices', side_effect=AssertionError('No records read')):
            with self.assertRaises(ce_admin.Refusal):
                self.notice_plan()
        self.assertEqual(self.raw(row), before)
        self.refresh.assert_not_called()

    def test_bulk_notice_owner_checks_and_final_control_guard_fail_closed(self):
        self.notice()
        expected = self.notice_plan()['expectation']
        with patch.object(ce_admin, 'owner_principal', side_effect=ce_admin.Refusal('principal', 'No SSH owner')):
            with self.assertRaises(ce_admin.Refusal):
                self.notice_apply(expected)
        original = q.Requests.retire_notices
        def raced(records, **kwargs):
            self.store.set_mode('stopped', by='synthetic late stop')
            return original(records, **kwargs)
        with patch.object(q.Requests, 'retire_notices', raced):
            with self.assertRaises(q.Refused):
                self.notice_apply(expected)
        self.assertEqual(self.requests.rows()[0]['state'], 'open')

    def test_bulk_notice_partial_write_failure_keeps_provenance_and_exact_retry(self):
        self.notice()
        self.notice('second')
        expected = self.notice_plan()['expectation']
        save = q.Requests._save
        writes = []
        def failed(records, row):
            writes.append(row['id'])
            if len(writes) == 2:
                raise OSError('Synthetic second file failure')
            return save(records, row)
        with patch.object(q.Requests, '_save', failed):
            with self.assertRaises(OSError):
                self.notice_apply(expected)
        self.assertEqual(sum(r['state'] == 'superseded' for r in self.requests.rows()), 1)
        result = self.notice_apply(expected)
        self.assertEqual(result['count'], 2)
        self.assertTrue(all(r['state'] == 'superseded' for r in self.requests.rows()))

    def test_plan_and_show_are_nonmutating_exact_metadata_reads(self):
        row = self.create()
        before, state = self.raw(row), self.store.state()
        plan = cli.retire_request(self.admin, 'plan', row['id'])
        view = cli.retire_request(self.admin, 'show', row['id'])
        self.assertEqual(self.raw(row), before)
        self.assertEqual(self.store.state(), state)
        self.assertEqual(plan['expectation'], view['expectation'])
        self.assertEqual(plan['expectation']['revision'], '1')
        self.assertEqual(plan['expectation']['row_epoch'], 1)
        self.assertNotIn('question', plan['request'])
        self.assertNotIn(row['question'], json.dumps(plan))
        self.assertNotIn('observed', json.dumps(plan))
        self.assertEqual(self.owner_check.call_count, 4)
        self.refresh.assert_not_called()
        self.assertEqual(self.native.calls, [])

    def test_recorded_sender_close_still_succeeds_and_successor_still_refuses(self):
        old, same = self.create(), self.create('same-sender')
        self.native.sender['handle'] = 'term_synthetic-successor'
        req = {'v': 1, 'op': 'owner.close', 'id': old['id'],
            'sender': dict(ATTRIBUTION, handle=self.native.sender['handle'])}
        with self.assertRaisesRegex(q.Refused, 'recorded native sender'):
            self.service.internal(req, WHO, Peer())
        self.assertEqual(self.requests.get(old['id'])['state'], 'open')
        self.native.sender = copy.deepcopy(SENDER)
        reply = self.service.internal(dict(req, id=same['id'], sender=ATTRIBUTION), WHO, Peer())
        self.assertEqual(reply['request']['state'], 'closed')
        self.assertNotIn('owner_retirement', reply['request'])

    def test_historical_sender_and_epoch_retire_without_borrowing_their_identity(self):
        row, sibling = self.create(), self.create('sibling')
        original_source, sibling_bytes = copy.deepcopy(row['source']), self.raw(sibling)
        self.store.set_mode('stopped', by='synthetic stop')
        self.store.set_mode('normal', by='synthetic resume')
        self.native.sender['handle'] = 'term_synthetic-successor'
        before_control = self.store.state()
        reply = self.apply(row)
        current = self.requests.get(row['id'])
        retired = current['owner_retirement']
        self.assertEqual(current['state'], 'superseded')
        self.assertEqual(current['epoch'], 1)
        self.assertEqual(current['source'], original_source)
        self.assertIsNone(current['answer'])
        self.assertIsNone(current['answer_source'])
        self.assertEqual(retired['principal'], self.principal)
        self.assertEqual(retired['source'], {'kind': 'owner-cli', 'session': '42', 'tty': '/dev/pts/fixture'})
        self.assertEqual(retired['epoch'], before_control['epoch'])
        self.assertEqual(retired['actor'], 'root')
        self.assertFalse(reply['request']['actionable'])
        self.assertEqual(self.store.state(), before_control)
        self.assertEqual(self.raw(sibling), sibling_bytes)
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.store.list(), [])
        self.refresh.assert_called_once_with({'v': 1, 'op': 'owner.requests.refresh'})

    def test_current_sender_retirement_is_bound_and_exactly_idempotent(self):
        row = self.create()
        expected = self.plan(row)
        first = self.apply(row, expected)
        before = self.raw(row)
        again = self.apply(row, expected)
        self.assertEqual(first, again)
        self.assertEqual(self.raw(row), before)
        self.assertEqual(len(self.requests.rows()), 1)

    def test_unknown_answer_receipts_source_and_retry_remain_unknown(self):
        row = self.answered(uncertain=True)
        before = copy.deepcopy(row)
        expected = self.plan(row)
        reply = self.apply(row, expected)
        current = self.requests.get(row['id'])
        for key in ('source', 'thread', 'answer', 'answer_source', 'answered_at', 'epoch', 'revision', 'card'):
            self.assertEqual(current[key], before[key])
        self.assertEqual(current['state'], 'unknown')
        self.assertEqual(current['delivery'], dict(before['delivery'], invalidated='superseded'))
        self.assertEqual(reply['request']['delivery']['receipt']['stage'], 'input_accepted')
        self.assertFalse(reply['request']['actionable'])
        # Existing refresh/delivery invalidation may settle later; it never
        # makes a new native attempt, and an exact retry preserves that fact.
        self.service.deliver(row['id'])
        settled = self.requests.get(row['id'])
        self.assertEqual(settled['state'], 'unknown')
        self.assertTrue(settled['delivery']['final'])
        self.assertEqual(self.native.calls, [(('orchestration', 'request-show', '--request', row['delivery']['retry_id']), {})])
        before = self.raw(row)
        again = self.apply(row, expected)
        self.assertEqual(self.raw(row), before)
        self.assertEqual(again['request']['retirement'], reply['request']['retirement'])

    def test_unattempted_answer_is_preserved_without_a_successful_delivery_claim(self):
        row = self.answered()
        self.apply(row)
        current = self.requests.get(row['id'])
        self.assertEqual(current['state'], 'superseded')
        for key in ('answer', 'answer_source', 'answered_at', 'delivery'):
            self.assertEqual(current[key], row[key])
        self.assertIsNone(current['delivery']['receipt'])

    def test_existing_positive_delivery_receipt_is_not_a_new_retirement_receipt(self):
        row = self.answered()
        receipt = {'request_id': row['delivery']['retry_id'], 'stage': 'turn_started'}
        self.requests.settle(row['id'], 'delivered', receipt=receipt)
        self.apply(row)
        current = self.requests.get(row['id'])
        self.assertEqual(current['state'], 'delivered')
        self.assertEqual(current['delivery']['receipt'], receipt)
        self.assertNotEqual(current['owner_retirement']['receipt'], receipt)

    def test_retirement_during_stop_reduces_authority_without_resuming_or_sending(self):
        row = self.create()
        self.store.set_mode('stopped', by='synthetic stop')
        before = self.store.state()
        self.apply(row)
        self.assertEqual(self.store.state(), before)
        self.assertEqual(self.requests.get(row['id'])['state'], 'superseded')
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.store.list(), [])

    def test_wrong_request_revision_epoch_source_or_control_expectation_never_mutates(self):
        row, other = self.create(), self.create('other')
        expected = self.plan(row)
        variants = [dict(expected, id=other['id']), dict(expected, revision='2'),
            dict(expected, row_epoch=None), dict(expected, row_epoch=True), dict(expected, binding='sha256:' + '0' * 64),
            dict(expected, row='sha256:' + '0' * 64), dict(expected, control=dict(expected['control'], epoch=2)),
            dict(expected, control=dict(expected['control'], mode='stopped')), dict(expected, extra=True)]
        before = self.raw(row)
        for wrong in variants:
            with self.subTest(wrong=wrong):
                with self.assertRaises(q.Refused):
                    self.apply(row, wrong)
                self.assertEqual(self.raw(row), before)
        self.refresh.assert_not_called()

    def test_ordinary_root_orca_or_executor_without_owner_principal_refuses(self):
        row = self.create()
        before = self.raw(row)
        for origin in ('root shell', 'Orca service', 'owner executor'):
            with self.subTest(origin=origin), patch.object(ce_admin, 'owner_principal',
                    side_effect=ce_admin.Refusal('principal', origin + ' is not an active SSH login')):
                with self.assertRaises(ce_admin.Refusal):
                    self.apply(row)
                self.assertEqual(self.raw(row), before)
        self.refresh.assert_not_called()

    def test_wrong_uid_session_tty_and_principal_kind_refuse_even_with_mocked_root(self):
        row = self.create()
        original = copy.deepcopy(self.context)
        for changes in ({'euid': 1000}, {'loginuid': '4294967295'}, {'sudo_uid': '0'},
                        {'tty': None}, {'cgroup': '0::/system.slice/orca-serve.service'}):
            with self.subTest(changes=changes):
                self.context = dict(original, **changes)
                with self.assertRaises(q.Refused):
                    self.plan(row)
        self.context = original
        self.principal['kind'] = 'relay'
        with self.assertRaises(q.Refused):
            self.plan(row)

    def race(self, row, hook):
        expected = self.plan(row)
        update = q.Requests.update
        seen = []
        def raced(records, ident, change):
            if not seen:
                hook()
                seen.append(self.raw(row))
            return update(records, ident, change)
        with patch.object(q.Requests, 'update', raced), self.assertRaises(q.Refused):
            self.apply(row, expected)
        self.assertEqual(self.raw(row), seen[0])
        self.refresh.assert_not_called()

    def test_late_stop_and_epoch_races_refuse_at_the_final_existing_transaction(self):
        row = self.create()
        self.race(row, lambda: self.store.set_mode('stopped', by='synthetic race'))

    def test_late_resume_does_not_borrow_a_stopped_expectation(self):
        row = self.create()
        self.store.set_mode('stopped', by='synthetic stop')
        self.race(row, lambda: self.store.set_mode('normal', by='synthetic race'))

    def test_late_native_sender_source_mutation_refuses_without_rewriting_it(self):
        row = self.create()
        def changed():
            current = self.requests.get(row['id'])
            current['source']['observed']['incarnationId'] = 'synthetic-later-incarnation'
            st.write_atomic(self.requests._path(row['id']), st.canonical(current))
        self.race(row, changed)

    def test_late_answer_or_delivery_receipt_is_not_lost(self):
        row = self.create()
        def changed():
            current = self.requests.get(row['id'])
            current.update(state='unknown', answer='Synthetic late answer', answer_source={'kind': 'telegram', 'message_id': 20})
            current['delivery'].update(attempted_at=NOW, receipt={'stage': 'input_accepted'})
            st.write_atomic(self.requests._path(row['id']), st.canonical(current))
        self.race(row, changed)

    def test_final_kernel_session_change_refuses_before_any_row_write(self):
        row = self.create()
        self.race(row, lambda: self.context.update(tty='/dev/pts/other'))

    def test_stale_principal_proof_refuses_even_if_row_and_control_match(self):
        row = self.create()
        expected = self.plan(row)
        with patch('time.monotonic', side_effect=[100.0, 100.0, 116.0]), self.assertRaises(q.Refused):
            self.apply(row, expected)
        self.assertNotIn('owner_retirement', self.requests.get(row['id']))

    def test_second_blocking_principal_check_detects_lost_or_changed_session(self):
        row = self.create()
        expected = self.plan(row)
        before = self.raw(row)
        with patch.object(ce_admin, 'owner_principal', side_effect=[self.principal,
                ce_admin.Refusal('principal', 'synthetic session ended')]), self.assertRaises(ce_admin.Refusal):
            self.apply(row, expected)
        self.assertEqual(self.raw(row), before)

    def test_blocking_principal_checks_run_outside_store_locks(self):
        row = self.create()
        depth = [0]
        lock = self.store.lock
        import contextlib
        @contextlib.contextmanager
        def tracked():
            with lock():
                depth[0] += 1
                try:
                    yield
                finally:
                    depth[0] -= 1
        def principal():
            self.assertEqual(depth[0], 0)
            return copy.deepcopy(self.principal)
        with patch.object(self.store, 'lock', tracked), patch.object(ce_admin, 'owner_principal', side_effect=principal):
            self.apply(row)

    def test_setup_change_refuses_final_write(self):
        row = self.create()
        self.race(row, lambda: self.store.update_state(lambda s: s.update(setup={'by': 'different setup'})))

    def test_owner_policy_change_refuses_final_write(self):
        row = self.create()
        self.race(row, lambda: self.policy['owner'].update(github_id=OWNER + 1))

    def test_foreign_store_refuses_final_write(self):
        row = self.create()
        self.race(row, lambda: self.store.anchor.write_text('0' * 32))

    def test_late_revision_row_epoch_thread_and_card_receipt_changes_refuse(self):
        changes = [lambda r: r.update(revision='later'), lambda r: r.update(epoch=2),
            lambda r: r['thread'].update(terminal='term_other'), lambda r: r['card'].update(message_id=99)]
        for index, change in enumerate(changes):
            with self.subTest(change=index):
                row = self.create('late-row-' + str(index))
                def changed():
                    current = self.requests.get(row['id'])
                    change(current)
                    st.write_atomic(self.requests._path(row['id']), st.canonical(current))
                self.race(row, changed)

    def test_legacy_null_row_epoch_stays_null_under_current_owner_retirement(self):
        row = self.create(epoch=None)
        expected = self.plan(row)
        self.assertIsNone(expected['row_epoch'])
        self.apply(row, expected)
        self.assertIsNone(self.requests.get(row['id'])['epoch'])

    def test_concurrent_exact_retries_record_one_retirement_and_one_provenance(self):
        from concurrent.futures import ThreadPoolExecutor
        row = self.create()
        expected = self.plan(row)
        with ThreadPoolExecutor(max_workers=6) as pool:
            replies = list(pool.map(lambda _: self.apply(row, expected), range(12)))
        receipts = [r['request']['retirement'] for r in replies]
        self.assertEqual(receipts, [receipts[0]] * 12)
        self.assertEqual(len(self.requests.rows()), 1)
        self.assertEqual(self.native.calls, [])

    def test_changed_actual_owner_on_retry_cannot_claim_the_first_session_receipt(self):
        row = self.create()
        expected = self.plan(row)
        self.apply(row, expected)
        before = self.raw(row)
        self.principal['session'] = '43'
        self.context['cgroup'] = '0::/user.slice/session-43.scope'
        with self.assertRaises(q.Refused):
            self.apply(row, expected)
        self.assertEqual(self.raw(row), before)

    def test_old_card_answer_after_retirement_cannot_revive_the_question(self):
        row = self.create()
        self.requests.claim_card(row['id'])
        self.requests.bind_card(row['id'], nonce=row['card']['nonce'], message_id=10, owner=OWNER)
        self.apply(row)
        with self.assertRaises(q.Refused):
            self.requests.answer(nonce=row['card']['nonce'], message_id=10, owner=OWNER, chat=OWNER,
                source={'kind': 'telegram', 'update_id': 110, 'message_id': 10, 'date': NOW}, option=0)
        self.assertIsNone(self.requests.get(row['id'])['answer'])

    def test_existing_related_lead_answer_and_notice_retirement_is_preserved(self):
        row, lead = self.create(), self.create('synthetic lead answer')
        self.requests.update(row['id'], lambda r: r.update(covered_by='synthetic source', lead_answer=lead['id']))
        self.apply(self.requests.get(row['id']))
        self.assertEqual(self.requests.get(lead['id'])['state'], 'superseded')
        self.assertEqual(self.requests.get(lead['id'])['delivery']['invalidated'], 'superseded')
        self.assertIsNone(self.requests.get(lead['id'])['answer'])

    def test_card_refresh_failure_leaves_a_durable_nonactionable_retirement(self):
        row = self.create()
        self.refresh.side_effect = OSError('synthetic relay unavailable')
        reply = self.apply(row)
        self.assertTrue(reply['ok'])
        self.assertFalse(reply['card_refresh']['ok'])
        self.assertFalse(reply['request']['actionable'])
        self.assertEqual(self.requests.get(row['id'])['state'], 'superseded')

    def test_decision_row_is_outside_the_owner_retirement_leaf(self):
        row = self.create()
        # An unsupported stored kind cannot gain authority through this leaf.
        current = self.requests.get(row['id'])
        current['kind'] = 'decision'
        st.write_atomic(self.requests._path(row['id']), st.canonical(current))
        before = self.raw(row)
        with self.assertRaisesRegex(q.Refused, 'never decision authority'):
            self.plan(row)
        self.assertEqual(self.raw(row), before)

    def test_delivered_orca_recovery_notice_retires_via_bulk_while_genuine_decision_stays_refused(self):
        import ce_decisions as d

        reference = 'orca-resume:' + 'a' * 64
        recovery = self.requests.create(
            thread={'project': 'os', 'task': 'Orca recovery', 'route': 'admin'},
            source={'kind': 'ce'}, kind='notice', reference=reference, options=[],
            question='Orca recovery: 0 resumed, 0 adopted, 40 held, 37 unknown.')
        recovery = self.requests.update(recovery['id'], lambda row: row['delivery'].update(
            final=True, receipt={'telegram_message': 42},
            orca_recovery={'state': 'sent', 'reference': reference, 'native_returned': True}))
        decision = self.requests.create(
            thread={'project': 'CE', 'task': 'Yolo default', 'route': 'admin'},
            source={'kind': 'ce'}, reference='decision:default', question='decision', kind='decision',
            options=['Approve', 'Decline'],
            decision={'type': 'default', 'operation': 'on', 'scope': list(d.SCOPES), 'widening': []},
            expires_in_s=86400, epoch=self.store.state()['epoch'])
        decision_before = self.raw(decision)

        # Delivered recovery notice stays hidden in Needs You; genuine decision stays visible.
        self.assertEqual([r['id'] for r in q.needs_you(self.requests.rows())], [decision['id']])

        # Single ordinary-question leaf refuses both the recovery notice and the genuine decision.
        for row in (recovery, decision):
            with self.assertRaisesRegex(q.Refused, 'never decision authority'):
                self.plan(row)
        self.assertEqual(self.raw(decision), decision_before)

        # Bulk --notices plans and retires the delivered recovery notice and excludes the genuine decision.
        plan = self.notice_plan()
        self.assertEqual([r['id'] for r in plan['requests']], [recovery['id']])
        self.assertEqual(plan['count'], 1)
        applied = self.notice_apply(plan['expectation'])
        self.assertEqual([r['id'] for r in applied['requests']], [recovery['id']])
        retired = self.requests.get(recovery['id'])
        self.assertEqual(retired['state'], 'superseded')
        self.assertEqual(retired['delivery'], recovery['delivery'])
        self.assertEqual(retired['owner_retirement']['expectation'], plan['expectation'])
        self.assertEqual(self.raw(decision), decision_before)

        # Exact retry writes nothing and keeps the genuine decision untouched.
        with patch.object(q.Requests, '_save', side_effect=AssertionError('Exact repeat writes nothing')):
            self.assertEqual(self.notice_apply(plan['expectation'])['count'], 1)
        self.assertEqual(self.raw(decision), decision_before)


class RetirementCLITests(unittest.TestCase):
    def test_bulk_notice_cli_dispatches_plan_and_literal_digest(self):
        expected = 'sha256:' + 'a' * 64
        with patch.object(cli, 'retirement_installed'), patch.object(ce_admin, 'Admin') as admin, \
                patch.object(cli, 'retire_notices', return_value={'ok': True}) as retire, \
                patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(cli.main(['retire-request', 'plan', '--notices', '--json']), 0)
            retire.assert_called_once_with(admin.return_value, 'plan', expected=None)
            retire.reset_mock()
            self.assertEqual(cli.main(['retire-request', 'apply', '--notices', '--expect', expected, '--json']), 0)
            retire.assert_called_once_with(admin.return_value, 'apply', expected=expected)

    def test_bulk_notice_cli_still_requires_installed_root_and_refuses_ambiguous_scope(self):
        with patch.object(ce_admin, 'Admin') as admin, patch.object(cli, 'exchange') as exchange, \
                patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(cli.main(['retire-request', 'plan', '--notices', '--json']), 3)
        admin.assert_not_called()
        exchange.assert_not_called()
        for args in (['plan'], ['show', '--notices'], ['plan', 'oq-' + '0' * 24, '--notices']):
            with self.subTest(args=args), patch('sys.stderr', new_callable=io.StringIO):
                with self.assertRaises(SystemExit) as error:
                    cli.main(['retire-request', *args])
                self.assertEqual(error.exception.code, 2)

    def test_help_examples_include_bulk_notice_plan(self):
        from ce_dev import registry
        self.assertIn('sudo omctl tasks retire-request plan --notices --json',
                      registry.examples_for(registry.by_path(('tasks', 'retire-request'))))

    def test_public_registry_dispatches_bulk_notice_scope_without_request_id(self):
        from ce_dev import cli as public, registry
        spec = registry.by_path(('tasks', 'retire-request'))
        called = []
        expected = 'sha256:' + 'a' * 64
        with patch.object(public, 'dispatch', side_effect=lambda spec, rest, inv: called.append(rest) or 0):
            public.public_dispatch(spec, ['plan', '--notices', '--json'], None)
            public.public_dispatch(spec, ['apply', '--notices', '--expect', expected, '--json'], None)
        self.assertEqual(called, [['plan', '--notices', '--json'],
            ['apply', '--notices', '--expect', expected, '--json']])

    def test_source_copy_refuses_before_constructing_administration_or_exchange(self):
        with patch.object(cli, 'exchange') as exchange, patch.object(ce_admin, 'Admin') as admin, \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            code = cli.main(['retire-request', 'plan', 'oq-' + '0' * 24, '--json'])
        self.assertEqual(code, 3)
        self.assertFalse(json.loads(out.getvalue())['ok'])
        exchange.assert_not_called()
        admin.assert_not_called()

    def test_installed_path_chain_refuses_symlinks_nonroot_and_writable_parents(self):
        installed = pathlib.Path('/synthetic-installed')
        for mode, uid in ((stat.S_IFLNK | 0o755, 0), (stat.S_IFREG | 0o775, 0), (stat.S_IFREG | 0o755, 1000)):
            with self.subTest(mode=mode, uid=uid), patch.object(cli, '__file__', str(installed / 'lib/ce_owner_request_cli.py')), \
                    patch.object(c, 'INSTALLED', installed), patch('os.geteuid', return_value=0), \
                    patch('ce_admin_exec.trusted_path'), patch.object(pathlib.Path, 'lstat',
                        return_value=types.SimpleNamespace(st_mode=mode, st_uid=uid)):
                with self.assertRaises(q.Refused):
                    cli.retirement_installed()

    def test_public_registry_dispatches_real_plan_and_exact_apply_verb(self):
        from ce_dev import cli as public, registry
        spec = registry.by_path(('tasks', 'retire-request'))
        ident = 'oq-' + '0' * 24
        called = []
        with patch.object(public, 'dispatch', side_effect=lambda spec, rest, inv: called.append(rest) or 0):
            public.public_dispatch(spec, ['plan', ident, '--json'], None)
            public.public_dispatch(spec, ['apply', ident, '--expect', '{"row":"apply"}', '--json'], None)
        self.assertEqual(called, [['plan', ident, '--json'], ['apply', ident, '--expect', '{"row":"apply"}', '--json']])
        self.assertTrue(spec.root)

    def test_apply_requires_the_explicit_bounded_expectation_and_has_no_sender_claim(self):
        with patch.object(cli, 'retirement_installed'), patch.object(ce_admin, 'Admin') as admin, \
                patch.object(cli, 'retire_request', return_value={'ok': True}) as retire, \
                patch('sys.stdout', new_callable=io.StringIO):
            code = cli.main(['retire-request', 'apply', 'oq-' + '0' * 24, '--expect', '{"synthetic":"expectation"}', '--json'])
        self.assertEqual(code, 0)
        retire.assert_called_once_with(admin.return_value, 'apply', 'oq-' + '0' * 24, expected={'synthetic': 'expectation'})

    def test_real_owner_principal_refuses_root_services_and_inactive_ssh_fixtures(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = pathlib.Path(directory)
            (proc / 'self').mkdir()
            run = Mock(return_value=types.SimpleNamespace(returncode=0,
                stdout='Remote=yes\nService=sshd\nType=tty\nState=active\nUser=1000\nTTY=pts/fixture\n'))
            cases = [({'SUDO_UID': '0'}, '1000', '0::/user.slice/session-42.scope', True, run.return_value),
                ({'SUDO_UID': '1000'}, '4294967295', '0::/system.slice/orca-serve.service', True, run.return_value),
                ({'SUDO_UID': '1000'}, '1000', '0::/system.slice/ce-admin-fixture.service', True, run.return_value),
                ({'SUDO_UID': '1000'}, '1000', '0::/user.slice/session-42.scope', False, run.return_value),
                ({'SUDO_UID': '1000'}, '1000', '0::/user.slice/session-42.scope', True,
                 types.SimpleNamespace(returncode=0, stdout=run.return_value.stdout.replace('State=active', 'State=closing'))),
                ({'SUDO_UID': '1000'}, '1000', '0::/user.slice/session-42.scope', True,
                 types.SimpleNamespace(returncode=0, stdout=run.return_value.stdout.replace('Service=sshd', 'Service=orca')))]
            for env, uid, cgroup, tty, response in cases:
                with self.subTest(uid=uid, cgroup=cgroup, tty=tty, env=env), \
                        patch('os.geteuid', return_value=0), patch.object(c, 'uidgid', return_value=(1000, 1000)), \
                        patch.dict('os.environ', env, clear=True), patch('os.isatty', return_value=tty), \
                        patch('os.ttyname', return_value='/dev/pts/fixture'):
                    (proc / 'self/loginuid').write_text(uid)
                    (proc / 'self/cgroup').write_text(cgroup)
                    run.return_value = response
                    with self.assertRaises(ce_admin.Refusal):
                        ce_admin.owner_principal(proc=proc, run=run)


if __name__ == '__main__':
    unittest.main()
