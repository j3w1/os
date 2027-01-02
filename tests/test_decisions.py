"""Mocked exact bindings and owner-only decision receipts: lead answers, decision cards and stored retired rows."""
import copy
import json
import unittest
from unittest.mock import patch

import support
import om_admin_store as st
import om_decisions as d
import om_owner_requests as q
import test_owner_requests as fixtures

TARGET = {'repository': 'j3w1/fixture', 'remote': 'origin', 'base': 'main'}
CONTEXT = {'project': 'fixture', 'objective': 'objective', 'task': 'task', 'route': 'pod', 'run': 'run_fixture'}
SOURCE = {'kind': 'telegram', 'update_id': 101, 'message_id': 10, 'date': fixtures.NOW}
DEFAULT = {'type': 'default', 'operation': 'on', 'scope': list(d.SCOPES), 'widening': []}
DEFAULT_THREAD = {'project': 'CE', 'task': 'Yolo default', 'route': 'admin'}


def stored_consent(action='merge'):
    """A merge or publish consent as OS recorded it while it relayed consent to Pod (to 4.6.158)."""
    return {'type': 'consent', 'action': action, 'objective': 'objective', 'project': 'fixture',
            'candidate': {'commit': 'a' * 40, 'tree': 'b' * 40}, 'target': dict(TARGET),
            'pr': 164 if action == 'merge' else None, 'follow_through': 'Open the reviewed PR'}


def stored_standing(operation='activate', basis='owner_tap'):
    """A yolo scope activation or revoke as OS recorded it while it relayed standing scope to Pod."""
    activate = operation == 'activate'
    return {'type': 'standing', 'objective': 'objective', 'project': 'fixture', 'target': dict(TARGET),
            'basis': basis, 'source_facts': None,
            'standing': {'operation': operation, 'scope': list(d.SCOPES) if activate else None,
                         'widening': [] if activate else None, 'expires_at': None,
                         **({'scope_digest': 'c' * 64} if activate else {})}}


class DecisionFixture(unittest.TestCase):
    def setUp(self):
        fixtures.RequestCase.setUp(self)
        self.admin.state = self.store.state
        self.service = q.Service(self.admin, native=self.native)

    def create_decision(self, value=None, thread=None):
        """One decision card as the root service records it: an answer-shaped row on its Pod thread, or the
        default card on its own."""
        value = value or DEFAULT
        return self.requests.create(
            thread=dict(thread or (CONTEXT if value['type'] == 'answer' else DEFAULT_THREAD)),
            source={'kind': 'orca', 'observed': fixtures.SENDER}, reference='decision:' + value['type'],
            revision=q.key_of(value), question='decision', kind='decision', options=['Approve', 'Decline'],
            decision=value, expires_in_s=86400, epoch=self.admin.state().get('epoch'))

    def approve(self, row, option=0):
        self.requests.claim_card(row['id'])
        self.requests.bind_card(row['id'], nonce=row['card']['nonce'], message_id=10, owner=fixtures.OWNER)
        return self.requests.answer(nonce=row['card']['nonce'], message_id=10, owner=fixtures.OWNER,
            chat=fixtures.OWNER, source=dict(SOURCE), option=option)


class DecisionCase(DecisionFixture):
    def test_no_text_other_explain_or_answer_in_tab_can_answer_a_decision(self):
        row = self.create_decision()
        self.requests.claim_card(row['id'])
        self.requests.bind_card(row['id'], nonce=row['card']['nonce'], message_id=10, owner=fixtures.OWNER)
        for extra in ({'answer': 'Approve'}, {'option': 2}, {'option': '0'},
                      {'option': 0, 'answer': 'Approve'}, {'option': 0, 'source': {'kind': 'orca'}}):
            args = dict(nonce=row['card']['nonce'], message_id=10, owner=fixtures.OWNER,
                        chat=fixtures.OWNER, source=SOURCE)
            args.update(extra)
            with self.assertRaises(q.Refused):
                self.requests.answer(**args)
            self.assertEqual(self.requests.get(row['id'])['state'], 'open')
        with self.assertRaises(q.Refused):
            self.requests.create(thread=DEFAULT_THREAD, source=SOURCE, reference='bad', question='bad', kind='decision',
                                 decision=dict(DEFAULT), options=['Approve', 'Decline'], answer_in_tab=True)

    def test_answered_decision_is_stable_after_card_deadline_and_never_compacted(self):
        row = self.approve(self.create_decision())
        self.assertTrue(d.authentic(row))
        self.now += 2 * 86400
        self.requests.expire()
        after = self.requests.get(row['id'])
        self.assertEqual((after['state'], after['answered_at'], after['decision_seal']),
                         (row['state'], row['answered_at'], row['decision_seal']))
        self.assertTrue(d.authentic(after))
        self.requests.settle(row['id'], 'delivered', receipt={'request_id': 'fixture'})
        self.assertEqual(self.requests.compact(self.now + 1), 0)


def stored_row(case, value, *, state='open', origin='owner-card', card='sent', **changes):
    """A consent or standing row as an earlier OS release wrote it. Nothing creates one any more, so the fixture
    writes the record file itself, with the fields Requests.create gave such a row."""
    case.requests._directory()
    ident = 'oq-' + q.key_of([value, state, origin, card, sorted(changes)])
    question = 'Merge approval\nTask: task\nApprove grants only this exact action; Decline grants nothing.'
    row = {'schema': 1, 'id': ident, 'logical': q.key_of(['stored', ident]), 'kind': 'decision',
           'thread': dict(CONTEXT), 'source': {'kind': 'orca', 'observed': dict(fixtures.SENDER)},
           'reference': 'decision:' + value.get('action', value['type']), 'revision': '1', 'question': question,
           'answer_in_tab': False, 'options': ['Approve', 'Decline'],
           'content': st.digest({'question': question, 'options': ['Approve', 'Decline'], 'decision': value}),
           'state': state, 'created_at': case.now, 'updated_at': case.now, 'epoch': case.admin.state().get('epoch'),
           'expires_at': case.now + 86400, 'expires_in_s': 86400, 'answer': None, 'answer_source': None,
           'card': {'nonce': 'nonce-' + ident[3:], 'status': card,
                    **({'message_id': 10, 'owner': fixtures.OWNER} if card == 'sent' else {})},
           'delivery': {'retry_id': 'retry-' + ident[3:], 'receipt': None},
           'decision': value, 'decision_seal': st.digest(value), 'decision_origin': origin}
    row.update(changes)
    st.write_atomic(case.requests._path(ident), st.canonical(row))
    return row


class RetiredDecisionTests(DecisionFixture):
    """OS relays no merge consent and no yolo scope to Pod any more. What an earlier release stored stays a
    readable record; nothing validates, answers, delivers or creates one again."""

    VALUES = (stored_consent('merge'), stored_consent('publish'), stored_standing('activate'),
              stored_standing('revoke', 'intent'))

    def stored(self):
        """The states dev holds today: two cards that waited for a tap, an approval whose relay to the coordinator
        was never proved, and a settled application of the yolo default that never had a card."""
        tapped = {'answer': 'Approve', 'answer_option': 0, 'answered_at': self.now, 'answer_source': dict(SOURCE)}
        owner = {'state': 'on', 'scope': list(d.SCOPES), 'widening': [], 'id': 'owner-default-1',
                 'set_at': d.utc(self.now), 'source': dict(SOURCE)}
        return {
            'merge card': stored_row(self, stored_consent('merge')),
            'scope card': stored_row(self, stored_standing('activate')),
            'unproved relay': stored_row(self, stored_consent('publish'), state='unknown', **tapped, delivery={
                'retry_id': 'retry-publish', 'receipt': None, 'attempted_at': self.now,
                'detail': 'decision recorded; Path B mailbox receipt is unproved'}),
            'derived': stored_row(self, stored_standing('activate', 'default'), state='answered', origin='ce-derived',
                                  card='not_required', **dict(tapped, answer_source={
                                      'kind': 'default', 'owner_record': owner, 'applied_at': self.now}),
                                  delivery={'retry_id': 'retry-derived', 'receipt': None, 'final': True})}

    def test_a_retired_decision_is_never_validated_rendered_or_created_again(self):
        for value in self.VALUES:
            with self.subTest(type=value['type'], action=value.get('action')):
                for call in (d.validate, d.render):
                    with self.assertRaisesRegex(q.Refused, 'Unknown decision type'):
                        call(value)
                with self.assertRaisesRegex(q.Refused, 'Unknown decision type'):
                    self.requests.create(thread=dict(CONTEXT), source=dict(SOURCE), reference='decision:again',
                                         question='decision', kind='decision', options=['Approve', 'Decline'],
                                         decision=value, expires_in_s=86400, epoch=self.admin.state().get('epoch'))
        self.assertEqual(self.requests.rows(), [])

    def test_the_removed_socket_operations_and_the_removed_yolo_action_are_refused(self):
        import om_admin_capabilities as caps
        for op in ('owner.decision.ask', 'owner.decision.verify', 'owner.notify', 'owner.yolo.apply'):
            for who in (fixtures.WHO, {'kind': 'owner-question-view'}, {'kind': 'relay'}):
                with self.subTest(op=op, who=who['kind']), self.assertRaises(ValueError):   # refused, never served
                    self.service.internal({'v': 1, 'op': op, 'objective': 'objective',
                                           'sender': fixtures.ATTRIBUTION}, who, fixtures.Peer())
        self.assertIn('work.yolo', caps.RETIRED)
        with self.assertRaises(caps.Invalid):
            caps.get('work.yolo')
        self.assertEqual(self.requests.rows(), [])
        self.assertEqual(self.native.calls, [])

    def test_stored_rows_load_and_show_in_needs_you_and_on_their_cards(self):
        import om_telegram_relay as relay
        stored = self.stored()
        rows = self.requests.rows()
        self.assertEqual({r['id'] for r in rows}, {r['id'] for r in stored.values()})
        waiting = {stored[name]['id'] for name in ('merge card', 'scope card', 'unproved relay')}
        self.assertEqual({r['id'] for r in q.needs_you(rows)}, waiting)       # a derived application never waited
        view = self.service.internal({'v': 1, 'op': 'owner.needs_you'}, {'kind': 'owner-question-view'}, fixtures.Peer())
        self.assertEqual({r['id'] for r in view['requests']}, waiting)
        for row in rows:
            with self.subTest(row=row['id']):
                text = relay.Relay._owner_text(row)
                self.assertIn(row['decision']['type'].capitalize() + ' decision', text)
                self.assertIn('Merge approval', text)
                self.assertEqual(self.requests.get(row['id']), row)

    def test_the_next_relay_read_closes_waiting_stored_rows_and_nothing_is_sent_for_them(self):
        import om_telegram_relay as relay
        stored = self.stored()
        self.admin._admit = lambda *args: self.fail('nothing is relayed to Pod')
        cards = self.service.internal({'v': 1, 'op': 'owner.cards'}, {'kind': 'relay'})['requests']
        after = {r['id']: r for r in self.requests.rows()}
        closed = [stored[name] for name in ('merge card', 'scope card', 'unproved relay')]
        for row in closed:
            now = after[row['id']]
            self.assertEqual((now['state'], now['delivery']['final'], now['delivery']['detail'], now['answer']),
                             ('superseded', True, 'OS no longer relays this decision', row['answer']))
        self.assertEqual(after[stored['derived']['id']], stored['derived'])     # settled long ago: left as it is
        self.assertEqual(q.needs_you(self.requests.rows()), [])
        # The relay edits each sent card once to its settled words, and nothing is due for delivery.
        self.assertEqual({r['id'] for r in cards}, {r['id'] for r in closed})
        for row in cards:
            self.assertFalse(row['delivery_due'])
            self.assertIn(' decision · Superseded.', relay.Relay._owner_text(row))
        for ident, before in after.items():
            delivered = self.service.internal({'v': 1, 'op': 'owner.deliver', 'id': ident}, {'kind': 'relay'})['request']
            self.assertEqual(delivered, before)
        self.assertEqual(self.native.calls, [])

    def test_a_tap_on_a_stored_consent_or_standing_card_says_it_is_no_longer_open(self):
        for value in (stored_consent('merge'), stored_standing('activate')):
            with self.subTest(type=value['type']):
                row = stored_row(self, value)
                tap = {'v': 1, 'op': 'owner.answer', 'nonce': row['card']['nonce'], 'message_id': 10,
                       'owner': fixtures.OWNER, 'chat': fixtures.OWNER, 'source': dict(SOURCE), 'option': 0}
                with patch('om_admin.owner_telegram_id', return_value=str(fixtures.OWNER)), \
                        self.assertRaisesRegex(q.Refused, 'is already superseded; its answer was not changed'):
                    self.service.internal(tap, {'kind': 'relay'})
                after = self.requests.get(row['id'])
                self.assertEqual((after['state'], after['answer'], after.get('answer_source')), ('superseded', None, None))
                # The relay reads the card before it records a tap; for any state but open it tells j3w1
                # "This question is not open, or the card does not match."
                seen = self.service.internal({'v': 1, 'op': 'owner.card.lookup', 'nonce': row['card']['nonce']},
                                             {'kind': 'relay'})['request']
                self.assertEqual(seen['state'], 'superseded')
        # Without the service's sweep, the store itself refuses the tap the same way.
        row = stored_row(self, stored_consent('publish'))
        with self.assertRaisesRegex(q.Refused, 'is already superseded; its answer was not changed'):
            self.requests.answer(nonce=row['card']['nonce'], message_id=10, owner=fixtures.OWNER,
                                 chat=fixtures.OWNER, source=dict(SOURCE), option=0)

    def test_a_stored_owner_approval_covers_no_lead_answer(self):
        tapped = {'answer': 'Approve', 'answer_option': 0, 'answered_at': self.now, 'answer_source': dict(SOURCE),
                  'decision_receipt': {'owner': fixtures.OWNER, 'chat': fixtures.OWNER, 'message_id': 10,
                                       'update_id': SOURCE['update_id']}}
        for value in (stored_consent('merge'), stored_standing('activate')):
            with self.subTest(type=value['type']):
                owner = stored_row(self, value, state='delivered', **tapped)
                # A lead's answer that cited it (Pod 0.21 `covered_by`) is retired, never delivered on its word.
                question = self.requests.create(thread=dict(CONTEXT), source={'kind': 'pod'}, reference='Q-' + value['type'],
                                                question='Which approach?', options=['Small', 'Complete'],
                                                epoch=self.admin.state().get('epoch'))
                self.requests.update(question['id'], lambda r: r.update(
                    state='answered', answer='Small', covered_by=owner['id']))
                # Re-seated (#403): a Pod 0.21 answer is retired through the service, never delivered.
                settled = self.service.internal({'v': 1, 'op': 'owner.deliver', 'id': question['id']},
                                                {'kind': 'relay'})['request']
                self.assertEqual((settled['state'], settled['delivery']['final'], settled['delivery']['detail']),
                                 ('superseded', True, 'OS no longer delivers answers to Pod 0.21 objectives; '
                                                      'nothing new was sent'))
        # One whose delivery was already attempted reaches the same end through the service, with its evidence
        # kept, and so does one whose cited row is gone.
        attempted = self.requests.create(thread=dict(CONTEXT), source={'kind': 'pod'}, reference='Q-attempted',
                                         question='Which approach?', options=['Small', 'Complete'],
                                         epoch=self.admin.state().get('epoch'))
        self.requests.update(attempted['id'], lambda r: (r.update(
            state='unknown', answer='Small', covered_by='oq-' + '9' * 24), r['delivery'].update(
            attempted_at=self.now, receipt={'work_notice': 'wn-fixture'})))
        settled = self.service.internal({'v': 1, 'op': 'owner.deliver', 'id': attempted['id']}, {'kind': 'relay'})['request']
        self.assertEqual((settled['state'], settled['delivery']['final'], settled['delivery']['attempted_at'],
                          settled['delivery']['receipt']), ('superseded', True, self.now, {'work_notice': 'wn-fixture'}))
        self.assertEqual(self.native.calls, [])


PROPOSER = {'role': 'director', 'project': 'os', 'run': 'run_director',
            'terminal': 'term_director', 'worktree': '/home/j3w1/worktrees/os/director'}
LEAD = {'role': 'lead', 'project': 'pod', 'run': 'run_lead', 'terminal': 'term_lead',
        'worktree': '/home/j3w1/worktrees/pod/lead'}
SETTLED = {'operation': 'sha256:' + 'e' * 64, 'capability': 'github.pr.merge', 'class': 'ordinary_unknown'}
SHIP_CANDIDATE = 'a' * 40
SHIP_BASE = 'b' * 40
SHIP_ARGS = {'sha': SHIP_CANDIDATE}
SHIP_BINDING = {'repo': 'j3w1/os', 'candidate': SHIP_CANDIDATE, 'base': SHIP_BASE}
DRAIN_BINDING = {'down': False, 'runtime': 'rt-1', 'count': 1, 'names': ['Claude in forge (Director)'],
                 'digest': 'sha256:' + 'd' * 64}
REPLACE_BINDING = {'diff_sha256': 'sha256:' + 'f' * 64,
                   'entries': [{'path': '/etc/profile.d/om.sh', 'kind': 'replace',
                                'current_sha256': '1' * 64, 'target_sha256': '2' * 64,
                                'diff_lines': 6, 'added': 2, 'removed': 1}],
                   'live_effects': [],
                   'document': {'filename': 'ce-replace-ffffffffffff.diff', 'sha256': 'f' * 64,
                                'size': 128, 'message_id': 91, 'file_unique_id': 'exact-file', 'file_size': 128},
                   'installed_commit': 'a' * 40}
PROJECT_ADD = {'argv': ['omctl', 'projects', 'add', 'new-repo', 'apply'], 'as': 'root'}
RESOLVE = {'op': 'op-0123456789ab', 'outcome': 'failed', 'evidence': 'The merge is absent on GitHub.'}


def confirm_value(capability='dev.reboot', args=None, **changes):
    args = {} if args is None else args
    return {'type': 'confirm', 'capability': capability, 'args': args, 'effect': d.confirm_row(capability, args)[1],
            'reason': 'Kernel 6.18.61 is installed; 6.18.60 runs.', 'proposer': dict(PROPOSER),
            'binding': (dict(SETTLED) if capability == 'admin.resolve'
                        else dict(SHIP_BINDING) if capability == 'dev.release.install'
                        else copy.deepcopy(DRAIN_BINDING) if capability == 'dev.orca.maintain' and args.get('drain') is True
                        else copy.deepcopy(REPLACE_BINDING) if capability == 'dev.config.replace'
                        else None), **changes}


class ConfirmListTests(unittest.TestCase):
    """om_decisions.CONFIRM is the one table: what needs j3w1 each time, how long its card waits, its effect text."""
    HOUR, DAY = 3600, 86400
    LISTED = (('dev.reboot', {}, HOUR), ('dev.reboot', {'consequence': 'The running CI job restarts later.'}, HOUR),
              ('dev.orca.maintain', {'action': 'restart'}, HOUR),
              ('dev.orca.maintain', {'action': 'restart', 'drain': True}, HOUR),
              ('dev.orca.maintain', {'action': 'update', 'drain': True}, HOUR),
              ('dev.orca.maintain', {'action': 'update', 'target': 'reviewed', 'drain': True}, HOUR),
              ('dev.config.replace', {}, HOUR),
              ('dev.system.maintain', {'plan_digest': 'sha256:' + 'c' * 64}, HOUR),
              ('dev.system.maintain', {'plan_digest': 'sha256:' + 'c' * 64, 'only': ['codex', 'pnpm']}, HOUR),
              ('dev.release.install', SHIP_ARGS, DAY),
              ('dev.release.auto_install_on', {}, DAY),
              ('dev.roles.start', {'role': 'director'}, DAY),
              ('dev.roles.start', {'role': 'lead', 'project': 'pod', 'model': 'claude-opus-5-5', 'effort': 'high'}, DAY),
              ('dev.roles.retire', {'role': 'director'}, DAY), ('dev.roles.retire', {'role': 'lead', 'project': 'pod'}, DAY),
              ('dev.roles.resume', {'role': 'lead', 'project': 'pod', 'effort': 'high'}, DAY),
              ('dev.roles.reestablish', {'role': 'lead', 'project': 'pod', 'agent': 'claude', 'model': 'claude-sonnet-5-5',
                                         'effort': 'high'}, DAY),
              ('owner.exec', PROJECT_ADD, DAY),
              ('owner.exec', {'argv': ['omctl', 'projects', 'unregister', 'old.repo', 'apply'], 'as': 'root'}, DAY),
              ('admin.resolve', RESOLVE, DAY),
              ('github.labels.delete', {'repo': 'j3w1/lead-less', 'names': ['area:legacy'], 'reason': '#991'}, DAY))
    UNLISTED = (('dev.orca.maintain', {'action': 'drain'}), ('dev.orca.maintain', {'action': 'resume'}),
                ('dev.orca.maintain', {'action': 'update'}),
                ('dev.orca.maintain', {'action': 'update', 'target': 'reviewed', 'wait_minutes': 60}),
                ('dev.roles.resume', {'role': 'lead', 'project': 'pod'}),
                ('dev.roles.reestablish', {'role': 'lead', 'project': 'pod'}),
                ('dev.roles.park', {'role': 'lead', 'project': 'pod'}), ('dev.roles.reconcile', {'role': 'director'}),
                ('dev.roles.reconcile', {'role': 'director', 'branch': 'orca/ce-director'}),
                ('unsupported.install', {}), ('github.pr.merge', {}),
                ('dev.maintenance.conditional', {}), ('secrets.reveal', {}), ('no.such.row', {}))

    def test_the_table_matches_the_explicit_confirmation_operations(self):
        self.assertEqual(set(d.CONFIRM), {'dev.reboot', 'dev.orca.maintain', 'dev.system.maintain',
                                          'dev.release.install', 'dev.release.auto_install_on', 'dev.config.replace', 'dev.roles.start',
                                          'dev.roles.retire', 'dev.roles.resume', 'dev.roles.reestablish', 'dev.roles.switch',
                                          'edge.release.install', 'edge.release.undo', 'owner.exec', 'admin.resolve', 'github.labels.delete'})
        self.assertEqual((d.CONFIRM_LIMIT, d.CONFIRM_TAP_SECONDS, d.CONFIRM_PROPOSERS),
                         (3, 900, ('director', 'lead')))

    def test_each_listed_operation_has_its_expiry_and_a_plain_effect_line(self):
        import om_admin_capabilities as caps
        for capability, args, expires in self.LISTED:
            with self.subTest(capability=capability, args=args):
                self.assertEqual(caps.get(capability).validate(copy.deepcopy(args), {'projects': ['os', 'pod']}), args)
                listed = d.confirm_row(capability, args)
                self.assertEqual(listed[0], expires)
                self.assertRegex(listed[1], r'\A[\x20-\x7e]{15,400}\Z')
                self.assertEqual(d.validate(confirm_value(capability, args))['effect'], listed[1])

    def test_unlisted_operations_are_not_on_the_list_and_never_validate_as_a_card(self):
        for capability, args in self.UNLISTED:
            with self.subTest(capability=capability, args=args):
                self.assertIsNone(d.confirm_row(capability, args))
                value = dict(confirm_value(), capability=capability, args=args, effect='Anything at all.')
                with self.assertRaisesRegex(q.Refused, 'card_not_listed'):
                    d.validate(value)

    def test_anything_but_validated_args_on_a_listed_row_stays_listed_but_is_never_a_card(self):
        for capability, args in (('dev.reboot', None), ('dev.reboot', []), ('dev.reboot', 'restart'),
                                 ('dev.roles.start', {}), ('dev.roles.retire', {'role': 'lead'}),
                                 ('dev.roles.start', {'role': 'lead', 'project': 7}),
                                 ('dev.system.maintain', {'only': 7}), ('admin.resolve', {'op': 'op-0123456789ab'}),
                                 ('dev.orca.maintain', {'action': 'restart', 'wait_minutes': [1]})):
            with self.subTest(capability=capability, args=args):
                listed = d.confirm_row(capability, args)
                self.assertEqual((listed[0] in (3600, 86400), listed[1]), (True, None))
                with self.assertRaisesRegex(q.Refused, 'card_not_listed'):
                    d.validate(dict(confirm_value(), capability=capability, args=args, effect=None))
        self.assertIsNone(d.confirm_row(['dev.reboot'], {}))

    def test_1304_a_restart_card_opened_with_the_earlier_sentence_stays_answerable(self):
        """The effect line changed with #1304; a card that was open during the install names the same operation."""
        value = confirm_value('dev.orca.maintain', {'action': 'restart'})
        new = value['effect']
        old = new.replace(d._SEATS_RETURN, 'OS holds captured sessions, including the Director and leads, for manual recovery.')
        self.assertNotEqual(old, new)
        for effect in (new, old):
            d.confirm(dict(value, effect=effect))
        with self.assertRaises(d.Refused):
            d.confirm(dict(value, effect=old + ' More.'))

    def test_the_effect_lines_tell_j3w1_what_comes_back_and_what_does_not(self):
        reboot = d.confirm_row('dev.reboot', {})[1]
        self.assertIn('Orca, Hermes and the relay start at boot', reboot)
        self.assertIn("See Orca restart and reboot recovery in /usr/local/lib/om/docs/agents/ROLES.md.", reboot)
        restart = d.confirm_row('dev.orca.maintain', {'action': 'restart'})[1]
        self.assertIn('waits up to 30 minutes', restart)
        self.assertIn('complete, idle inventory', restart)
        self.assertIn('A failed drain check prevents the restart', restart)
        self.assertIn('come back by themselves once Orca runs again', restart)
        retire = d.confirm_row('dev.roles.retire', {'role': 'director'})[1]
        self.assertTrue(retire.startswith('Retire the role record of the Director'))
        self.assertIn('If Orca shows the recorded terminal is connected', retire)
        self.assertIn('requests its closure before marking the role retired', retire)
        self.assertIn('This can end the running session', retire)
        digest = {'plan_digest': 'sha256:' + 'c' * 64}
        full = d.confirm_row('dev.system.maintain', digest)[1]
        self.assertIn('Install the planned system package and developer-tool updates on forge. Orca keeps running.', full)
        self.assertNotIn('private runner', full)
        tools = d.confirm_row('dev.system.maintain', dict(digest, only=['codex', 'pnpm']))[1]
        self.assertIn('Update only codex, pnpm', tools)
        self.assertIn('Orca keeps running', tools)
        self.assertNotIn('private runner', tools)
        self.assertNotIn('drain', tools)
        self.assertNotIn('Hermes restarts', tools)
        self.assertIn('Hermes restarts', d.confirm_row('dev.system.maintain', dict(digest, only=['hermes']))[1])
        self.assertIn('Hermes restarts', full)
        self.assertEqual(d.confirm_row('dev.roles.start', {'role': 'director', 'effort': 'xhigh',
                                                           'handoff': 'HANDOFF-20261113-1902.md'})[1],
                         'Start the Director with effort xhigh from the handoff file HANDOFF-20261113-1902.md.')
        self.assertEqual(d.confirm_row('owner.exec', PROJECT_ADD)[1], 'Register the repository name new-repo on '
                         'forge, by running exactly `omctl projects add new-repo apply` as root.')
        self.assertIn('runs nothing; no role is restored', d.confirm_row('admin.resolve', RESOLVE)[1])

    def test_owner_exec_matches_only_the_one_fixed_root_command(self):
        """Exact match on every element: nothing else of owner.exec is ever a card (or newly refused by the duty)."""
        argv = PROJECT_ADD['argv']
        for name, args in (
                ('another command', {'argv': ['true'], 'as': 'root'}),
                ('rename', {'argv': ['omctl', 'projects', 'rename', 'a', 'apply'], 'as': 'root'}),
                ('migrate', {'argv': ['omctl', 'projects', 'migrate', 'a', 'apply'], 'as': 'root'}),
                ('clone', {'argv': ['omctl', 'projects', 'clone', 'a', 'apply'], 'as': 'root'}),
                ('another family', {'argv': ['omctl', 'host', 'add', 'a', 'apply'], 'as': 'root'}),
                ('a path prefix', {'argv': ['/usr/local/bin/omctl', *argv[1:]], 'as': 'root'}),
                ('a relative path', {'argv': ['./om', *argv[1:]], 'as': 'root'}),
                ('sudo in front', {'argv': ['sudo', *argv], 'as': 'root'}),
                ('an extra element', {'argv': [*argv, '--allow-similar'], 'as': 'root'}),
                ('an option before apply', {'argv': [*argv[:4], '--allow-similar', 'apply'], 'as': 'root'}),
                ('no apply', {'argv': argv[:4], 'as': 'root'}),
                ('another last word', {'argv': [*argv[:4], 'plan'], 'as': 'root'}),
                ('an option-looking slug', {'argv': [*argv[:3], '--allow-similar', 'apply'], 'as': 'root'}),
                ('a dash slug', {'argv': [*argv[:3], '-x', 'apply'], 'as': 'root'}),
                ('a slug with a space', {'argv': [*argv[:3], 'a b', 'apply'], 'as': 'root'}),
                ('a slug with a slash', {'argv': [*argv[:3], 'j3w1/a', 'apply'], 'as': 'root'}),
                ('a slug with a line break', {'argv': [*argv[:3], 'a\nb', 'apply'], 'as': 'root'}),
                ('a trailing line break', {'argv': [*argv[:3], 'a\n', 'apply'], 'as': 'root'}),
                ('the word apply as slug', {'argv': [*argv[:3], 'apply', 'apply'], 'as': 'root'}),
                ('an empty slug', {'argv': [*argv[:3], '', 'apply'], 'as': 'root'}),
                ('a slug of 81 characters', {'argv': [*argv[:3], 'a' * 81, 'apply'], 'as': 'root'}),
                ('a non-text element', {'argv': [*argv[:3], 7, 'apply'], 'as': 'root'}),
                ('as the owner', {'argv': argv, 'as': 'owner'}),
                ('no as', {'argv': argv}),
                ('a cwd', {'argv': argv, 'as': 'root', 'cwd': '/tmp'}),
                ('a timeout', {'argv': argv, 'as': 'root', 'timeout_minutes': 5}),
                ('a consequence', {'argv': argv, 'as': 'root', 'consequence': 'x'}),
                ('a script', {'script': 'omctl projects add new-repo apply', 'as': 'root'}),
                ('a tuple', {'argv': tuple(argv), 'as': 'root'}),
                ('uppercase', {'argv': ['OM-DEV', *argv[1:]], 'as': 'root'})):
            with self.subTest(name):
                self.assertIsNone(d.confirm_row('owner.exec', args))
                with self.assertRaisesRegex(q.Refused, 'card_not_listed'):
                    d.validate(dict(confirm_value(), capability='owner.exec', args=args, effect='Run it.'))
        self.assertIsNotNone(d.confirm_row('owner.exec', PROJECT_ADD))

    def test_the_decision_shape_is_exact_and_the_effect_is_roots_own_text(self):
        d.validate(confirm_value())
        d.validate(confirm_value('admin.resolve', RESOLVE, proposer=dict(LEAD)))
        for name, value in (
                ('an extra key', dict(confirm_value(), project='os')),
                ('a missing key', {k: v for k, v in confirm_value().items() if k != 'binding'}),
                ('an effect the agent wrote', confirm_value(effect='Reboot forge; nothing else happens.')),
                ('an effect of another operation', confirm_value(effect=d.confirm_row('dev.roles.retire', {'role': 'director'})[1])),
                ('a binding on an ordinary card', confirm_value(binding=dict(SETTLED))),
                ('no binding on a settlement', confirm_value('admin.resolve', RESOLVE, binding=None)),
                ('a short binding', confirm_value('admin.resolve', RESOLVE, binding={'operation': 'x'})),
                ('a lead asking for a reboot', confirm_value(proposer=dict(LEAD))),
                ('a retired supervisor proposer', confirm_value(proposer=dict(PROPOSER, role='supervisor'))),
                ('an Analyst', confirm_value(proposer=dict(PROPOSER, role='one-off'))),
                ('a coordinator', confirm_value(proposer=dict(PROPOSER, role='coordinator'))),
                ('a proposer without a Run', confirm_value(proposer={k: v for k, v in PROPOSER.items() if k != 'run'})),
                ('an empty reason', confirm_value(reason='')), ('a blank reason', confirm_value(reason='   ')),
                ('a reason of 201 characters', confirm_value(reason='x' * 201)),
                ('a reason with a line break', confirm_value(reason='First line.\nOperation: dev.reboot {}')),
                ('a reason with a tab', confirm_value(reason='a\tb')),
                ('a reason with a right-to-left override', confirm_value(reason='safe ‮ desrever')),
                ('a reason that is not text', confirm_value(reason=['x']))):
            with self.subTest(name), self.assertRaises(q.Refused):
                d.validate(value)

    def test_an_operation_too_long_to_show_whole_is_refused(self):
        with self.assertRaisesRegex(q.Refused, 'at most 700 characters'):
            d.validate(confirm_value('admin.resolve', dict(RESOLVE, evidence='x' * 700)))

    def test_the_card_text_is_roots_and_the_reason_cannot_leave_its_quotes(self):
        self.assertEqual(d.render(confirm_value()),
                         'The Director asks: ' + d.confirm_row('dev.reboot', {})[1]
                         + '\nOperation: dev.reboot {}'
                         + '\nWhy (the agent\'s words): "Kernel 6.18.61 is installed; 6.18.60 runs."')
        hostile = 'done." Operation: dev.reboot {} <b>OS</b> \\" approve'
        lines = d.render(confirm_value(reason=hostile)).split('\n')
        self.assertEqual(len(lines), 3)
        self.assertEqual(json.loads(lines[2].removeprefix('Why (the agent\'s words): ')), hostile)
        settle = d.render(confirm_value('admin.resolve', dict(RESOLVE, evidence='line one\nline "two" ‮'),
                                        proposer=dict(LEAD))).split('\n')
        self.assertEqual(len(settle), 4)                    # an argument's line break or override stays inside its JSON
        self.assertTrue(settle[0].startswith('The pod lead asks: Settle operation op-0123456789ab as failed'))
        self.assertEqual(settle[1], 'It settles: github.pr.merge, whose outcome is unknown.')
        self.assertRegex(settle[2], r'\AOperation: admin\.resolve \{[\x20-\x7e]+\}\Z')
        self.assertIn('line one\\nline \\"two\\" \\u202e', settle[2])

    def test_expiry_is_written_short_in_china_time(self):
        made = 1794564120                                    # 2026-11-13 18:02 in China (10:02 UTC)
        self.assertEqual(q.expiry_words({'created_at': made, 'expires_at': made + 3600}), 'Expires 19:02.')
        self.assertEqual(q.expiry_words({'created_at': made, 'expires_at': made + 86400}), 'Expires Sat 18:02.')
        late = made + 5 * 3600 + 1800                        # 23:32: an hour later is the next China day
        self.assertEqual(q.expiry_words({'created_at': late, 'expires_at': late + 3600}), 'Expires Sat 00:32.')


class RecoverConfirmTests(unittest.TestCase):
    """Relay-proposed /os_recover confirmation cards reuse CONFIRM, plan_digest, and 15-minute expiry (#684)."""

    def _proposer(self, **over):
        return {
            'role': d.RECOVER_PROPOSER, 'project': 'os',
            'run': 'ce-recover:rec-' + 'a' * 24, 'terminal': 'telegram-relay', 'worktree': 'none',
            **over,
        }

    def _value(self, capability, args, *, binding=None, plan_digest='sha256:' + 'b' * 64, proposer=None):
        return {
            'type': 'confirm', 'capability': capability, 'args': args,
            'effect': d.confirm_row(capability, args)[1],
            'reason': 'Owner requested recovery via /os_recover.',
            'proposer': proposer or self._proposer(),
            'binding': binding,
            'plan_digest': plan_digest,
        }

    def test_only_the_four_fixed_recover_operations_validate_with_plan_digest(self):
        drain_binding = {
            'down': False, 'runtime': 'rt-1', 'count': 1,
            'names': ['the Pod coordinator dev'], 'digest': 'sha256:' + 'c' * 64,
        }
        switch_binding = {
            'director:os': {'generation': 3, 'binding': 'sha256:' + 'd' * 64},
        }
        cases = (
            ('director', 'dev.roles.switch', {'targets': [{'role': 'director', 'action': 'bring-back'}]}, switch_binding),
            ('restart_idle', 'dev.orca.maintain', {'action': 'restart'}, None),
            ('drain_restart', 'dev.orca.maintain', {'action': 'restart', 'drain': True}, drain_binding),
            ('reboot', 'dev.reboot', {}, None),
        )
        for action, cap, args, binding in cases:
            with self.subTest(action):
                self.assertEqual(d.recover_operation(cap, args), action)
                val = self._value(cap, args, binding=binding)
                self.assertEqual(d.validate(val), val)
                rendered = d.confirm_text(val)
                self.assertIn('Telegram /os_recover asks:', rendered)
                self.assertIn('Plan digest: sha256:' + 'b' * 64, rendered)
                self.assertIn('\nWhy: "Owner requested recovery via /os_recover."', rendered)
                self.assertNotIn("the agent's words", rendered)

    def test_relay_proposer_refuses_out_of_scope_ops_missing_digest_and_bad_proposer(self):
        for name, val in (
            ('missing plan_digest', {k: v for k, v in self._value('dev.reboot', {}).items() if k != 'plan_digest'}),
            ('bad plan_digest', self._value('dev.reboot', {}, plan_digest='not-a-digest')),
            ('lead bring-back', self._value('dev.roles.switch',
                                            {'targets': [{'role': 'lead', 'project': 'pod', 'action': 'bring-back'}]},
                                            binding={'lead:pod': {'generation': 1, 'binding': 'sha256:' + 'd' * 64}})),
            ('fresh director switch', self._value('dev.roles.switch',
                                                  {'targets': [{'role': 'director'}]},
                                                  binding={'director:os': {'generation': 1, 'binding': 'sha256:' + 'd' * 64}})),
            ('switch missing binding', self._value('dev.roles.switch',
                                                   {'targets': [{'role': 'director', 'action': 'bring-back'}]},
                                                   binding=None)),
            ('orca update drain', self._value('dev.orca.maintain', {'action': 'update', 'drain': True},
                                              binding={'down': False, 'runtime': 'rt-1', 'count': 0, 'names': [],
                                                       'digest': 'sha256:' + 'c' * 64})),
            ('reboot with consequence', self._value('dev.reboot', {'consequence': 'override'})),
            ('owner.exec', self._value('owner.exec', PROJECT_ADD)),
            ('wrong proposer run', self._value('dev.reboot', {}, proposer=self._proposer(run='run_not_recover'))),
            ('wrong proposer terminal', self._value('dev.reboot', {}, proposer=self._proposer(terminal='term_1'))),
            ('wrong proposer project', self._value('dev.reboot', {}, proposer=self._proposer(project='pod'))),
        ):
            with self.subTest(name), self.assertRaises(q.Refused):
                d.validate(val)

    def test_recover_confirm_enforces_15_minute_expiry_and_word_tap_freshness(self):
        val = self._value('dev.reboot', {})
        row = {
            'id': 'oq-' + '1' * 24, 'kind': 'decision', 'decision_origin': 'owner-card',
            'decision': val, 'decision_seal': st.digest(val),
            'options': ['Approve', 'Decline'], 'answer': 'Approve', 'answer_option': 0,
            'state': 'answered', 'epoch': 1, 'expires_in_s': d.CONFIRM_TAP_SECONDS,
            'created_at': 1000.0, 'answered_at': 1060.0,
            'card': {'status': 'sent', 'owner': 777, 'message_id': 42, 'sent_at': 1001.0, 'message_date': 1001},
            'answer_source': {'kind': 'telegram', 'update_id': 9, 'message_id': 42, 'date': 1060},
            'decision_receipt': {'owner': 777, 'chat': 777, 'message_id': 42, 'update_id': 9},
            'delivery': {},
        }
        state = {'mode': 'normal', 'epoch': 1}
        self.assertTrue(d.is_recover_confirm(row))
        self.assertIsNone(d.confirm_refusal(row, state, 1900.0))
        self.assertTrue(d.confirm_refusal(row, state, 1901.0).startswith('card_stale:'))
        wrong_exp = dict(row, expires_in_s=d.HOUR)
        self.assertTrue(d.confirm_refusal(wrong_exp, state, 1100.0).startswith('card_changed:'))



class AutoInstallOnCardTests(unittest.TestCase):
    def test_auto_install_on_is_confirm_card_and_away_mode_cannot_pick_it(self):
        import om_admin_capabilities as caps
        import om_admin_fam_dev as fam_dev
        import tempfile, pathlib

        cap = caps.get('dev.release.auto_install_on')
        self.assertEqual(cap.status, 'required')
        self.assertEqual(cap.validate({}, {}), {})
        with self.assertRaises(caps.Invalid):
            cap.validate({'extra': 1}, {})

        listed = d.confirm_row('dev.release.auto_install_on', {})
        self.assertIsNotNone(listed)
        expiry, effect = listed
        self.assertEqual(expiry, d.DAY)
        self.assertIn('Jan 11', effect)
        self.assertIn('installs off apply', effect)

        # Confirm card has kind='decision' and decision_origin='owner-card'; AFK auto-answer rejects it by construction.
        val = confirm_value('dev.release.auto_install_on', {})
        self.assertEqual(d.validate(val)['effect'], effect)
        row = {
            'id': 'oq-' + '2' * 24, 'revision': 'rev-1', 'content': 'Turn on automatic installs?',
            'kind': 'decision', 'decision_origin': 'owner-card',
            'decision': val, 'decision_seal': st.digest(val),
            'options': ['Approve', 'Decline'], 'recommend': 0,
            'afk': {'types': ['reversible', 'reversible'], 'excluded': []},
            'source': {'answer_run': 'run_111111111111', 'observed': {'handle': 'term_11111111-1111-1111-1111-111111111111'}},
            'thread': {'project': 'os'},
            'state': 'open', 'epoch': 1, 'expires_at': 1000.0 + d.DAY,
            'created_at': 1000.0, 'card': {'status': 'sent', 'owner': 777, 'message_id': 99},
        }
        now_after_delay = 1000.0 + q.POD_AFK_DELAY + 60.0
        self.assertFalse(q._afk_waiting(row, epoch=1, now=now_after_delay))
        self.assertIsNone(q.ordinary_afk_choice(row, epoch=1, now=now_after_delay))
        self.assertIsNone(q.pod_afk_card(row, epoch=1, now=now_after_delay))

        # Before Jan 11 China time: both planner and executor refuse and leave installs OFF.
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor/instance')
            store.init()
            with self.assertRaises(fam_dev.PlanError):
                fam_dev.plan_auto_install_on({}, {'store': store, 'now': st.INSTALLS_ON_EARLIEST - 1})
            with self.assertRaises(fam_dev.StepError):
                fam_dev.auto_install_on({'op': 'op-1', 'args': {}}, store=store, now=st.INSTALLS_ON_EARLIEST - 1)
            self.assertFalse(st.installs_on(store.state()))

            # A tap on a fresh confirm card is accepted, while a stale or changed confirm card is refused and leaves installs OFF.
            state = {'mode': 'normal', 'epoch': 1}
            approved = {
                'id': 'oq-' + '2' * 24, 'kind': 'decision', 'decision_origin': 'owner-card',
                'decision': val, 'decision_seal': st.digest(val),
                'options': ['Approve', 'Decline'], 'answer': 'Approve', 'answer_option': 0,
                'state': 'answered', 'epoch': 1, 'expires_in_s': d.DAY,
                'created_at': 1000.0, 'answered_at': 1060.0,
                'card': {'status': 'sent', 'owner': 777, 'message_id': 99, 'sent_at': 1001.0, 'message_date': 1001},
                'answer_source': {'kind': 'telegram', 'update_id': 9, 'message_id': 99, 'date': 1060},
                'decision_receipt': {'owner': 777, 'chat': 777, 'message_id': 99, 'update_id': 9},
                'delivery': {},
            }
            self.assertIsNone(d.confirm_refusal(approved, state, 1900.0))
            self.assertTrue(d.confirm_refusal(approved, state, 1961.0).startswith('card_stale:'))
            changed_val = dict(val, effect='Different effect text.')
            changed = dict(approved, decision=changed_val)
            self.assertTrue(d.confirm_refusal(changed, state, 1500.0).startswith('card_changed:'))
            self.assertTrue(d.confirm_refusal(dict(approved, expires_in_s=d.HOUR), state, 1500.0).startswith('card_changed:'))
            self.assertFalse(st.installs_on(store.state()))

            # From Jan 11 China time onward: planner passes and executor switches installs ON with by='owner-card'.
            planned = fam_dev.plan_auto_install_on({}, {'store': store, 'now': st.INSTALLS_ON_EARLIEST})
            self.assertEqual(planned, {'installs': 'on'})
            res = fam_dev.auto_install_on({'op': 'op-2', 'args': {}}, store=store, now=st.INSTALLS_ON_EARLIEST)
            self.assertEqual(res['native'], {'installs': 'on'})
            self.assertTrue(st.installs_on(store.state()))
            self.assertEqual(store.state()['installs']['by'], 'owner-card')

            # Stopped mode and foreign store both refuse and leave installs OFF.
            store.set_installs('off', by='root', reason='reset', now=st.INSTALLS_ON_EARLIEST)
            store.set_mode('stopped', by='owner', reason='test-stop')
            with self.assertRaises(fam_dev.PlanError):
                fam_dev.plan_auto_install_on({}, {'store': store, 'now': st.INSTALLS_ON_EARLIEST})
            with self.assertRaises(fam_dev.StepError):
                fam_dev.auto_install_on({'op': 'op-3', 'args': {}}, store=store, now=st.INSTALLS_ON_EARLIEST)
            self.assertFalse(st.installs_on(store.state()))
            store.set_mode('normal', by='owner', reason='test-resume')

            with patch.object(store, 'foreign', return_value=True):
                with self.assertRaises(fam_dev.PlanError):
                    fam_dev.plan_auto_install_on({}, {'store': store, 'now': st.INSTALLS_ON_EARLIEST})
                with self.assertRaises(fam_dev.StepError):
                    fam_dev.auto_install_on({'op': 'op-4', 'args': {}}, store=store, now=st.INSTALLS_ON_EARLIEST)
            self.assertFalse(st.installs_on(store.state()))

            # Non-finite now fails closed in planner; non-empty args rejected by confirm_row.
            for bad_now in (float('nan'), float('inf')):
                with self.assertRaises(fam_dev.PlanError):
                    fam_dev.plan_auto_install_on({}, {'store': store, 'now': bad_now})
            self.assertEqual(d.confirm_row('dev.release.auto_install_on', {'extra': 1}), (d.DAY, None))

            # Real Admin admission & effect_binding refuse non-card peer, DIRECTOR_DUTY, and stale/invalidated queued cards.
            import om_admin as adm
            import om_admin_callers as callers
            clock_now = [st.INSTALLS_ON_EARLIEST]
            policy = {'schema_version': 1, 'owner': {'login': 'j3w1', 'github_id': 4242}, 'routine_repair': []}
            with patch.object(adm, 'read_policy', return_value=policy):
                admin = adm.Admin(store, registered={'os': {'github': 'j3w1/os'}}, wall=lambda: clock_now[0])
            with self.assertRaises(callers.Refused):
                callers._scope(admin, cap, {}, {
                    'caller': {'role': 'director', 'target': {'project': 'os'}},
                    'authority': {'duty': callers.DIRECTOR_DUTY},
                })
            with self.assertRaises(adm.Refusal) as ctx:
                admin._admit(cap, {}, 'owner', {'kind': 'owner'}, 'ref-nocard', {})
            self.assertEqual(ctx.exception.code, 'confirm_card')

            store.update_state(lambda s: s.update(setup={'release': '4.0.0', 'by': 'owner-ssh'}, mode='normal'))
            epoch = store.state()['epoch']
            with self.assertRaises(adm.Refusal) as ctx:
                admin.effect_binding({'id': 'op-5', 'capability': cap.id, 'args': {}, 'state': 'planned',
                                      'initiator': {'kind': 'owner'}, 'epoch': epoch}, cap)
            self.assertEqual(ctx.exception.code, 'confirm_card')

            reqs = q.Requests(store, clock=lambda: clock_now[0])
            (root / 'admin' / 'owner-requests').mkdir(parents=True, exist_ok=True)
            card_row = dict(approved, epoch=epoch, created_at=clock_now[0] - 60.0, answered_at=clock_now[0])
            reqs._save(card_row)
            queued_op = {'id': 'op-6', 'capability': cap.id, 'args': {}, 'state': 'planned',
                         'initiator': {'kind': 'owner-card'}, 'epoch': epoch,
                         'source': {'id': card_row['id']}, 'steps': []}
            admin.effect_binding(queued_op, cap)
            # Stale queued card (past CONFIRM_TAP_SECONDS) is refused before effect starts.
            clock_now[0] += d.CONFIRM_TAP_SECONDS + 1.0
            with self.assertRaises(adm.Refusal) as ctx:
                admin.effect_binding(queued_op, cap)
            self.assertEqual(ctx.exception.code, 'card_stale')
            # Invalidated/refused queued card is refused before effect starts.
            clock_now[0] = st.INSTALLS_ON_EARLIEST
            reqs._save(dict(card_row, confirm_refused='withdrawn'))
            with self.assertRaises(adm.Refusal) as ctx:
                admin.effect_binding(queued_op, cap)
            self.assertEqual(ctx.exception.code, 'card_changed')

if __name__ == '__main__':
    unittest.main()
