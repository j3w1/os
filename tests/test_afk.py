"""Owner SSH and Telegram AFK controls without an automatic cutoff."""
from __future__ import annotations

import support  # noqa: F401
import datetime as dt
import io
import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import om_admin_store as st
import om_admin
import om_afk as afk
import om_owner_request_cli as cli
import om_owner_requests as oq
import test_owner_requests as owner_fixtures
import test_telegram_relay as relay_fixtures
from omctl import registry
from om_shared_fmt import CHINA


def china(hour, minute=0, *, day=18):
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=CHINA).timestamp()


class FakePeer:
    pid = 4242

    def check(self):
        pass


class FakeAdmin:
    def __init__(self, store, clock):
        self.store = store
        self.wall = clock
        self.registered = {}

    def state(self):
        return {'mode': 'normal', 'epoch': 1}


def request(op, **values):
    return {'v': 1, 'op': 'owner.afk.' + op, **values}


class AfkUnitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = st.Store(self.root / 'admin', self.root / 'instance')
        self.store.root.mkdir()
        self.now = china(0, 45)
        self.boot = '11111111-1111-4111-8111-111111111111'
        self.elapsed_override = None
        self.enterContext(mock.patch.object(st, 'boot_id', side_effect=lambda: self.boot))
        self.enterContext(mock.patch.object(st, 'boottime_ns', side_effect=lambda: int(
            (self.now - china(0) if self.elapsed_override is None else self.elapsed_override) * 1e9
        )))
        self.service = oq.Service(FakeAdmin(self.store, lambda: self.now), ingress_reader=lambda: [])
        self.peer = FakePeer()
        self.sender = {'handle': 'term_director', 'pane': 'tab:pane'}

    def read(self):
        return afk.transition(self.store, now=self.now)[0]

    def window(self):
        with self.store.lock():
            return afk.delegated_window_locked(self.store, clock=lambda: self.now)

    def _mock_run_current(self, run_id):
        """Patch self.service.native.orca to answer `orchestration run-current` for the calling handle."""
        def fake_orca(*words, **kwargs):
            if words[:2] == ('orchestration', 'run-current'):
                caller = words[words.index('--from') + 1]
                run = None if run_id is None else {'id': run_id, 'coordinator_handle': caller}
                return {'ok': True, 'result': {'run': run}}
            return {'ok': True, 'result': {}}
        return mock.patch.object(self.service.native, 'orca', side_effect=fake_orca)

    def test_delegated_window_only_exists_during_verified_afk(self):
        self.assertIsNone(self.window())
        afk.transition(self.store, now=self.now, source='switch', words='AFK')
        window = self.window()
        self.assertEqual(set(window), {'id', 'started_at', 'start_words'})
        self.assertEqual(dt.datetime.fromisoformat(window['started_at']).timestamp(), self.now)
        self.assertEqual(window['start_words'], 'AFK')
        self.now += 2
        self.assertEqual(self.window(), window)
        afk.transition(self.store, now=self.now, source='switch')
        self.assertIsNone(self.window())
        afk.transition(self.store, now=self.now, source='switch', words='AFK')
        self.assertNotEqual(self.window()['id'], window['id'])
        self.now = china(9)
        self.assertIsNotNone(self.window())

    def test_delegated_window_stays_active_over_a_reboot(self):
        afk.transition(self.store, now=self.now, source='switch', words='AFK')
        window = self.window()
        self.assertIsNotNone(window)
        self.boot = '22222222-2222-4222-8222-222222222222'
        self.elapsed_override = 10
        self.assertEqual(self.window(), window)

    def test_pod_delegation_requires_live_window_exact_card_and_unspent_recommendation(self):
        actor = {'handle': 'term_original', 'worktreePath': '/home/j3w1/worktrees/os/issue-1227'}
        lead = {'handle': 'term_lead', 'worktreePath': '/home/j3w1/worktrees/os/lead',
                'executionHostId': 'local'}
        self.service.admin.ready = lambda: True
        self.service.admin.registered = {'os'}
        self.service.native = mock.Mock()
        cards = self.service.requests

        def card(reference, binding, option='One more round', *, revision='1'):
            return cards.create(
                thread={'project': 'os', 'task': 'issue-1227', 'route': 'standalone'},
                source={'kind': 'orca', 'answer_run': 'run_job', 'observed': {'handle': 'term_original'}},
                reference=reference, question='How should review continue?',
                options=[option, 'Split and retry' if option == 'Park' else 'Park'],
                recommend=0, epoch=1, revision=revision, _pod_card=binding,
            )

        failures = ['j3w1--os/issue-1227#1']
        binding = {'objective': 'issue-1227', 'kind': 'review-cap', 'excluded': [], 'failed_reviews': failures}
        eligible = card('eligible', binding)
        replaced = card('replaced', binding)
        old = card('old', None)
        park = card('park', binding, 'Park')
        unbound_cap = card('unbound-cap', {'objective': 'issue-1227', 'kind': 'review-cap', 'excluded': []})
        scope_card = cards.create(
            thread={'project': 'os', 'task': 'issue-1227', 'route': 'standalone'},
            source={'kind': 'orca', 'answer_run': 'run_job', 'observed': {'handle': 'term_original'}},
            reference='scope-manual', question='Which scope should go through review?',
            options=['Keep the existing interface.', 'Leave this work with j3w1.'],
            recommend=0, epoch=1, _pod_card={'objective': 'issue-1227', 'kind': 'scope', 'excluded': []},
        )
        for non_delegable in (park, unbound_cap, scope_card):
            self.assertNotIn('pod_card', non_delegable)
        excluded = [card(flag, {**binding, 'excluded': [flag]})
                    for flag in sorted(oq.POD_AFK_EXCLUSIONS - {'data-integrity'})]
        data_integrity = card('data-integrity', {**binding, 'excluded': ['data-integrity']})
        req = {'v': 1, 'op': 'owner.afk.delegate', 'id': eligible['id'], 'sender': self.sender,
               'repository': 'j3w1/os', 'objective': 'issue-1227', 'kind': 'one-more-round',
               'failed_reviews': failures}
        who = {'kind': 'orca-question'}
        lead_record = {'role': 'lead', 'project': 'os', 'state': 'running',
                       'terminal': 'term_lead', 'run': 'run_lead'}
        self.now += oq.POD_AFK_DELAY
        with (mock.patch.object(oq, 'verify_sender', return_value=actor),
              self._mock_run_current('run_job'),
              mock.patch.object(self.store, 'foreign', return_value=False),
              mock.patch('om_hermes_broker.canonical_origin_repository', return_value=req['repository']),
              mock.patch('om_admin_callers._coordinator_process') as check_coord,
              mock.patch('om_admin_callers._verified_standing_caller') as check_standing,
              mock.patch('om_roles_thin.settled_standing_role', return_value=True)):
            with self.assertRaises(oq.Refused):
                self.service.internal(req, who, self.peer)
            afk.transition(self.store, now=self.now, source='switch', words='AFK')
            for bad in ({'id': 'oq-' + 'f' * 24}, {'id': old['id']},
                        *({'id': row['id']} for row in excluded),
                        {'id': park['id']}, {'id': unbound_cap['id']},
                        {'id': scope_card['id'], 'kind': 'scope', 'scope': 'Keep the existing interface.',
                         'failed_reviews': None},
                        {'objective': 'issue-999'}, {'failed_reviews': ['j3w1--os/issue-1227#99']},
                        {'repository': 'j3w1/other'}, {'kind': 'split'}):
                payload = {**req, **bad}
                if bad.get('failed_reviews') is None and 'failed_reviews' in bad:
                    payload.pop('failed_reviews', None)
                with self.subTest(bad=bad), self.assertRaises(oq.Refused):
                    self.service.internal(payload, who, self.peer)
            select = {'v': 1, 'op': 'owner.afk.select', 'id': eligible['id'], 'sender': self.sender,
                      'revision': eligible['revision'], 'window': self.window()['id']}
            with self.assertRaises(oq.Refused):
                self.service.internal(select, who, self.peer)
            verify_seat = mock.Mock()
            self.assertIsNone(cards.select_pod_afk(
                eligible['id'], revision=select['revision'], window_id=select['window'],
                selector=actor['handle'], epoch=1, check=verify_seat,
            ))
            verify_seat.assert_not_called()
            with self.assertRaises(oq.Refused):
                self.service.internal(req, who, self.peer)
            with (mock.patch.object(oq, 'verify_sender', return_value=lead),
                  self._mock_run_current('run_lead'),
                  mock.patch.object(oq, '_verified_role_record_locked',
                                    return_value=(lead_record, lead['worktreePath'], [lead_record]))):
                with mock.patch('om_roles_thin.settled_standing_role', return_value=False), \
                        self.assertRaises(oq.Refused):
                    self.service.internal(select, who, self.peer)
                with mock.patch('om_admin_callers._verified_standing_caller',
                                side_effect=oq.Refused('not standing provider')), \
                        self.assertRaises(oq.Refused):
                    self.service.internal(select, who, self.peer)
                for bad in ({'window': 'old-window'}, {'revision': 'other-revision'},
                            {'id': unbound_cap['id']}, {'id': scope_card['id']}):
                    with self.subTest(bad=bad), self.assertRaises(oq.Refused):
                        self.service.internal({**select, **bad}, who, self.peer)
                self.assertTrue(self.service.internal(select, who, self.peer)['ok'])
                check_standing.assert_called_with(
                    lead_record, peer_pid=self.peer.pid, pane=self.sender['pane'], checkpoint='afk_select',
                )
                self.assertTrue(self.service.internal({**select, 'id': replaced['id']}, who, self.peer)['ok'])
                # Selection is where a flag decides: each one refuses alone, and data-integrity admits another round.
                self.assertEqual(len(excluded), 6)
                for row in excluded:
                    with self.subTest(flag=row['reference']), self.assertRaises(oq.Refused):
                        self.service.internal({**select, 'id': row['id']}, who, self.peer)
                self.assertTrue(self.service.internal({**select, 'id': data_integrity['id']}, who, self.peer)['ok'])
            new_revision = card('replaced', binding, revision='2')
            for ident in (replaced['id'], new_revision['id']):
                with self.subTest(ident=ident), self.assertRaises(oq.Refused):
                    self.service.internal({**req, 'id': ident}, who, self.peer)
            afk.transition(self.store, now=self.now, source='switch')
            self.now += 2
            afk.transition(self.store, now=self.now, source='switch', words='AFK')
            with self.assertRaises(oq.Refused):
                self.service.internal(req, who, self.peer)
            with (mock.patch.object(oq, 'verify_sender', return_value=lead),
                  self._mock_run_current('run_lead'),
                  mock.patch.object(oq, '_verified_role_record_locked',
                                    return_value=(lead_record, lead['worktreePath'], [lead_record]))):
                self.assertTrue(self.service.internal({**select, 'window': self.window()['id']}, who, self.peer)['ok'])
            with mock.patch('om_admin_callers._coordinator_process',
                            side_effect=oq.Refused('not coordinator launch')), \
                    self.assertRaises(oq.Refused):
                self.service.internal(req, who, self.peer)
            with self._mock_run_current('run_other'), self.assertRaises(oq.Refused):
                self.service.internal(req, who, self.peer)
            result = self.service.internal(req, who, self.peer)
            check_coord.assert_called_with(actor, self.peer)
            self.assertEqual(result, {'ok': True, 'window': self.window()})
            saved_after_first = cards.get(eligible['id'])
            # Exact retry in the same active AFK window is idempotent without rewriting the record.
            self.now += 1
            self.assertEqual(self.service.internal(req, who, self.peer), result)
            self.assertEqual(cards.get(eligible['id']), saved_after_first)
            # Refused after the AFK window changes.
            afk.transition(self.store, now=self.now, source='switch')
            self.now += 2
            afk.transition(self.store, now=self.now, source='switch', words='AFK')
            with self.assertRaises(oq.Refused):
                self.service.internal(req, who, self.peer)
            # Refused after the card is closed/answered even within the same active window.
            closed = card('closed-after-claim', binding)
            self.now += oq.POD_AFK_DELAY
            closed_select = {'v': 1, 'op': 'owner.afk.select', 'id': closed['id'], 'sender': self.sender,
                             'revision': closed['revision'], 'window': self.window()['id']}
            with (mock.patch.object(oq, 'verify_sender', return_value=lead),
                  self._mock_run_current('run_lead'),
                  mock.patch.object(oq, '_verified_role_record_locked',
                                    return_value=(lead_record, lead['worktreePath'], [lead_record]))):
                self.assertTrue(self.service.internal(closed_select, who, self.peer)['ok'])
            closed_req = {**req, 'id': closed['id']}
            self.assertEqual(self.service.internal(closed_req, who, self.peer), {'ok': True, 'window': self.window()})
            cards.update(closed['id'], lambda r: r.update(state='closed'))
            with self.assertRaises(oq.Refused):
                self.service.internal(closed_req, who, self.peer)
        self.assertEqual(cards.get(eligible['id'])['afk_delegated_window'], result['window']['id'])

    def test_select_pod_afk_refusal_names_exact_condition_without_card_content(self):
        self.store.init()
        secret_question = 'UNIQUE-CARD-QUESTION-CONTENT-183'
        secret_option = 'One more round'
        secret_ref = 'unique-card-ref-183'
        lead = {'handle': 'term_lead', 'worktreePath': '/home/j3w1/worktrees/os/lead',
                'executionHostId': 'local'}
        director = {'handle': 'term_director', 'worktreePath': '/home/j3w1/worktrees/os/director',
                    'executionHostId': 'local'}
        lead_record = {'role': 'lead', 'project': 'os', 'state': 'running',
                       'terminal': 'term_lead', 'run': 'run_lead'}
        self.service.admin.ready = lambda: True
        self.service.admin.registered = {'os'}
        self.service.native = mock.Mock()
        cards = self.service.requests
        binding = {'objective': 'issue-183', 'kind': 'review-cap', 'excluded': [],
                   'failed_reviews': ['j3w1--os/issue-183#1']}

        def make_card(ref, *, pod_binding=binding, opener='term_original'):
            return cards.create(
                thread={'project': 'os', 'task': 'issue-183', 'route': 'standalone'},
                source={'kind': 'orca', 'answer_run': 'run_job', 'observed': {'handle': opener}},
                reference=ref, question=secret_question,
                options=[secret_option, 'Park'], recommend=0, epoch=1, revision='1',
                _pod_card=pod_binding,
            )

        eligible = make_card(secret_ref)
        ineligible = make_card('ineligible-183', pod_binding=None)
        own = make_card('own-183', opener='term_lead')
        touched = make_card('touched-183')
        with_question = make_card('question-183')
        other_selected = make_card('other-seat-183')
        self.now += oq.POD_AFK_DELAY
        afk.transition(self.store, now=self.now, source='switch', words='AFK')
        window = self.window()
        cards.claim_card(touched['id'])
        touched = cards.bind_card(touched['id'], nonce=touched['card']['nonce'], message_id=101,
                                  owner=owner_fixtures.OWNER, destination_verified=True)
        cards.card_followup(
            nonce=touched['card']['nonce'], message_id=101, owner=owner_fixtures.OWNER, action='q',
            source={'kind': 'telegram', 'update_id': 501, 'message_id': 101, 'date': int(self.now)},
        )
        cards.claim_card(with_question['id'])
        with_question = cards.bind_card(with_question['id'], nonce=with_question['card']['nonce'], message_id=102,
                                        owner=owner_fixtures.OWNER, destination_verified=True)
        cards.record_discussion(
            nonce=with_question['card']['nonce'], message_id=102, owner=owner_fixtures.OWNER, answer='Why?',
            source={'kind': 'telegram', 'update_id': 502, 'message_id': 202, 'date': int(self.now)},
        )
        self.assertIsNotNone(cards.select_pod_afk(
            other_selected['id'], revision='1', window_id=window['id'],
            selector=director['handle'], epoch=1, check=lambda _row: None,
        ))

        base = {'v': 1, 'op': 'owner.afk.select', 'id': eligible['id'], 'sender': self.sender,
                'revision': '1', 'window': window['id']}
        who = {'kind': 'orca-question'}
        cases = (
            ('missing_card', {**base, 'id': 'oq-' + 'f' * 24}, 'not found'),
            ('other_revision', {**base, 'revision': '2'}, 'revision'),
            ('not_eligible', {**base, 'id': ineligible['id']}, 'not eligible'),
            ('own_card', {**base, 'id': own['id']}, 'opened'),
            ('touched_card', {**base, 'id': touched['id']}, 'touched'),
            ('open_question', {**base, 'id': with_question['id']}, 'open question'),
            ('other_window', {**base, 'window': 'old-window'}, 'AFK window'),
            ('selected_by_other_seat', {**base, 'id': other_selected['id']}, 'Another seat'),
        )
        seen_messages = {}
        with (mock.patch.object(oq, 'verify_sender', return_value=lead),
              self._mock_run_current('run_lead'),
              mock.patch.object(oq, '_verified_role_record_locked',
                                return_value=(lead_record, lead['worktreePath'], [lead_record])),
              mock.patch.object(self.store, 'foreign', return_value=False),
              mock.patch('om_admin_callers._verified_standing_caller'),
              mock.patch('om_roles_thin.settled_standing_role', return_value=True)):
            for name, payload, expected in cases:
                with self.subTest(case=name):
                    with self.assertRaises(oq.Refused) as cm:
                        self.service.internal(payload, who, self.peer)
                    message = str(cm.exception)
                    self.assertIn(expected, message)
                    for leaked in (secret_question, secret_option, secret_ref, 'issue-183'):
                        self.assertNotIn(leaked, message)
                    seen_messages[name] = message
            # AFK switched off also names the off state distinctly.
            afk.transition(self.store, now=self.now + 1, source='switch')
            with self.subTest(case='afk_off'):
                with self.assertRaises(oq.Refused) as cm:
                    self.service.internal(base, who, self.peer)
                message = str(cm.exception)
                self.assertIn('off', message)
                for leaked in (secret_question, secret_option, secret_ref, 'issue-183'):
                    self.assertNotIn(leaked, message)
        # All 7 distinct conditions produce distinct refusal causes.
        distinct_groups = {
            seen_messages['missing_card'], seen_messages['other_revision'], seen_messages['not_eligible'],
            seen_messages['own_card'], seen_messages['touched_card'], seen_messages['other_window'],
            seen_messages['selected_by_other_seat'],
        }
        self.assertEqual(len(distinct_groups), 7)

    def test_afk_select_and_claim_refuse_standing_seat_on_wrong_run_with_reason_and_command(self):
        """#405 c2: a standing seat on another Run gets a refusal naming run_current_mismatch and run-use."""
        import om_roles_thin as rt

        self.store.init()
        self.service.admin.ready = lambda: True
        self.service.admin.registered = {'os'}
        self.service.native = mock.Mock()
        records = rt.RoleRecords(self.store)
        boot = '12345678-1234-4234-8234-123456789abc'
        session = '11111111-2222-4333-8444-555555555555'
        lead_route = rt.default_route('lead', 'os')
        dir_route = rt.default_route('director')
        lead_place = rt.placement('lead', 'os')
        dir_place = rt.placement('director')
        records.change('lead', 'os', lambda _row: None, create=dict(
            lead_place, schema=rt.SCHEMA, state='running', host='local', boot_id=boot,
            requested_route=lead_route, effective_route=lead_route, terminal='term_lead',
            incarnation='inc-lead', pane_key='tab1:leaf1', run='run_lead-standing', run_generation=2,
            orca_runtime='rt-1', provider_session=session, requested_provider_session=session,
            status_nonce='a' * 32, pending=None,
        ))
        records.change('director', None, lambda _row: None, create=dict(
            dir_place, schema=rt.SCHEMA, state='running', host='local', boot_id=boot,
            requested_route=dir_route, effective_route=dir_route, terminal='term_dir',
            incarnation='inc-dir', pane_key='tab2:leaf1', run='run_dir-standing', run_generation=2,
            orca_runtime='rt-1', provider_session=session, requested_provider_session=session,
            status_nonce='b' * 32, pending=None,
        ))
        lead_sender = {'handle': 'term_lead', 'incarnationId': 'inc-lead',
                       'worktreePath': lead_place['worktree'], 'executionHostId': 'local'}
        dir_sender = {'handle': 'term_dir', 'incarnationId': 'inc-dir',
                      'worktreePath': dir_place['worktree'], 'executionHostId': 'local'}
        select_req = {'v': 1, 'op': 'owner.afk.select', 'id': 'oq-' + 'a' * 24,
                      'sender': self.sender, 'revision': '1', 'window': 'win-1'}
        claim_req = {'v': 1, 'op': 'owner.afk.delegate', 'id': 'oq-' + 'a' * 24,
                     'sender': self.sender, 'repository': 'j3w1/os', 'objective': 'issue-405',
                     'kind': 'scope', 'scope': 'small'}
        who = {'kind': 'orca-question'}

        cases = (
            ('lead_on_other_run_select', select_req, lead_sender, 'run_obj-405',
             'run_lead-standing', 'Run run_obj-405'),
            ('director_on_other_run_select', select_req, dir_sender, 'run_obj-dir',
             'run_dir-standing', 'Run run_obj-dir'),
            ('lead_on_no_run_select', select_req, lead_sender, None,
             'run_lead-standing', 'no Run'),
            ('lead_on_other_run_claim', claim_req, lead_sender, 'run_obj-405',
             'run_lead-standing', 'Run run_obj-405'),
        )
        with (mock.patch.object(self.store, 'foreign', return_value=False),
              mock.patch('om_hermes_broker.canonical_origin_repository', return_value='j3w1/os')):
            for name, payload, sender, current_run, standing_run, held_text in cases:
                with (self.subTest(case=name),
                      mock.patch.object(oq, 'verify_sender', return_value=sender),
                      self._mock_run_current(current_run)):
                    with self.assertRaises(oq.Refused) as cm:
                        self.service.internal(payload, who, self.peer)
                    msg = str(cm.exception)
                    self.assertIn('run_current_mismatch', msg)
                    self.assertIn(held_text, msg)
                    self.assertIn(f'orca orchestration run-use --id {standing_run}', msg)

            # An unverified incarnation does not leak the standing Run command.
            wrong_inc = dict(lead_sender, incarnationId='inc-other')
            with (mock.patch.object(oq, 'verify_sender', return_value=wrong_inc),
                  self._mock_run_current('run_obj-405')):
                with self.assertRaises(oq.Refused) as cm:
                    self.service.internal(select_req, who, self.peer)
                msg = str(cm.exception)
                self.assertIn('requires a verified live standing lead or Director seat', msg)
                self.assertNotIn('run_lead-standing', msg)

            # Regression for a1.1: unread/outage or mismatched-holder run-current is not misclassified as no Run.
            for bad_name, bad_reply in (
                ('outage', {'ok': False, 'code': 'runtime_unavailable'}),
                ('mismatched_holder', {'ok': True, 'result': {'run': {
                    'id': 'run_lead-standing', 'coordinator_handle': 'term_other'}}}),
            ):
                self.service.native.orca.return_value = bad_reply
                with (self.subTest(bad_run_current=bad_name),
                      mock.patch.object(oq, 'verify_sender', return_value=lead_sender)):
                    with self.assertRaises(oq.Unavailable) as cm_u:
                        self.service.internal(claim_req, who, self.peer)
                    self.assertNotIn('run_current_mismatch', str(cm_u.exception))
                    with self.assertRaises(oq.Refused) as cm_r:
                        self.service.internal(select_req, who, self.peer)
                    self.assertIn('requires a verified lead or Director seat', str(cm_r.exception))
                    self.assertNotIn('run_current_mismatch', str(cm_r.exception))

    def test_afk_select_cli_validates_arguments_and_sends_request(self):
        sent = []

        def fake_send(parsed, req):
            sent.append(req)
            return {'ok': True, 'selection': {'id': req['id'], 'kind': 'scope'}}

        env = {'ORCA_TERMINAL_HANDLE': 'term_lead', 'ORCA_PANE_KEY': 'tab1:leaf1'}
        card_id = 'oq-' + 'a' * 24
        with (mock.patch.object(cli, 'send', side_effect=fake_send),
              mock.patch.dict(os.environ, env, clear=False)):
            out = io.StringIO()
            with mock.patch('sys.stdout', out):
                rc = cli.main(['afk', 'select', '--card', card_id, '--revision', '1', '--window', 'win-1'])
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue().strip(), f'Recorded the AFK selection for {card_id}.')
            self.assertEqual(sent[-1], {
                'v': 1, 'op': 'owner.afk.select', 'id': card_id,
                'revision': '1', 'window': 'win-1',
                'sender': {'handle': 'term_lead', 'pane': 'tab1:leaf1'},
            })
            for bad in (
                ['afk', 'select', '--card', card_id, '--revision', '1'],
                ['afk', 'select', '--card', 'bad-id', '--revision', '1', '--window', 'win-1'],
                ['afk', 'select', '--card', card_id, '--revision', '1', '--window', 'win-1', '--words', 'AFK'],
                ['afk', 'status', '--card', card_id],
                ['afk', 'on', '--words', 'AFK', '--window', 'win-1'],
                ['afk', 'off', '--revision', '1'],
            ):
                with self.subTest(bad=bad), mock.patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit) as cm:
                    cli.main(bad)
                self.assertEqual(cm.exception.code, 2)
        with mock.patch.object(cli, 'exchange', side_effect=OSError('broken pipe')):
            lost = cli.send(mock.Mock(command='afk', action='select'), {'op': 'owner.afk.select'})
        self.assertFalse(lost['ok'])
        self.assertIn('--card, --revision and --window', lost['message'])
        self.assertNotIn('tasks afk status', lost['message'])

    def test_scope_cards_and_unbound_review_cap_cards_stay_manual_and_legacy_replays(self):
        cards = self.service.requests

        for index, option in enumerate((
            'Keep the existing interface.',
            'Please keep the existing interface',
            'Keep the objective on ice.',
            'Continue the work tomorrow morning',
            'Keep the current patch and defer remaining work indefinitely.',
            'Please park until morning.',
        )):
            with self.subTest(scope_option=option):
                row = cards.create(
                    thread={'project': 'os', 'task': 'issue-1227', 'route': 'standalone'},
                    source={'kind': 'orca', 'answer_run': 'run_job', 'observed': {'handle': 'term_original'}},
                    reference=f'scope-manual-{index}', question='Which scope should go through review?',
                    options=[option, 'Leave this with j3w1.'], recommend=0, epoch=1,
                    _pod_card={'objective': 'issue-1227', 'kind': 'scope', 'excluded': []},
                )
                self.assertNotIn('pod_card', row)

        # a4.5: Replaying a pre-upgrade 5.0.547 review-cap card (stored without failed_reviews) succeeds
        # without a revision conflict while remaining ineligible for AFK delegation.
        legacy_binding = {'objective': 'issue-1227', 'kind': 'review-cap', 'excluded': [],
                          'index': 0, 'option': 'One more round', 'action': 'one-more-round'}
        legacy_row = cards.create(
            thread={'project': 'os', 'task': 'issue-1227', 'route': 'standalone'},
            source={'kind': 'orca', 'answer_run': 'run_job', 'observed': {'handle': 'term_original'}},
            reference='legacy-cap-replay', question='How should review continue?',
            options=['One more round', 'Park'], recommend=0, epoch=1,
        )
        legacy_digest = st.digest({'question': legacy_row['question'], 'options': legacy_row['options'],
                                   'recommend': 0, 'pod_card': legacy_binding})
        cards.update(legacy_row['id'], lambda r: r.update(pod_card=legacy_binding, content=legacy_digest))
        replayed = cards.create(
            thread={'project': 'os', 'task': 'issue-1227', 'route': 'standalone'},
            source={'kind': 'orca', 'answer_run': 'run_job', 'observed': {'handle': 'term_original'}},
            reference='legacy-cap-replay', question='How should review continue?',
            options=['One more round', 'Park'], recommend=0, epoch=1,
            _pod_card={'objective': 'issue-1227', 'kind': 'review-cap', 'excluded': []},
        )
        self.assertEqual(replayed['id'], legacy_row['id'])
        self.assertEqual(replayed['content'], legacy_digest)
        self.assertIsNone(oq.pod_afk_card(replayed, epoch=1, now=self.now + oq.POD_AFK_DELAY))

    def test_review_cap_binding_requires_exact_failed_reviews_through_selection_and_claim(self):
        actor = {'handle': 'term_original', 'worktreePath': '/home/j3w1/worktrees/os/issue-1227'}
        lead = {'handle': 'term_lead', 'worktreePath': '/home/j3w1/worktrees/os/lead',
                'executionHostId': 'local'}
        self.service.admin.ready = lambda: True
        self.service.admin.registered = {'os'}
        self.service.native = mock.Mock()
        cards = self.service.requests
        who = {'kind': 'orca-question'}
        lead_record = {'role': 'lead', 'project': 'os', 'state': 'running',
                       'terminal': 'term_lead', 'run': 'run_lead'}

        unbound = cards.create(
            thread={'project': 'os', 'task': 'issue-1227', 'route': 'standalone'},
            source={'kind': 'orca', 'answer_run': 'run_job', 'observed': {'handle': 'term_original'}},
            reference='cap-no-failures', question='How to continue?',
            options=['One more round', 'Park'], recommend=0, epoch=1,
            _pod_card={'objective': 'issue-1227', 'kind': 'review-cap', 'excluded': []},
        )
        self.assertNotIn('pod_card', unbound)

        bound = cards.create(
            thread={'project': 'os', 'task': 'issue-1227', 'route': 'standalone'},
            source={'kind': 'orca', 'answer_run': 'run_job', 'observed': {'handle': 'term_original'}},
            reference='cap-bound', question='How to continue?',
            options=['One more round', 'Park'], recommend=0, epoch=1,
            _pod_card={'objective': 'issue-1227', 'kind': 'review-cap', 'excluded': [],
                       'failed_reviews': ['j3w1--os/issue-1227#1', 'j3w1--os/issue-1227#2']},
        )
        self.assertEqual(bound['pod_card']['failed_reviews'],
                         ['j3w1--os/issue-1227#1', 'j3w1--os/issue-1227#2'])
        self.now += oq.POD_AFK_DELAY
        afk.transition(self.store, now=self.now, source='switch', words='AFK')
        select = {'v': 1, 'op': 'owner.afk.select', 'id': bound['id'], 'sender': self.sender,
                  'revision': bound['revision'], 'window': self.window()['id']}
        with (mock.patch.object(oq, 'verify_sender', return_value=lead),
              self._mock_run_current('run_lead'),
              mock.patch.object(self.store, 'foreign', return_value=False),
              mock.patch.object(oq, '_verified_role_record_locked',
                                return_value=(lead_record, lead['worktreePath'], [lead_record])),
              mock.patch('om_admin_callers._verified_standing_caller'),
              mock.patch('om_roles_thin.settled_standing_role', return_value=True)):
            self.assertTrue(self.service.internal(select, who, self.peer)['ok'])
        claim = {'v': 1, 'op': 'owner.afk.delegate', 'id': bound['id'], 'sender': self.sender,
                 'repository': 'j3w1/os', 'objective': 'issue-1227', 'kind': 'one-more-round',
                 'failed_reviews': ['j3w1--os/issue-1227#1', 'j3w1--os/issue-1227#2']}
        with (mock.patch.object(oq, 'verify_sender', return_value=actor),
              self._mock_run_current('run_job'),
              mock.patch.object(self.store, 'foreign', return_value=False),
              mock.patch('om_hermes_broker.canonical_origin_repository', return_value=claim['repository']),
              mock.patch('om_admin_callers._coordinator_process')):
            for bad in ({'failed_reviews': ['j3w1--os/issue-1227#3']},
                        {'failed_reviews': []}):
                with self.subTest(bad=bad), self.assertRaises(oq.Refused):
                    self.service.internal({**claim, **bad}, who, self.peer)
            with self.assertRaises(oq.Refused):
                self.service.internal({k: v for k, v in claim.items() if k != 'failed_reviews'}, who, self.peer)
            self.assertEqual(self.service.internal(claim, who, self.peer), {'ok': True, 'window': self.window()})

    def test_claim_ending_afk_mid_save_preserves_card_eligibility_for_next_window(self):
        cards = self.service.requests
        row = cards.create(
            thread={'project': 'os', 'task': 'issue-1227', 'route': 'standalone'},
            source={'kind': 'orca', 'answer_run': 'run_job', 'observed': {'handle': 'term_original'}},
            reference='cutoff-claim', question='How should review continue?',
            options=['One more round', 'Park'], recommend=0, epoch=1,
            _pod_card={'objective': 'issue-1227', 'kind': 'review-cap', 'excluded': [],
                       'failed_reviews': ['j3w1--os/issue-1227#1']},
        )
        self.now = china(8, 59)
        afk.transition(self.store, now=self.now, source='switch', words='AFK')
        window = self.window()
        self.assertIsNotNone(cards.select_pod_afk(
            row['id'], revision=row['revision'], window_id=window['id'], selector='term_lead',
            epoch=1, check=lambda card: None,
        ))
        orig_save = cards._save
        ended = False

        def save_ending_afk(record):
            nonlocal ended
            result = orig_save(record)
            if not ended and record.get('afk_delegated_window') is not None:
                ended = True
                self.now += 1
                stored = st.read_json(afk.afk_path(self.store), strict=True)
                stored.update(ended_at=self.now, end_reason='switch', switch_at=self.now)
                st.write_atomic(afk.afk_path(self.store), st.canonical(stored) + b'\n')
            return result

        with mock.patch.object(cards, '_save', side_effect=save_ending_afk):
            self.assertIsNone(cards.claim_pod_afk(
                row['id'], project='os', run='run_job', claimant='term_original',
                objective='issue-1227', action='one-more-round', scope=None,
                failed_reviews=['j3w1--os/issue-1227#1'], epoch=1, check=lambda: None,
            ))
        self.assertIsNone(cards.get(row['id']).get('afk_delegated_window'))
        self.assertIsNone(cards.get(row['id']).get('afk_claim'))
        self.now = china(23, 0)
        afk.transition(self.store, now=self.now, source='switch', words='AFK again')
        next_window = self.window()
        self.assertIsNotNone(cards.select_pod_afk(
            row['id'], revision=row['revision'], window_id=next_window['id'], selector='term_lead',
            epoch=1, check=lambda card: None,
        ))

    def test_claim_retry_succeeds_after_run_holder_handoff_in_same_window(self):
        actor_1 = {'handle': 'term_original', 'worktreePath': '/home/j3w1/worktrees/os/issue-1227'}
        actor_2 = {'handle': 'term_replacement', 'worktreePath': '/home/j3w1/worktrees/os/issue-1227'}
        lead = {'handle': 'term_lead', 'worktreePath': '/home/j3w1/worktrees/os/lead',
                'executionHostId': 'local'}
        self.service.admin.ready = lambda: True
        self.service.admin.registered = {'os'}
        self.service.native = mock.Mock()
        cards = self.service.requests
        who = {'kind': 'orca-question'}
        lead_record = {'role': 'lead', 'project': 'os', 'state': 'running',
                       'terminal': 'term_lead', 'run': 'run_lead'}
        row = cards.create(
            thread={'project': 'os', 'task': 'issue-1227', 'route': 'standalone'},
            source={'kind': 'orca', 'answer_run': 'run_job', 'observed': {'handle': 'term_original'}},
            reference='handoff-retry', question='How should review continue?',
            options=['One more round', 'Park'], recommend=0, epoch=1,
            _pod_card={'objective': 'issue-1227', 'kind': 'review-cap', 'excluded': [],
                       'failed_reviews': ['j3w1--os/issue-1227#1']},
        )
        self.now += oq.POD_AFK_DELAY
        afk.transition(self.store, now=self.now, source='switch', words='AFK')
        select = {'v': 1, 'op': 'owner.afk.select', 'id': row['id'], 'sender': self.sender,
                  'revision': row['revision'], 'window': self.window()['id']}
        with (mock.patch.object(oq, 'verify_sender', return_value=lead),
              self._mock_run_current('run_lead'),
              mock.patch.object(self.store, 'foreign', return_value=False),
              mock.patch.object(oq, '_verified_role_record_locked',
                                return_value=(lead_record, lead['worktreePath'], [lead_record])),
              mock.patch('om_admin_callers._verified_standing_caller'),
              mock.patch('om_roles_thin.settled_standing_role', return_value=True)):
            self.assertTrue(self.service.internal(select, who, self.peer)['ok'])
        claim = {'v': 1, 'op': 'owner.afk.delegate', 'id': row['id'], 'sender': self.sender,
                 'repository': 'j3w1/os', 'objective': 'issue-1227', 'kind': 'one-more-round',
                 'failed_reviews': ['j3w1--os/issue-1227#1']}
        with (self._mock_run_current('run_job'),
              mock.patch.object(self.store, 'foreign', return_value=False),
              mock.patch('om_hermes_broker.canonical_origin_repository', return_value=claim['repository']),
              mock.patch('om_admin_callers._coordinator_process')):
            with mock.patch.object(oq, 'verify_sender', return_value=actor_1):
                first = self.service.internal(claim, who, self.peer)
            saved_after_first = cards.get(row['id'])
            # Replacement coordinator holding the same Run retries and gets the identical result without rewrite.
            self.now += 1
            with mock.patch.object(oq, 'verify_sender', return_value=actor_2):
                second = self.service.internal(claim, who, self.peer)
            self.assertEqual(second, first)
            self.assertEqual(cards.get(row['id']), saved_after_first)
            # The selecting seat itself is still refused as claimant.
            with (mock.patch.object(oq, 'verify_sender', return_value=lead),
                  mock.patch.object(oq, '_verified_role_record_locked',
                                    return_value=(lead_record, lead['worktreePath'], [lead_record])),
                  mock.patch('om_admin_callers._verified_standing_caller'),
                  mock.patch('om_roles_thin.settled_standing_role', return_value=True),
                  self.assertRaises(oq.Refused)):
                self.service.internal(claim, who, self.peer)

    def test_no_0900_cutoff_and_stays_on_across_days(self):
        self.assertFalse(hasattr(afk, 'next_backstop_china'))
        afk.transition(self.store, now=self.now, source='switch', words='AFK mode')
        self.assertEqual(afk.afk_path(self.store).stat().st_mode & 0o777, 0o600)
        window = self.window()
        for later in (china(8, 59), china(9), china(9, 10), china(18), china(12, day=22)):
            self.now = later
            state = self.read()
            self.assertTrue(state['active'])
            self.assertNotIn('expires_at', state)
            self.assertEqual(self.window(), window)
        afk.transition(self.store, now=self.now, source='switch')
        ended = self.read()
        self.assertFalse(ended['active'])
        self.assertEqual(ended['end_reason'], 'switch')
        self.assertEqual(ended['ended_at'], china(12, day=22))

    def test_unclear_state_is_off(self):
        self.assertFalse(self.read()['active'])
        for malformed in ('{broken json', '{"v":1,"started_at":1}', '{"v":1,"started_at":1e99}'):
            with self.subTest(malformed=malformed):
                afk.afk_path(self.store).write_text(malformed)
                self.assertTrue(self.read()['unclear'])
                self.assertFalse(self.read()['active'])
        afk.transition(self.store, now=self.now, source='switch', words='AFK')
        self.now -= 120
        self.assertFalse(self.read()['active'])
        self.assertTrue(self.read()['unclear'])

    def test_ended_interval_stays_off_after_wall_clock_rollback(self):
        self.now = china(8, 50)
        afk.transition(self.store, now=self.now, source='switch', words='AFK')
        self.now = china(9)
        afk.transition(self.store, now=self.now, source='switch')
        raw = afk.afk_path(self.store).read_bytes()
        self.assertFalse(self.read()['active'])
        self.now -= 1
        self.assertFalse(self.read()['active'])
        self.assertEqual(afk.afk_path(self.store).read_bytes(), raw)

    def test_reboot_keeps_active_interval_on(self):
        afk.transition(self.store, now=self.now, source='switch', words='AFK')
        window = self.window()
        self.boot = '22222222-2222-4222-8222-222222222222'
        self.elapsed_override = 10
        state = self.read()
        self.assertTrue(state['active'])
        self.assertFalse(state['unclear'])
        self.assertEqual(self.window(), window)

    def test_start_rejects_unreliable_clock_and_writes_one_true_start_time(self):
        for bad_clock in (0, -5, 253402214400):
            with self.subTest(bad_clock=bad_clock), self.assertRaisesRegex(ValueError, 'clock'):
                afk.transition(self.store, now=bad_clock, source='switch', words='AFK mode')
        with mock.patch.object(st, 'boottime_ns', side_effect=OSError('no clock')), \
                self.assertRaisesRegex(ValueError, 'boot clock'):
            afk.transition(self.store, now=self.now, source='switch', words='AFK mode')
        self.assertFalse(afk.afk_path(self.store).exists())
        samples = [self.now + 3]

        def clock_once():
            return samples.pop(0)

        state, sampled = afk.transition(self.store, now=clock_once, source='switch', words='AFK mode')
        self.assertTrue(state['active'])
        self.assertEqual(state['started_at'], self.now + 3)
        self.assertEqual(sampled, self.now + 3)
        self.assertEqual(samples, [])

    def test_pre_upgrade_active_record_continues_and_legacy_backstop_stays_readable(self):
        # Active v1 record written before the upgrade (even with old words like "going to sleep") stays active.
        pre_active = {'v': 1, 'boot_id': self.boot, 'started_at': china(1), 'started_ticks': 3600 * 10**9,
                      'source': 'telegram', 'words': 'going to sleep', 'telegram': [10, int(china(1))]}
        st.write_atomic(afk.afk_path(self.store), st.canonical(pre_active) + b'\n')
        self.now = china(10)
        window = self.window()
        self.assertTrue(self.read()['active'])
        self.assertIsNotNone(window)
        self.now = china(15, day=21)
        self.boot = '22222222-2222-4222-8222-222222222222'
        self.elapsed_override = 12
        self.assertTrue(self.read()['active'])
        self.assertEqual(self.window(), window)
        # Old records that already ended with backstop_0900 or restart stay readable and never count as unreadable.
        for reason in ('backstop_0900', 'restart'):
            with self.subTest(reason=reason):
                old_ended = {**pre_active, 'ended_at': china(9), 'end_reason': reason}
                st.write_atomic(afk.afk_path(self.store), st.canonical(old_ended) + b'\n')
                state = self.read()
                self.assertFalse(state['active'])
                self.assertFalse(state['unclear'])
                self.assertEqual(state['end_reason'], reason)
                with self.store.lock():
                    self.assertIsNone(afk.unreadable_key_locked(self.store, clock=lambda: self.now))

    def test_start_words_reject_credentials(self):
        with self.assertRaises(ValueError):
            afk.transition(self.store, now=self.now, source='switch', words='ghp_' + 'a' * 36)

    def test_broker_checks_actor_before_toggle(self):
        seat = {'kind': 'orca-question'}
        owner = {'kind': 'owner-question-view'}
        self.assertFalse(self.service.internal(request('status', sender=self.sender), seat, self.peer)['afk']['active'])
        with self.assertRaisesRegex(oq.Refused, 'owner SSH session'):
            self.service.internal(request('start', words='AFK', sender=self.sender), seat, self.peer)
        with self.assertRaises(oq.Refused):
            self.service.internal(request('start', words='AFK'), owner)
        with self.assertRaises(ValueError):
            self.service.internal(request('start', words='AFK', source='telegram'), owner, self.peer)
        with self.assertRaises(oq.Refused):
            self.service.internal(request('observe', update_id=55, at=self.now, tap=False),
                                  {'kind': 'relay'}, self.peer)

    def test_verified_telegram_activity_uses_the_same_switch_and_is_idempotent(self):
        relay = {'kind': 'relay'}
        start = request('observe', update_id=51, at=self.now, words='AFK mode')
        self.assertTrue(self.service.internal(start, relay, self.peer)['afk']['active'])
        self.assertTrue(self.service.internal(start, relay, self.peer)['afk']['active'])
        self.now += 1
        old_activity = request('observe', update_id=52, at=self.now)
        self.assertTrue(self.service.internal(old_activity, relay, self.peer)['afk']['active'])
        end = request('observe', update_id=53, at=self.now, words='AFK off')
        self.assertFalse(self.service.internal(end, relay, self.peer)['afk']['active'])
        self.assertFalse(self.service.internal(start, relay, self.peer)['afk']['active'])

    def test_queued_telegram_update_cannot_change_a_newer_ssh_switch(self):
        old = self.now
        self.now += 1.5
        afk.transition(self.store, now=self.now, source='switch', words='AFK')
        relay = {'kind': 'relay'}
        self.assertTrue(self.service.internal(request('observe', update_id=81, at=old, words="I'm back"),
                                              relay, self.peer)['afk']['active'])

    def test_command_flags_do_not_change_which_action_runs(self):
        spec = next(spec for spec in registry.REGISTRY if spec.path == ('tasks', 'afk'))
        self.assertFalse(registry.operation(spec, ['--json'])['mutates'])
        start = registry.operation(spec, ['--words', 'good night', '--json', 'on'])
        self.assertTrue(start['mutates'])
        self.assertIn('--words <text>', start['options'])

    def test_browser_read_peer_cannot_toggle(self):
        from om_work.board import OWNER_ANSWER_CGROUPS

        for cgroup in sorted(OWNER_ANSWER_CGROUPS):
            facts = {'uids': [1000] * 4, 'no_new_privileges': 1, 'cgroup': cgroup}
            with mock.patch('om_peer.proc_facts', return_value=facts):
                self.peer.initial = oq.caller_facts(22, 1000, owner_uid=1000)
            self.peer.uid = 1000
            who = self.peer.initial['who']
            self.assertTrue(self.service.internal(request('status'), who, self.peer)['ok'])
            with self.assertRaises(oq.Refused):
                self.service.internal(request('start', words='AFK'), who, self.peer)

    def test_owner_toggle_requires_a_proved_remote_session(self):
        who = {'kind': 'owner-question-view'}
        self.peer.uid = 1000
        self.peer.initial = {'cgroup': '/user.slice/user-1000.slice/session-7.scope'}
        completed = mock.Mock(returncode=0, stdout='Service=sshd\nRemote=yes\nState=active\nUser=1000\n')
        original = om_admin.owner_ssh_session
        with mock.patch('om_admin.owner_ssh_session', side_effect=lambda group, uid, **kwargs: original(
                group, uid, run=lambda *args, **kw: completed, **kwargs)):
            result = self.service.internal(request('start', words='AFK'), who, self.peer)
            self.assertEqual(result['afk']['source'], 'switch')
            completed.stdout = completed.stdout.replace('Remote=yes', 'Remote=no')
            with self.assertRaises(oq.Refused):
                self.service.internal(request('end'), who, self.peer)

    def test_ssh_session_closing_during_lock_wait_refuses_the_write(self):
        self.peer.uid = 1000
        self.peer.initial = {'cgroup': '/user.slice/user-1000.slice/session-7.scope'}
        completed = mock.Mock(returncode=0, stdout='Service=sshd\nRemote=yes\nState=active\nUser=1000\n')
        original = om_admin.owner_ssh_session
        lock = self.store.lock

        @contextmanager
        def delayed():
            completed.stdout = completed.stdout.replace('State=active', 'State=closing')
            with lock():
                yield

        with mock.patch.object(self.store, 'lock', side_effect=delayed), \
                mock.patch('om_admin.owner_ssh_session', side_effect=lambda group, uid, **kwargs: original(
                    group, uid, run=lambda *args, **kw: completed, **kwargs)):
            with self.assertRaises(oq.Refused):
                self.service.internal(request('start', words='AFK'), {'kind': 'owner-question-view'}, self.peer)
        self.assertFalse(self.read()['active'])

    def test_owner_cli_start_status_and_end(self):
        owner = {'kind': 'owner-question-view'}
        self.peer.uid = 1000
        self.peer.initial = {'cgroup': '/user.slice/user-1000.slice/session-7.scope'}
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch('om_admin.owner_ssh_session') as verify, \
                mock.patch.object(cli, 'exchange', side_effect=lambda _sock, req, **_: self.service.internal(
                    req, owner, self.peer)), mock.patch('sys.stdout', new_callable=io.StringIO) as stdout:
            self.assertEqual(cli.main(['afk', 'on', '--words', 'AFK mode']), 0)
            self.assertIn('on since 00:45 via switch · AFK mode', stdout.getvalue())
            self.assertNotIn('09:00', stdout.getvalue())
            self.now = china(6)
            self.assertEqual(cli.main(['afk', 'off']), 0)
            self.assertEqual(self.read()['end_reason'], 'switch')
        self.assertEqual(verify.call_count, 4)

    def test_switch_samples_time_after_owner_verification(self):
        self.peer.uid = 1000
        self.peer.initial = {'cgroup': '/user.slice/user-1000.slice/session-7.scope'}
        verified_at = self.now + 2

        def verify(*args, **kwargs):
            self.now = verified_at

        with mock.patch('om_admin.owner_ssh_session', side_effect=verify):
            result = self.service.internal(request('start', words='AFK'),
                                           {'kind': 'owner-question-view'}, self.peer)
        self.assertEqual(result['afk']['started_at'], self.now)
        self.assertEqual(result['now'], self.now)


class AfkCardTests(unittest.TestCase):
    """#1292 slice 1: typed options decide what AFK may answer, for ordinary and Pod cards."""

    card = owner_fixtures.RequestCase.card
    answer = owner_fixtures.RequestCase.answer

    def setUp(self):
        owner_fixtures.RequestCase.setUp(self)
        self.admin.state = lambda: {'mode': 'normal', 'epoch': 1}
        self.enterContext(mock.patch.object(st, 'boot_id', return_value='11111111-1111-4111-8111-111111111111'))
        self.enterContext(mock.patch.object(st, 'boottime_ns', side_effect=lambda: int(self.now * 1e9)))
        self.enterContext(mock.patch.object(self.store, 'foreign', return_value=False))

    def ask(self, reference, options, types, *, recommend=0, excluded=(), pod=None, **kw):
        terms = None if types is None else {'types': list(types), 'excluded': list(excluded)}
        return self.requests.create(
            thread=dict(owner_fixtures.THREAD, project='fixture', route='standalone'),
            source={'kind': 'orca', 'supplied': owner_fixtures.ATTRIBUTION, 'observed': owner_fixtures.SENDER,
                    'answer_run': 'run_asker'},
            reference=reference, question='Which way should this go?', options=options, recommend=recommend,
            epoch=1, _afk=terms, _pod_card=pod, **kw)

    def start(self):
        afk.transition(self.store, now=self.now, source='switch', words='AFK')

    def pod(self, *, kind='review-cap', excluded=()):
        return {'objective': 'issue-1', 'kind': kind, 'excluded': list(excluded),
                **({'failed_reviews': ['j3w1--fixture/issue-1#1']} if kind == 'review-cap' else {})}

    def pod_kind(self, row):
        card = oq.pod_afk_card(self.requests.get(row['id']), epoch=1, now=self.now)
        return card and (card['kind'], card['option'])

    def test_ordinary_cards_get_the_recommended_progress_option_only(self):
        cases = (
            ('progress', ('progress', 'hold'), 0, (), 'First'),
            ('second', ('hold', 'progress'), 1, (), 'Second'),
            *((stop + '-falls-back', (stop, 'progress'), 0, (), 'Second') for stop in ('park', 'drop', 'hold', 'stop')),
            *((stop + '-waits', (stop, 'hold'), 0, (), None) for stop in ('park', 'drop', 'hold', 'stop')),
            ('owner-only', ('owner', 'progress'), 0, (), None),
            ('untyped', None, 0, (), None),
            *((flag, ('progress', 'progress'), 0, (flag,), None) for flag in sorted(oq.POD_AFK_EXCLUSIONS)),
        )
        rows = {name: self.ask(name, ['First', 'Second'], types, recommend=recommend, excluded=excluded)
                for name, types, recommend, excluded, _ in cases}
        self.start()
        for name, *_ in cases:
            self.assertIsNone(self.requests.apply_afk(rows[name]['id'], epoch=1), name)  # the delay has not passed
        self.now += oq.POD_AFK_DELAY
        for name, *_, expected in cases:
            with self.subTest(name=name):
                child = self.requests.apply_afk(rows[name]['id'], epoch=1)
                parent = self.requests.get(rows[name]['id'])
                self.assertEqual(child and child['answer'], expected)
                self.assertEqual((parent.get('afk_answer') or {}).get('option'), expected)
                self.assertEqual((parent['state'], parent['answer'], parent['answer_source']), ('open', None, None))

    def test_no_ordinary_answer_without_an_active_window_or_for_a_pod_card(self):
        row = self.ask('no-window', ['Go', 'Wait'], ('progress', 'hold'))
        unbound = self.ask('unbound-pod', ['One more round', 'Park'], ('progress', 'park'),
                           pod={'objective': 'issue-1', 'kind': 'review-cap', 'excluded': []})
        self.now += oq.POD_AFK_DELAY
        self.assertIsNone(self.requests.apply_afk(row['id'], epoch=1))
        self.start()
        self.assertIsNone(self.requests.apply_afk(unbound['id'], epoch=1))
        self.assertIsNone(self.requests.apply_afk(row['id'], epoch=2))
        self.assertIsNotNone(self.requests.apply_afk(row['id'], epoch=1))

    def test_the_asking_run_gets_a_delegated_answer_and_a_later_tap_still_wins(self):
        row = self.card(self.ask('deliver', ['Go', 'Wait'], ('progress', 'hold')))
        self.start()
        self.now += oq.POD_AFK_DELAY
        child = self.requests.apply_afk(row['id'], epoch=1)
        self.assertEqual(self.requests.apply_afk(row['id'], epoch=1), None)          # applied once
        self.assertTrue(oq.delivery_due(child, self.now))
        done = self.service.deliver(child['id'])
        self.assertEqual(done['state'], 'delivered')
        body = self.native.bodies[child['delivery']['retry_id']]
        self.assertIn('Delegated (AFK) answer for ' + row['id'], body)
        self.assertIn('Go', body)
        self.assertIn("not j3w1's words", body)
        self.assertIn('If an answer from j3w1 to this card already reached you, follow that instead', body)
        self.assertNotIn('verified Telegram update', body)
        for record in (done, self.requests.get(row['id'])):
            self.assertFalse(oq.verified_answer_evidence(record))
        self.assertNotIn(row['id'], [item['id'] for item in oq.needs_you(self.requests.rows(), now=self.now)])
        tapped = self.answer(self.requests.get(row['id']), option=1)
        self.assertEqual((tapped['state'], tapped['answer']), ('answered', 'Wait'))
        self.assertEqual(self.service.deliver(row['id'])['state'], 'delivered')
        self.assertIn('replaces the Delegated (AFK) answer: Go', self.native.bodies[row['delivery']['retry_id']])

    def test_a_tap_equal_to_the_delivered_afk_answer_settles_the_card_silently(self):
        """The asking agent already works with that answer, or has moved on, so nothing is sent again (#1334)."""
        from om_work.status import _owner_answer_delivery

        ordinary, child = self.applied('same-ordinary')
        self.assertEqual(self.service.deliver(child['id'])['state'], 'delivered')
        pod = self.card(self.ask('same-pod', ['One more round', 'Park'], ('progress', 'park'), pod=self.pod()))
        self.now += oq.POD_AFK_DELAY
        claim = oq.pod_afk_card(self.requests.get(pod['id']), epoch=1, now=self.now)
        self.requests.update(pod['id'], lambda item: item.update(
            afk_claim={'card': claim, 'window': 'w'}, afk_claimed_at=self.now, afk_recorded_at=self.now))
        sent = dict(self.native.bodies)
        for row, option in ((ordinary, 'Go'), (pod, 'One more round')):
            with self.subTest(option=option):
                self.now += 60
                tapped = self.answer(self.requests.get(row['id']), option=0)
                self.assertEqual((tapped['state'], tapped['answer'], tapped['delivery']['final']), ('delivered', option, True))
                self.assertTrue(oq.verified_answer_evidence(tapped))               # the record says j3w1 chose it himself
                self.assertIs(type(tapped['answer_source']['update_id']), int)
                self.assertIsNone(tapped['delivery']['receipt'])                   # and claims no delivery
                self.assertFalse(oq.delivery_due(tapped, self.now + 3600))
                self.assertEqual(self.service.deliver(row['id']), tapped)
                self.assertEqual(self.listed(row), (False, False))
                self.assertEqual(_owner_answer_delivery(tapped, tapped['answered_at'], self.now), 'delivered')
        self.assertEqual(self.native.bodies, sent)

    def test_only_an_equal_tap_on_a_delivered_afk_answer_is_silent(self):
        def tap(reference, option=0, *, deliver=True, then=None):
            row, child = self.applied(reference)
            if deliver:
                self.assertEqual(self.service.deliver(child['id'])['state'], 'delivered')
            if then:
                self.now += 60
                self.touch(self.requests.get(row['id']), then, 900)
                self.now += oq.POD_AFK_DELAY + 1
            return self.answer(self.requests.get(row['id']), option=option)

        self.assertEqual(tap('different', 1)['state'], 'answered')
        self.assertEqual(tap('undelivered', deliver=False)['state'], 'answered')     # the agent never got it
        self.assertEqual(tap('asked-since', then='typed')['state'], 'answered')      # j3w1 reopened the choice
        self.assertEqual(tap('replied-just-now', then='button')['state'], 'answered') # before its delivery pass
        never = self.card(self.ask('no-afk', ['Go', 'Wait'], ('progress', 'hold')))
        self.assertEqual(self.answer(self.requests.get(never['id']), option=0)['state'], 'answered')

    def listed(self, row):
        """Whether the needs-you list and the board each show this card."""
        from om_work.status import _live_owner_card

        rows = self.requests.rows()
        return (row['id'] in [item['id'] for item in oq.needs_you(rows, now=self.now)],
                _live_owner_card(self.requests.get(row['id']), 1, self.now, oq.afk_delivered(rows)) is not None)

    def applied(self, reference):
        row = self.card(self.ask(reference, ['Go', 'Wait'], ('progress', 'hold')))
        self.start()
        self.now += oq.POD_AFK_DELAY
        return row, self.requests.apply_afk(row['id'], epoch=1)

    def test_a_hand_written_review_decision_is_never_answered_as_an_ordinary_card(self):
        self.start()
        for number, option in enumerate(('One more round', 'Split and retry', 'Fix this one point and ship')):
            row = self.card(self.ask('hand-written-' + str(number), [option, 'Park'], ('progress', 'park')))
            self.now += oq.POD_AFK_DELAY
            self.assertIsNone(oq.ordinary_afk_choice(row, epoch=1, now=self.now), option)
            self.assertTrue(oq.afk_needs_reask(row, epoch=1, now=self.now), option)
            self.requests.apply_afk(row['id'], epoch=1)
            self.assertNotIn('afk_answer', self.requests.get(row['id']))
        for reference, types, excluded in (('own-choice', ('owner', 'park'), []), ('protected', ('progress', 'park'), ['waiver'])):
            row = self.card(self.ask(reference, ['One more round', 'Park'], types, excluded=excluded))
            self.now += oq.POD_AFK_DELAY
            self.assertIsNone(oq.ordinary_afk_choice(row, epoch=1, now=self.now), reference)      # only j3w1 decides it,
            self.assertFalse(oq.afk_needs_reask(row, epoch=1, now=self.now), reference)           # so nobody asks again
        other = self.card(self.ask('other', ['Split the file', 'Park'], ('progress', 'park')))
        self.now += oq.POD_AFK_DELAY
        self.assertEqual(oq.ordinary_afk_choice(other, epoch=1, now=self.now), 0)

    def test_a_card_stays_listed_until_the_asker_has_the_delegated_answer(self):
        row, child = self.applied('pending')
        self.assertEqual(self.listed(row), (True, True))                              # recorded, not delivered
        self.assertEqual(self.service.deliver(child['id'])['state'], 'delivered')
        self.assertEqual(self.listed(row), (False, False))

    def test_a_refused_delegated_delivery_keeps_the_card_listed(self):
        row, child = self.applied('refused')
        with mock.patch.object(oq, 'verify_sender', side_effect=oq.SenderChanged('replaced')):
            done = self.service.deliver(child['id'])
        self.assertEqual((done['state'], done['delivery']['final']), ('unknown', True))
        self.assertEqual(self.listed(row), (True, True))

    def test_a_tap_during_the_last_run_check_stops_the_delegated_mail(self):
        row, child = self.applied('late-tap')
        self.requests.update(child['id'], lambda current: current['delivery'].update(prior_failed_mails=[{'to': 'run:x'}]))
        checks = []

        def confirm(*_args):
            checks.append(1)
            if len(checks) == 2:
                self.answer(self.requests.get(row['id']), option=1)

        with mock.patch.object(self.service, '_confirm_live_run_binding', side_effect=confirm), \
                mock.patch.object(self.service, '_verify_run_pane_and_generation'):
            done = self.service.deliver(child['id'])
        self.assertEqual((len(checks), done['state']), (2, 'superseded'))
        self.assertIn('settled before the Delegated answer', done['delivery']['detail'])
        self.assertNotIn(child['delivery']['retry_id'], self.native.bodies)

    def test_a_crash_before_the_card_is_marked_is_repaired_after_afk_ends(self):
        row = self.card(self.ask('crash', ['Go', 'Wait'], ('progress', 'hold')))
        self.start()
        self.now += oq.POD_AFK_DELAY
        save = self.requests._save

        def lost(record):
            if record['id'] == row['id']:
                raise OSError('disk full')
            return save(record)

        with mock.patch.object(self.requests, '_save', side_effect=lost), self.assertRaises(OSError):
            self.requests.apply_afk(row['id'], epoch=1)
        afk.transition(self.store, now=self.now, source='switch')
        [child] = [item for item in self.requests.rows() if item.get('followup_of') == row['id']]
        self.assertEqual(self.service.deliver(child['id'])['state'], 'delivered')
        self.assertEqual(self.requests.get(row['id'])['afk_answer']['option'], 'Go')

    def test_a_crashed_answer_is_not_sent_twice_when_a_new_window_starts(self):
        row = self.card(self.ask('crash-window', ['Go', 'Wait'], ('progress', 'hold')))
        self.start()
        self.now += oq.POD_AFK_DELAY
        save = self.requests._save

        def lost(record):
            if record['id'] == row['id']:
                raise OSError('disk full')
            return save(record)

        with mock.patch.object(self.requests, '_save', side_effect=lost), self.assertRaises(OSError):
            self.requests.apply_afk(row['id'], epoch=1)
        afk.transition(self.store, now=self.now, source='switch')
        self.now += 5
        self.start()
        self.now += 5
        again = self.requests.apply_afk(row['id'], epoch=1)
        self.assertEqual([item['id'] for item in self.requests.rows() if item.get('followup_of') == row['id']],
                         [again['id']])
        self.assertEqual(self.service.deliver(again['id'])['state'], 'delivered')

    def test_a_dropped_answer_is_never_shown_on_the_card_again(self):
        row, child = self.applied('dropped-once')
        self.touch(row, 'tap', 200)
        with mock.patch.object(afk, 'delegated_window_locked', return_value=None):    # the AFK state was unreadable once
            self.assertEqual(self.service.deliver(child['id'])['state'], 'superseded')
        self.now += oq.POD_AFK_DELAY
        self.requests.apply_afk(row['id'], epoch=1)
        self.assertNotIn('afk_answer', self.requests.get(row['id']))
        self.assertEqual(self.listed(row), (True, True))

    def test_asking_again_with_types_leaves_an_untyped_card_unchanged(self):
        for name, pod, options, types in (
                ('plain', None, ['Go', 'Wait'], ('progress', 'hold')),
                ('scope', self.pod(kind='scope'), ['Keep it.', 'Wait'], ('progress', 'hold')),
                ('cap', self.pod(), ['One more round', 'Park'], ('progress', 'park'))):
            with self.subTest(name=name):
                old = self.card(self.ask(name, options, None))
                stored = self.requests._path(old['id']).read_bytes()
                self.now += 60
                self.assertEqual(self.ask(name, options, types, pod=pod), old)
                self.assertEqual(self.requests._path(old['id']).read_bytes(), stored)
                self.assertEqual((old['state'], 'afk' in old, 'pod_card' in old), ('open', False, False))
                typed = self.ask(name, options, types, pod=pod, revision='2')         # the way to type it
                self.assertEqual(typed['afk']['types'], list(types))
                self.assertEqual(self.requests.get(old['id'])['state'], 'superseded')

    def test_a_typed_card_is_read_back_without_its_types(self):
        typed = self.ask('typed', ['Go', 'Wait'], ('progress', 'hold'))
        self.assertEqual(self.ask('typed', ['Go', 'Wait'], None), typed)
        self.assertEqual(self.ask('typed', ['Go', 'Wait'], ('progress', 'hold')), typed)
        for options, types in ((['Go', 'Wait'], ('owner', 'hold')), (['Go', 'Stop'], ('progress', 'stop'))):
            with self.subTest(options=options, types=types), self.assertRaises(oq.Refused):
                self.ask('typed', options, types)                                     # a change needs a revision

    def test_a_question_or_tap_from_j3w1_restarts_the_delay(self):
        def source(update, message):
            return {'kind': 'telegram', 'update_id': update, 'message_id': message, 'date': int(self.now)}

        def follow(row, update, message, **kw):
            self.requests.card_followup(nonce=row['card']['nonce'], message_id=10, owner=owner_fixtures.OWNER,
                                        source=source(update, message), **kw)

        def typed(row):
            self.requests.record_discussion(nonce=row['card']['nonce'], message_id=10, owner=owner_fixtures.OWNER,
                                            answer='Why this one?', source=source(230, 23))

        def button(row):
            follow(row, 240, 10, action='q')
            follow(row, 241, 24, answer='Why this one?')

        def back(row):
            follow(row, 250, 10, action='q')
            follow(row, 251, 10, action='b')

        self.start()
        for name, act in (('typed', typed), ('button', button), ('back', back),
                          ('unfinished', lambda row: follow(row, 260, 10, action='q'))):
            with self.subTest(name=name):
                row = self.card(self.ask('delay-' + name, ['Go', 'Wait'], ('progress', 'hold')))
                self.now += oq.POD_AFK_DELAY - 60
                act(row)
                self.now += oq.POD_AFK_DELAY - 1                                      # the card is old enough, the tap is not
                self.assertIsNone(self.requests.apply_afk(row['id'], epoch=1))
                self.now += oq.POD_AFK_DELAY
                if name in ('typed', 'button'):                                       # the asker has not got the question
                    self.assertIsNone(self.requests.apply_afk(row['id'], epoch=1))
                    children = [item for item in self.requests.rows() if item.get('followup_of') == row['id']]
                    self.service.deliver((children or [row])[0]['id'])                # a button reply has no record yet
                    self.now += oq.AFK_QUESTION_DELAY - 1
                    self.assertIsNone(self.requests.apply_afk(row['id'], epoch=1))    # the asker has it, but not that long
                    self.now += 1
                self.assertIsNotNone(self.requests.apply_afk(row['id'], epoch=1))
                self.requests._path(row['id']).unlink()                               # message 10 is one card at a time

    def touch(self, row, how, update):
        """j3w1's question, tap or Other options on a sent card; returns the question's courier record, if any."""
        def source(message):
            return {'kind': 'telegram', 'update_id': update + message, 'message_id': message, 'date': int(self.now)}

        fixed = {'nonce': row['card']['nonce'], 'message_id': 10, 'owner': owner_fixtures.OWNER}
        if how == 'typed':
            return self.requests.record_discussion(answer='Why this one?', source=source(23), **fixed)
        if how == 'options':
            self.requests.record_other_options_tap(source=source(10), **fixed)
            return None
        self.requests.card_followup(source=source(10), action='q', **fixed)
        if how == 'back':
            self.requests.card_followup(source=dict(source(10), update_id=update + 11), action='b', **fixed)
        if how == 'button':
            self.requests.card_followup(source=source(24), answer='Why this one?', **fixed)
            return row                                                                # its courier step sends the question
        return None

    def test_a_question_or_tap_stops_a_recorded_delegated_answer_before_its_mail(self):
        for number, (how, during) in enumerate((('typed', False), ('typed', True), ('button', False), ('tap', False),
                                                ('tap', True), ('back', False))):
            with self.subTest(how=how, during=during):
                row, child = self.applied('held-' + str(number))
                rid, asked = child['delivery']['retry_id'], []
                detail = oq.answer_run_detail

                def ask_first(*args, **kw):                                           # after the first check, before the send
                    asked.append(self.touch(row, how, 1000 * number + 200))
                    return detail(*args, **kw)

                if during:
                    with mock.patch.object(oq, 'answer_run_detail', side_effect=ask_first):
                        held = self.service.deliver(child['id'])
                else:
                    asked.append(self.touch(row, how, 1000 * number + 200))
                    held = self.service.deliver(child['id'])
                self.assertEqual((held['state'], held['delivery'].get('attempted_at')), ('answered', None))
                if asked[0]:
                    self.service.deliver(asked[0]['id'])
                self.assertEqual(self.listed(row), (True, True))
                self.service.deliver(child['id'])
                self.assertNotIn(rid, self.native.bodies)                             # the asker only just has the question
                self.now += oq.AFK_QUESTION_DELAY if asked[0] or how == 'button' else oq.POD_AFK_DELAY
                self.assertEqual(self.service.deliver(child['id'])['state'], 'delivered')
                self.assertIn(rid, self.native.bodies)
                self.assertEqual(self.listed(row), (False, False))
                self.requests._path(row['id']).unlink()                               # message 10 is one card at a time

    def test_a_held_delegated_answer_is_dropped_when_afk_ends_and_a_new_window_may_answer(self):
        for number, how in enumerate(('typed', 'tap')):
            with self.subTest(how=how):
                row, child = self.applied('dropped-' + how)
                question = self.touch(row, how, 1000 * number + 200)
                self.service.deliver(child['id'])
                if question:
                    self.service.deliver(question['id'])
                afk.transition(self.store, now=self.now, source='switch')
                self.now += oq.AFK_QUESTION_DELAY
                self.assertEqual(self.service.deliver(child['id'])['state'], 'superseded')
                self.assertNotIn(child['delivery']['retry_id'], self.native.bodies)
                self.assertNotIn('afk_answer', self.requests.get(row['id']))
                self.assertEqual(self.listed(row), (True, True))
                self.start()
                later = self.requests.apply_afk(row['id'], epoch=1)
                self.assertNotEqual(later['id'], child['id'])
                self.assertEqual(self.service.deliver(later['id'])['state'], 'delivered')
                afk.transition(self.store, now=self.now, source='switch')
                self.requests._path(row['id']).unlink()

    def test_other_options_holds_and_then_drops_a_recorded_delegated_answer(self):
        row, child = self.applied('other-options')
        self.touch(row, 'options', 200)
        self.now += oq.POD_AFK_DELAY
        self.assertEqual(self.service.deliver(child['id'])['state'], 'answered')      # the asker still owes the options
        self.requests.update(row['id'], lambda item: (item.update(options=[*item['options'], 'New']),
                                                      item['card']['other_options'].pop('pending')))
        self.assertEqual(self.service.deliver(child['id'])['state'], 'superseded')
        self.assertNotIn(child['delivery']['retry_id'], self.native.bodies)

    def test_a_typed_question_stops_a_pod_card_at_both_steps(self):
        row = self.card(self.ask('pod-question', ['One more round', 'Park'], ('progress', 'park'), pod=self.pod()))
        self.start()
        self.now += oq.POD_AFK_DELAY
        window = afk.delegated_window_locked(self.store, clock=lambda: self.now)

        def select():
            return self.requests.select_pod_afk(row['id'], revision=row['revision'], window_id=window['id'],
                                                selector='term_lead', epoch=1, check=lambda _card: None)

        def claim():
            return self.requests.claim_pod_afk(
                row['id'], project='fixture', run='run_asker', claimant='term_asker', objective='issue-1',
                action='one-more-round', scope=None, failed_reviews=self.pod()['failed_reviews'], epoch=1,
                check=lambda: None)

        def question(update):
            return self.requests.record_discussion(
                nonce=row['card']['nonce'], message_id=10, owner=owner_fixtures.OWNER, answer='Why?',
                source={'kind': 'telegram', 'update_id': update, 'message_id': update, 'date': int(self.now)})

        self.assertIsNotNone(select())
        child = question(230)
        self.assertIsNone(claim())
        self.assertIsNone(select())
        self.service.deliver(child['id'])
        self.assertIsNone(claim())                                                    # delivered, but only just
        self.now += oq.AFK_QUESTION_DELAY
        self.assertIsNotNone(claim())
        question(231)
        self.assertIsNotNone(claim())                                                 # an exact retry of a recorded claim

    def test_a_question_after_the_delegated_answer_lists_the_card_again(self):
        row, child = self.applied('reopened')
        self.service.deliver(child['id'])
        self.assertEqual(self.listed(row), (False, False))
        self.now += 60
        self.requests.record_discussion(
            nonce=row['card']['nonce'], message_id=10, owner=owner_fixtures.OWNER, answer='Why this one?',
            source={'kind': 'telegram', 'update_id': 210, 'message_id': 21, 'date': int(self.now)})
        self.assertEqual(self.listed(row), (True, True))

    def test_a_pod_card_shows_the_answer_its_asker_recorded(self):
        from om_telegram_relay import Relay

        row = self.card(self.ask('claimed-text', ['One more round', 'Park'], ('progress', 'park'), pod=self.pod()))
        self.assertIn('Needs you', Relay._owner_text(row))
        plain = oq.card_view(row)
        self.now += oq.POD_AFK_DELAY
        row['afk_claim'] = {'card': oq.pod_afk_card(row, epoch=1, now=self.now), 'window': 'sha256:' + 'a' * 64}
        text = Relay._owner_text(row)
        self.assertIn('Answered by AFK', text.splitlines()[0])
        self.assertIn('<b>Delegated (AFK)</b> One more round · tap a button to change it.', text)
        self.assertNotEqual(oq.card_view(row), plain)                                 # so the relay edits the card

    def test_the_card_shows_the_delegated_answer_and_each_later_view_is_distinct(self):
        from om_telegram_relay import Relay

        row = self.card(self.ask('card-text', ['Go & ship', 'Wait'], ('progress', 'hold')))
        plain = oq.card_view(row)
        self.start()
        self.now += oq.POD_AFK_DELAY
        self.requests.apply_afk(row['id'], epoch=1)
        row = self.requests.get(row['id'])
        self.assertIn('<b>Delegated (AFK)</b> Go &amp; ship', Relay._owner_text(row))
        self.assertIn('Answered by AFK', Relay._owner_text(row).splitlines()[0])
        self.assertNotIn('Needs you', Relay._owner_text(row))
        for card in ({'followup': {'action': 'q', 'tap': {'update_id': 7}, 'state': 'delivered',
                                   'answer': 'Why?', 'answer_source': {'update_id': 8}}}, {'other_options': {'pending': {'tap': 7}}}):
            asked = dict(row, card=dict(row['card'], **card))
            self.assertIn('Needs you', Relay._owner_text(asked).splitlines()[0])     # j3w1 asked something afterwards
        self.assertTrue(Relay._owner_buttons(row))
        applied = oq.card_view(row)
        self.assertNotEqual(applied, plain)                                           # so the relay edits the card
        row['card']['followup'] = {'tap': {'update_id': 7}, 'state': 'waiting'}
        self.assertNotEqual(oq.card_view(row)[:2], applied[:2])                        # the relay's edit key uses two items

    def test_a_tap_before_delivery_drops_the_delegated_answer(self):
        row = self.card(self.ask('tap-first', ['Go', 'Wait'], ('progress', 'hold')))
        self.start()
        self.now += oq.POD_AFK_DELAY
        child = self.requests.apply_afk(row['id'], epoch=1)
        self.answer(self.requests.get(row['id']), option=1)
        self.assertEqual(self.service.deliver(child['id'])['state'], 'superseded')
        self.assertNotIn(child['delivery']['retry_id'], self.native.bodies)

    def summary(self):
        with self.store.lock():
            window = afk.ended_window_locked(self.store, clock=lambda: self.now)
            return window and oq.afk_summary(self.requests._rows(), window, epoch=1, now=self.now)

    def line(self, text, title):
        """The two lines the summary gives one card."""
        lines = text.splitlines()
        index = next(i for i, line in enumerate(lines) if title in line)
        return ' '.join(lines[index:index + 2])

    def test_the_summary_says_what_was_applied_undone_and_left_waiting(self):
        def ask(title, types=('progress', 'hold'), **kw):
            row = self.ask(title.replace(' ', '-').lower(), ['Go & ship', 'Wait'], types, **kw)
            return self.requests.update(row['id'], lambda item: item.update(question=title))

        kept, undone, same, closed = (self.card(ask(name), mid) for mid, name in enumerate(
            ('Kept card', 'Undone card', 'Same card', 'Closed card'), 20))
        ask('Money card', excluded=('money',))
        ask('Untyped card', None)
        ask('Owner card', ('owner', 'progress'))
        noted = ask('Noted card', ('hold', 'park'))
        self.start()
        self.now += oq.POD_AFK_DELAY
        for row in (kept, undone, same, closed):
            child = self.requests.apply_afk(row['id'], epoch=1)
            if row is not kept:
                self.service.deliver(child['id'])
        self.requests.note_afk_wait(noted['id'], 'The asking Run is stopped.')
        self.assertIsNone(self.summary())                                    # AFK is still on
        self.answer(self.requests.get(undone['id']), option=1, mid=21)
        self.answer(self.requests.get(same['id']), option=0, mid=22)
        self.requests.retire(closed['id'], 'closed')
        ask('Late card')
        afk.transition(self.store, now=self.now, source='switch')
        text = self.summary()
        for title, words in (
                ('Kept card', 'AFK chose an answer, but the asking agent has not confirmed it.'),     # not sent yet
                ('Undone card', 'Undone: you answered Wait.'), ('Same card', 'You chose the same yourself.'),
                ('Closed card', 'a tap no longer changes it'), ('Money card', 'It is protected (money).'),
                ('Untyped card', 'had no AFK types'), ('Owner card', 'without you'),
                ('Noted card', 'The asking Run is stopped.'), ('Late card', 'just before AFK mode ended')):
            with self.subTest(title=title):
                self.assertIn(words, self.line(text, title))
        self.assertIn('Applied for you (3)', text)
        self.assertIn('Waiting for you (6)', text)
        self.assertIn('ended by your words', text)
        self.assertNotIn('Undo: tap', self.line(text, 'Closed card'))
        # The undo it promises is real: the old card still takes a tap, and the asker is told to follow it.
        tapped = self.answer(self.requests.get(kept['id']), option=1, mid=20)
        self.assertEqual((tapped['state'], tapped['answer']), ('answered', 'Wait'))
        self.assertEqual(self.service.deliver(kept['id'])['state'], 'delivered')
        self.assertIn('replaces the Delegated (AFK) answer: Go & ship', self.native.bodies[kept['delivery']['retry_id']])
        self.assertIn('Undone: you answered Wait.', self.line(self.summary(), 'Kept card'))

    def test_the_summary_never_calls_a_held_answer_applied(self):
        row, child = self.applied('held-summary')
        self.touch(row, 'tap', 200)
        self.assertEqual(self.service.deliver(child['id'])['state'], 'answered')
        self.now += oq.POD_AFK_DELAY                                                  # the hold is over, the retry is not due yet
        afk.transition(self.store, now=self.now, source='switch')
        for settled in (False, True):                                                 # before and after the courier drops it
            with self.subTest(settled=settled):
                if settled:
                    self.assertEqual(self.service.deliver(child['id'])['state'], 'superseded')
                text = self.summary()
                self.assertIn('Applied for you (0)', text)
                self.assertIn('You asked or tapped something', self.line(text, 'Which way'))

    def test_a_restart_during_afk_stays_on_and_gives_one_summary_when_ended(self):
        row, child = self.applied('before-restart')
        self.service.deliver(child['id'])
        restarted = self.now + 600
        self.now += 900
        with (mock.patch.object(st, 'boot_id', return_value='22222222-2222-4222-8222-222222222222'),
              mock.patch.object(st, 'boottime_ns', side_effect=lambda: int((self.now - restarted) * 1e9))):
            self.assertIsNone(self.summary())
            state, now = afk.transition(self.store, now=self.now)
            self.assertTrue(state['active'])
            line = afk.format_status_line(state, now)
            self.assertTrue(line.startswith('AFK mode: on since '))
            self.assertNotIn('09:00', line)
            after_row = self.card(self.ask('after-restart', ['Go', 'Wait'], ('progress', 'hold')))
            self.now += oq.POD_AFK_DELAY
            after_child = self.requests.apply_afk(after_row['id'], epoch=1)
            self.assertIsNotNone(after_child)
            self.service.deliver(after_child['id'])
            afk.transition(self.store, now=self.now, source='switch')
            text = self.summary()
            self.assertIn('ended by your words', text)
            self.assertIn('Applied for you (2)', text)
            self.assertIn('Undo: tap another option', self.line(text, 'Which way'))
            state, now = afk.transition(self.store, now=self.now)
            self.assertFalse(state['active'])
            self.assertEqual(afk.format_status_line(state, now), 'AFK mode: off')
            self.now += 86400
            self.assertIsNone(self.summary())
            self.start()                                                              # AFK can be turned on again
            self.assertTrue(afk.transition(self.store, now=self.now)[0]['active'])

    def test_the_summary_passes_the_wording_check_with_j3w1s_own_words(self):
        row, child = self.applied('own-words')
        self.service.deliver(child['id'])
        self.requests.answer(answer='Wait, do #1304 first and\nask the CE lead ' + 'x' * 200, nonce=row['card']['nonce'],
                             message_id=10, owner=owner_fixtures.OWNER, chat=owner_fixtures.OWNER,
                             source={'kind': 'telegram', 'update_id': 300, 'message_id': 11, 'date': int(self.now)})
        afk.transition(self.store, now=self.now, source='switch')
        text = self.summary()
        from om_telegram_relay import Relay
        Relay._check_notice_wording(text)
        self.assertIn('Undone: you answered Wait, do issue 1304 first and ask the OS lead x', self.line(text, 'Which way'))
        self.assertLess(len(self.line(text, 'Which way')), 260)

    def test_an_answer_that_was_never_sent_is_not_applied(self):
        for how in ('closed', 'expired', 'revision'):
            with self.subTest(how=how):
                kw = {'expires_in_s': 3600} if how == 'expired' else {}
                row = self.card(self.ask('unsent-' + how, ['Go', 'Wait'], ('progress', 'hold'), **kw))
                self.start()
                self.now += oq.POD_AFK_DELAY
                child = self.requests.apply_afk(row['id'], epoch=1)
                if how == 'closed':
                    self.requests.retire(row['id'], 'closed')
                elif how == 'expired':
                    self.now += 3600
                    self.requests.expire()
                else:
                    self.ask('unsent-' + how, ['Go', 'Wait'], ('progress', 'hold'), revision='2')
                self.assertEqual(self.service.deliver(child['id'])['state'], 'superseded')
                self.assertEqual(self.native.bodies, {})
                self.now += 1
                afk.transition(self.store, now=self.now, source='switch')
                text = self.summary()
                self.assertIn('Applied for you (0)', text)
                self.assertIn('Waiting for you (' + str(int(how != 'closed')) + ')', text)
                self.assertEqual('has not confirmed it. It has expired.' in text, how == 'expired')
                self.now += 60
                for item in self.requests.rows():                                     # the next case starts without cards
                    if item['state'] == 'open':
                        self.requests.retire(item['id'], 'closed')

    def test_an_answer_that_failed_waits_and_an_unproved_one_is_applied(self):
        failed = {'state': 'failed', 'code': 'run_not_found', 'message': 'Run not found'}
        for how, applied in (('refused', 0), ('failed', 0), ('unproved', 1)):
            with self.subTest(how=how):
                row, child = self.applied('mail-' + how)
                with (mock.patch.object(oq, 'verify_sender', side_effect=oq.SenderChanged('replaced')) if how == 'refused'
                      else mock.patch('om_admin_fam_pod.send_to_run', return_value=failed) if how == 'failed'
                      else mock.patch.object(self.native, 'stage', 'queued')):
                    self.assertEqual(self.service.deliver(child['id'])['state'], 'unknown')
                afk.transition(self.store, now=self.now, source='switch')
                text = self.summary()
                self.assertIn('Applied for you (' + str(applied) + ')', text)
                self.assertIn('Waiting for you (' + str(1 - applied) + ')', text)
                self.assertIn('the asking agent has not confirmed it' if not applied else
                              'The asking agent has not confirmed it yet.', self.line(text, 'Which way'))
                self.requests._path(row['id']).unlink()
                self.now += 60

    def test_a_card_applied_on_an_earlier_night_is_not_said_to_expire_unanswered(self):
        row = self.card(self.ask('claimed-expiring', ['One more round', 'Park'], ('progress', 'park'), pod=self.pod(),
                                 expires_in_s=7200))
        self.start()
        self.now += oq.POD_AFK_DELAY
        with self.store.lock():
            window = afk.delegated_window_locked(self.store, clock=lambda: self.now)
        card = oq.pod_afk_card(self.requests.get(row['id']), epoch=1, now=self.now)
        self.requests.update(row['id'], lambda item: item.update(
            afk_delegated_window=window['id'], afk_claim={'card': card, 'window': window['id']}))
        afk.transition(self.store, now=self.now, source='switch')
        self.now += 60
        self.start()
        self.now += 7200
        afk.transition(self.store, now=self.now, source='switch')
        before = self.summary()
        self.requests.expire()
        self.assertEqual(self.summary(), before)
        self.assertIn('AFK chose an answer, but OS could not confirm that Pod recorded it. It has expired.', self.line(before, 'Which way'))

    def test_a_card_that_expired_during_afk_is_listed_before_and_after_the_expiry_is_saved(self):
        self.ask('expiring', ['Go', 'Wait'], ('hold', 'hold'), expires_in_s=3600)
        self.start()
        self.now += 3700
        afk.transition(self.store, now=self.now, source='switch')
        before = self.summary()
        self.requests.expire()
        self.assertEqual(self.summary(), before)
        self.assertIn('No option on it may be applied without you. It has expired.', self.line(before, 'Which way'))
        self.now += 10
        self.ask('after-afk', ['Go', 'Wait'], ('progress', 'hold'))                   # asked after AFK: not part of that night
        self.assertIn('Waiting for you (1)', self.summary())

    def test_a_reason_that_repeats_the_next_night_is_still_given(self):
        row = self.card(self.ask('two-nights', ['One more round', 'Park'], ('progress', 'park'), pod=self.pod()))
        for night in (1, 2):
            with self.subTest(night=night):
                self.start()
                self.now += oq.POD_AFK_DELAY
                self.requests.note_afk_wait(row['id'], 'The asking Run is stopped.')
                noted = self.requests.get(row['id'])['afk_wait']
                self.now += 60
                self.requests.note_afk_wait(row['id'], 'The asking Run is stopped.')
                self.assertEqual(self.requests.get(row['id'])['afk_wait'], noted)     # once per window
                afk.transition(self.store, now=self.now, source='switch')
                self.assertIn('The asking Run is stopped.', self.line(self.summary(), 'Which way'))
                self.now += 60

    def test_coming_back_after_a_restart_ends_afk_and_keeps_the_summary(self):
        for source in ('switch', 'telegram'):
            with self.subTest(source=source):
                afk.afk_path(self.store).unlink(missing_ok=True)
                self.start()
                self.now += 1200
                booted = self.now - 100
                with (mock.patch.object(st, 'boot_id', return_value='22222222-2222-4222-8222-222222222222'),
                      mock.patch.object(st, 'boottime_ns', side_effect=lambda: int((self.now - booted) * 1e9))):
                    self.assertTrue(afk.transition(self.store, now=self.now)[0]['active'])
                    self.assertIsNone(self.summary())
                    back = {'event': (500, int(self.now)), 'words': "I'm back"} if source == 'telegram' else {}
                    state, now = afk.transition(self.store, now=self.now, source=source, **back)
                    self.assertFalse(state['active'])
                    before = self.summary()
                    self.assertIn('ended by your words', before)
                    # A replay changes nothing and preserves the summary.
                    state, now = afk.transition(self.store, now=self.now, source=source, **back)
                    self.assertFalse(state['active'])
                    self.assertEqual(self.summary(), before)
                    state, now = afk.transition(self.store, now=self.now)
                    self.assertEqual(afk.format_status_line(state, now), 'AFK mode: off')
                    if source == 'telegram':                                          # an older start message stays ignored
                        afk.transition(self.store, now=self.now, source=source, event=(499, int(self.now)), words='AFK mode')
                        self.assertEqual(self.summary(), before)
                    self.now += 5
                    self.start()
                    self.assertTrue(afk.transition(self.store, now=self.now)[0]['active'])
                    self.assertIsNone(self.summary())

    def test_an_expired_card_that_was_asked_again_is_listed_once(self):
        for saved in (False, True):
            with self.subTest(saved=saved):
                self.ask('again-' + str(saved), ['Go', 'Wait'], ('progress', 'hold'), expires_in_s=3600)
                self.start()
                self.now += 3700
                if saved:
                    self.requests.expire()
                row = self.card(self.ask('again-' + str(saved), ['Go', 'Wait'], ('progress', 'hold'), revision='2'))
                self.now += oq.POD_AFK_DELAY
                self.service.deliver(self.requests.apply_afk(row['id'], epoch=1)['id'])
                afk.transition(self.store, now=self.now, source='switch')
                text = self.summary()
                self.assertIn('Applied for you (1)', text)
                self.assertIn('Waiting for you (0)', text)
                self.requests.retire(row['id'], 'closed')
                self.now += 60

    def test_the_next_night_gives_true_reasons_for_cards_left_open(self):
        pod = self.card(self.ask('claimed-before', ['One more round', 'Park'], ('progress', 'park'), pod=self.pod()))
        self.start()
        self.now += oq.POD_AFK_DELAY
        with self.store.lock():
            window = afk.delegated_window_locked(self.store, clock=lambda: self.now)
        card = oq.pod_afk_card(self.requests.get(pod['id']), epoch=1, now=self.now)
        self.requests.update(pod['id'], lambda item: item.update(
            question='Claimed card', afk_delegated_window=window['id'], afk_claim={'card': card, 'window': window['id']},
            afk_recorded_at=self.now))
        unsure = self.ask('unsure', ['Go', 'Wait'], ('progress', 'hold'))
        self.now += oq.POD_AFK_DELAY
        self.requests.apply_afk(unsure['id'], epoch=1)
        self.requests.update(unsure['id'], lambda item: item.update(question='Unconfirmed card'))
        afk.transition(self.store, now=self.now, source='switch')
        self.assertIn('Applied for you (1)', self.summary())
        self.assertIn('has not confirmed it.', self.line(self.summary(), 'Unconfirmed card'))
        self.now += 60
        lone = self.ask('no-run', ['Go', 'Wait'], ('progress', 'hold'))
        self.requests.update(lone['id'], lambda item: (item.update(question='Card without a Run'), item['source'].pop('answer_run')))
        self.ask('untouched', ['Go', 'Wait'], ('progress', 'hold'))                   # Watch had no pass in time
        self.start()
        self.now += oq.POD_AFK_DELAY
        afk.transition(self.store, now=self.now, source='switch')
        text = self.summary()
        self.assertNotIn('Claimed card', text)                                         # Pod recorded it the night before
        for title, words in (('Unconfirmed card', 'the asking agent has not confirmed it'),
                             ('Card without a Run', 'not linked to a current Run'),
                             ('Which way', 'AFK mode ended before it could be applied.')):
            with self.subTest(title=title):
                self.assertIn(words, self.line(text, title))
        self.assertIn('Waiting for you (3)', text)

    def test_a_claimed_pod_card_is_applied_and_its_tap_still_reaches_the_coordinator(self):
        row = self.card(self.ask('pod-claimed', ['One more round', 'Park'], ('progress', 'park'), pod=self.pod()))
        self.start()
        self.now += oq.POD_AFK_DELAY
        with self.store.lock():
            window = afk.delegated_window_locked(self.store, clock=lambda: self.now)
        card = oq.pod_afk_card(self.requests.get(row['id']), epoch=1, now=self.now)
        self.requests.update(row['id'], lambda item: item.update(
            afk_delegated_window=window['id'], afk_claim={'card': card, 'window': window['id']}))
        afk.transition(self.store, now=self.now, source='switch')
        self.assertIn('Delegated: One more round. Undo: tap another option', self.line(self.summary(), 'Which way'))
        self.assertIn('Waiting for you (0)', self.summary())
        self.answer(self.requests.get(row['id']), option=1)
        self.assertEqual(self.service.deliver(row['id'])['state'], 'delivered')
        self.assertIn('Park', self.native.bodies[row['delivery']['retry_id']])

    def test_a_pod_card_leaves_the_open_list_only_once_pod_shows_its_answer(self):
        row = self.card(self.ask('pod-listed', ['One more round', 'Park'], ('progress', 'park'), pod=self.pod()))
        self.start()
        self.now += oq.POD_AFK_DELAY
        with self.store.lock():
            window = afk.delegated_window_locked(self.store, clock=lambda: self.now)
        self.requests.select_pod_afk(row['id'], revision=row['revision'], window_id=window['id'], selector='term_lead',
                                     epoch=1, check=lambda card: None)
        self.assertEqual(self.listed(row), (True, True))                              # selected
        card = oq.pod_afk_card(self.requests.get(row['id']), epoch=1, now=self.now)
        self.assertIsNotNone(self.requests.claim_pod_afk(
            row['id'], project=card['project'], run=card['run'], claimant='term_other', objective=card['objective'],
            action=card['kind'], scope=None, failed_reviews=card['failed_reviews'], epoch=1, check=lambda: None))
        self.assertEqual(self.listed(row), (True, True))                              # claimed, but Pod may have failed to write it
        self.now += 60
        afk.transition(self.store, now=self.now, source='switch')
        self.assertIn('The asking agent has not confirmed it yet.', self.line(self.summary(), 'Which way'))
        self.requests.update(row['id'], lambda item: item.update(afk_recorded_at=self.now))
        self.assertEqual(self.listed(row), (False, False))
        self.assertIn('Applied for you (1)', self.summary())
        self.assertNotIn('has not confirmed', self.summary())
        self.now += 60
        self.touch(self.requests.get(row['id']), 'typed', 900)                        # j3w1 asks: it waits again
        self.assertEqual(self.listed(row), (True, True))

    def test_a_question_before_watch_sees_pods_record_keeps_the_card_listed(self):
        self.start()
        for number, how in enumerate((None, 'typed', 'button', 'options')):
            with self.subTest(how=how):
                row = self.card(self.ask('early-' + str(how), ['One more round', 'Park'], ('progress', 'park'), pod=self.pod()))
                self.now += oq.POD_AFK_DELAY
                with self.store.lock():
                    window = afk.delegated_window_locked(self.store, clock=lambda: self.now)
                self.requests.select_pod_afk(row['id'], revision=row['revision'], window_id=window['id'],
                                             selector='term_lead', epoch=1, check=lambda card: None)
                card = oq.pod_afk_card(self.requests.get(row['id']), epoch=1, now=self.now)

                def claim():
                    return self.requests.claim_pod_afk(
                        row['id'], project=card['project'], run=card['run'], claimant='term_other', objective=card['objective'],
                        action=card['kind'], scope=None, failed_reviews=card['failed_reviews'], epoch=1, check=lambda: None)

                self.assertIsNotNone(claim())
                self.now += 60
                self.assertIsNotNone(claim())                                         # an exact retry changes nothing
                if how:
                    asked = self.touch(self.requests.get(row['id']), how, 1000 * number + 200)
                    if how == 'options':
                        fixed = {'nonce': row['card']['nonce'], 'message_id': 10, 'owner': owner_fixtures.OWNER}
                        self.requests.other_options_delivery(row['id'], tap_update_id=1000 * number + 210, **fixed)
                    elif how == 'button':
                        self.service.deliver(asked['id'])
                self.now += 300
                self.requests.update(row['id'], lambda item: item.update(afk_recorded_at=self.now))
                self.assertEqual(self.listed(row), (bool(how), bool(how)))

    def test_selected_review_card_cannot_be_restarred_by_appending_options(self):
        row = self.card(self.ask('selected', ['One more round', 'Park'], ('progress', 'park'), pod=self.pod()))
        self.start()
        self.now += oq.POD_AFK_DELAY
        with self.store.lock():
            window = afk.delegated_window_locked(self.store, clock=lambda: self.now)
        self.assertIsNotNone(self.requests.select_pod_afk(
            row['id'], revision=row['revision'], window_id=window['id'], selector='term_lead',
            epoch=1, check=lambda item: None))
        self.touch(row, 'options', 200)
        notice = self.requests.other_options_delivery(row['id'], nonce=row['card']['nonce'], message_id=10,
                                                      owner=owner_fixtures.OWNER, tap_update_id=210)
        self.assertIn('new --revision', notice['answer'])
        self.assertNotIn('--append-options', notice['answer'])
        with self.assertRaisesRegex(oq.Refused, 'selection'):
            self.requests.append_options(
                thread=row['thread'], source=row['source'], reference=row['reference'], question=row['question'],
                options=['New A', 'New B'], recommend=0, tap_update_id=210, revision=row['revision'], epoch=1)
        self.assertEqual(self.requests.get(row['id'])['options'], row['options'])

    def test_new_options_after_afk_answered_need_j3w1_again(self):
        from om_telegram_relay import Relay

        row, child = self.applied('new-options')
        self.assertEqual(self.service.deliver(child['id'])['state'], 'delivered')
        self.assertIn('Answered by AFK', Relay._owner_text(self.requests.get(row['id'])).splitlines()[0])
        self.now += 60
        self.touch(row, 'options', 200)
        self.requests.other_options_delivery(row['id'], nonce=row['card']['nonce'], message_id=10,
                                             owner=owner_fixtures.OWNER, tap_update_id=210)
        row = self.requests.get(row['id'])
        row = self.requests.append_options(
            thread=row['thread'], source=row['source'], reference='new-options', question=row['question'],
            options=['New A', 'New B'], recommend=0, tap_update_id=210, revision=row['revision'], epoch=1)
        self.assertIsNone(row['card']['other_options'].get('pending'))
        self.assertIn('Needs you', Relay._owner_text(row).splitlines()[0])
        self.assertEqual(self.listed(row), (True, True))

    def test_the_summary_passes_the_relay_wording_check(self):
        for index, title in enumerate(('Should #686 (Stop fails safe) wait?', 'x' * 80 + ' #1292 (AFK mode, part 2) next?',
                                       'Ask the CE lead?', '\n<b> & more')):
            row = self.ask('wording-' + str(index), ['Go', 'Wait'], None)
            self.requests.update(row['id'], lambda item: item.update(question=title))
        self.start()
        afk.transition(self.store, now=self.now + 1, source='switch')
        self.now += 1
        text = self.summary()
        from om_telegram_relay import Relay
        Relay._check_notice_wording(text)
        self.assertIn('&lt;b&gt; &amp; more', text)

    def test_the_ended_window_stays_open_past_0900_and_restart_and_reads_legacy_backstop(self):
        self.now = china(0, 45)
        self.start()
        started = self.now
        with self.store.lock():
            ident = afk.delegated_window_locked(self.store, clock=lambda: self.now)['id']

        def ended():
            with self.store.lock():
                return afk.ended_window_locked(self.store, clock=lambda: self.now)

        for later in (china(8, 59), china(9), china(10), china(12, day=21)):
            self.now = later
            self.assertIsNone(ended())
        with (mock.patch.object(st, 'boot_id', return_value='22222222-2222-4222-8222-222222222222'),
              mock.patch.object(st, 'boottime_ns', return_value=int(30 * 1e9))):
            self.assertIsNone(ended())
            afk.transition(self.store, now=self.now, source='switch')
            self.assertEqual(ended(), {'id': ident, 'started_at': started, 'ended_at': self.now, 'end_reason': 'switch'})
        self.now += 86400
        self.assertIsNone(ended())
        # Old pre-upgrade records with backstop_0900 remain readable.
        legacy = {'v': 1, 'boot_id': '11111111-1111-4111-8111-111111111111', 'started_at': started,
                  'started_ticks': 1000, 'source': 'switch', 'words': 'going to sleep',
                  'ended_at': china(9), 'end_reason': 'backstop_0900'}
        st.write_atomic(afk.afk_path(self.store), st.canonical(legacy) + b'\n')
        self.now = china(10)
        state, _ = afk.transition(self.store, now=self.now)
        self.assertFalse(state['active'])
        self.assertFalse(state['unclear'])
        self.assertEqual(state['end_reason'], 'backstop_0900')
        self.assertIn('00:45 to 09:00, ended.', self.summary())
        self.assertNotIn('ended at 09:00', self.summary())
        for broken in (b'[]', b'{"v":1}', b'{', b'{"v":1,"boot_id":"x","started_ticks":"y"}'):
            afk.afk_path(self.store).write_bytes(broken)
            self.assertIsNone(ended())

    def test_pod_cards_use_the_best_typed_progress_step(self):
        fix, known = 'Fix this one point and ship', 'Ship with a known limit'
        cases = (
            ('round', [('One more round', 'progress'), ('Park', 'park')], 0, (), ('one-more-round', 'One more round')),
            ('park', [('One more round', 'progress'), ('Park', 'park')], 1, (), ('one-more-round', 'One more round')),
            ('only-park', [('Park', 'park'), ('Wait', 'hold')], 0, (), None),
            ('fix', [(fix, 'progress'), ('Park', 'park')], 0, (), ('one-more-round', fix)),
            ('known-limit', [(known, 'owner'), ('One more round', 'progress')], 0, (), None),
            ('integrity-round', [('One more round', 'progress'), ('Park', 'park')], 0, ('data-integrity',),
             ('one-more-round', 'One more round')),
            ('integrity-split', [('Split and retry', 'progress'), ('Park', 'park')], 0, ('data-integrity',),
             ('split', 'Split and retry')),
            ('integrity-fix', [(fix, 'progress'), ('Park', 'park')], 0, ('data-integrity',), None),
            *((flag + '-alone', [('One more round', 'progress'), ('Park', 'park')], 0, (flag,), None)
              for flag in sorted(oq.POD_AFK_EXCLUSIONS - {'data-integrity'})),
            *((flag, [('One more round', 'progress'), ('Park', 'park')], 0, ('data-integrity', flag), None)
              for flag in sorted(oq.POD_AFK_EXCLUSIONS - {'data-integrity'})),
        )
        rows = {name: self.ask(name, [option for option, _ in choices], [kind for _, kind in choices],
                               recommend=recommend, excluded=excluded, pod=self.pod(excluded=excluded))
                for name, choices, recommend, excluded, _ in cases}
        self.now += oq.POD_AFK_DELAY
        for name, *_, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(self.pod_kind(rows[name]), expected)

    def test_scope_cards_need_typed_options(self):
        scope = self.pod(kind='scope')
        options = ['Keep the existing interface.', 'Leave this with j3w1.']
        typed = self.ask('scope-typed', options, ('progress', 'hold'), pod=scope)
        fallback = self.ask('scope-hold', options, ('progress', 'hold'), recommend=1, pod=scope)
        waits = self.ask('scope-waits', options, ('hold', 'park'), pod=scope)
        untyped = self.ask('scope-untyped', options, None, pod=scope)
        marked = self.ask('scope-marked', options, ('progress', 'hold'), excluded=('data-integrity',),
                          pod=self.pod(kind='scope', excluded=('data-integrity',)))
        self.now += oq.POD_AFK_DELAY
        for row in (typed, fallback):
            self.assertEqual(self.pod_kind(row), ('scope', options[0]))
        for row in (waits, untyped, marked):
            self.assertIsNone(self.pod_kind(row))

    def test_active_afk_refuses_a_new_untyped_card_and_names_the_fix(self):
        def untyped(reference, **kw):
            return self.requests.create(
                thread=dict(owner_fixtures.THREAD, project='fixture', route='standalone'),
                source={'kind': 'orca', 'supplied': owner_fixtures.ATTRIBUTION, 'observed': owner_fixtures.SENDER},
                reference=reference, question='<b>Choose a way</b>\n\n<b>TL;DR</b> Which way should this go?',
                options=['Go', 'Wait'], recommend=0, epoch=1, use_html=True, _answer_run=lambda: 'run_asker', **kw)
        before = untyped('before')
        self.start()
        self.assertEqual(untyped('before')['id'], before['id'])                      # an exact retry still reads back
        with self.assertRaisesRegex(oq.Refused, r'fix: .*--option-types .*--afk-exclusions'):
            untyped('during')
        self.assertIsNotNone(untyped('typed', _afk={'types': ['progress', 'hold'], 'excluded': []}))

    def test_malformed_terms_are_refused_and_a_pre_upgrade_card_replays(self):
        for types, excluded in ((('progress',), ()), (('progress', 'later'), ()), (('progress', 'hold'), ('other',))):
            with self.subTest(types=types, excluded=excluded), self.assertRaises(oq.Refused):
                self.ask('malformed', ['Go', 'Wait'], types, excluded=excluded)
        options = ['One more round', 'Park']
        unbound = {key: value for key, value in self.pod().items() if key != 'failed_reviews'}
        for name, pod in (('bound', self.pod()), ('unbound', unbound)):
            with self.subTest(name=name):
                old = self.ask(name, options, None, pod=pod)
                self.assertEqual('pod_card' in old, name == 'bound')
                self.assertEqual(self.ask(name, options, ('progress', 'park'), pod=pod)['id'], old['id'])
        split = ['Split and retry', 'Park']
        legacy = self.ask('legacy', split, None, pod=unbound)                          # a still older row
        binding = oq._legacy_pod_card_binding(unbound, split, 0)
        self.assertIsNotNone(binding)
        legacy.update(pod_card=binding, content=st.digest({
            'question': legacy['question'], 'options': split, 'recommend': 0, 'pod_card': binding}))
        with self.store.lock():
            self.requests._save(legacy)
        self.assertEqual(self.ask('legacy', split, None, pod=unbound), legacy)
        self.assertEqual(self.ask('legacy', split, ('progress', 'park'), pod=unbound)['id'], legacy['id'])


class TelegramAfkTests(relay_fixtures.RelayCase):
    real_afk_observations = True

    def setUp(self):
        super().setUp()
        self.clock.advance(china(1) - self.clock())
        self.store = st.Store(self.base / 'admin', self.base / 'instance')
        self.store.root.mkdir()
        self.enterContext(mock.patch.object(st, 'boot_id', return_value='11111111-1111-4111-8111-111111111111'))
        self.enterContext(mock.patch.object(st, 'boottime_ns', side_effect=lambda: int((self.clock() - china(0)) * 1e9)))
        broker = oq.Service(FakeAdmin(self.store, self.clock), ingress_reader=lambda: [])
        other = self.admission.reply
        self.admit_afk = True

        def admit(req):
            if req['op'] != 'owner.afk.observe':
                return other(req)
            if not self.admit_afk:
                return {'ok': False}
            return broker.internal(req, {'kind': 'relay'}, FakePeer())

        self.admission.reply = admit

    def read(self):
        return afk.transition(self.store, now=self.clock)[0]

    def send(self, words):
        self.fake.message(relay_fixtures.OWNER, words)
        self.relay.poll_once()

    def restart(self):
        self.relay.stop()
        self.relay = self.make_relay()

    def test_only_verified_explicit_return_ends_telegram_afk(self):
        self.send('AFK mode')
        self.assertTrue(self.read()['active'])
        self.assertEqual(self.read()['source'], 'telegram')
        self.fake.message(relay_fixtures.STRANGER, "I'm back")
        self.fake.forwarded(relay_fixtures.OWNER, 'good night')
        self.fake.message(relay_fixtures.OWNER, 'AFK mode', kind='edited_message')
        self.relay.poll_once()
        self.assertTrue(self.read()['active'])
        self.send('What is waiting?')
        self.assertTrue(self.read()['active'])
        self.send("I'm back?")
        self.assertTrue(self.read()['active'])
        self.send("I'm back")
        self.assertFalse(self.read()['active'])

    def test_admission_outage_replays_return_after_relay_restart(self):
        self.send('AFK mode')
        self.admit_afk = False
        self.fake.message(relay_fixtures.OWNER, "I'm back")
        self.relay.poll_once()
        self.assertTrue(self.read()['active'])
        self.restart()
        self.admit_afk = True
        self.relay.poll_once()
        self.assertFalse(self.read()['active'])

    def test_failed_custody_write_keeps_update_for_retry(self):
        self.send('AFK mode')
        self.fake.message(relay_fixtures.OWNER, "I'm back")
        save = self.relay.store.save

        def fail_one(name, data, **kwargs):
            if name == 'pending.json':
                raise OSError('synthetic disk error')
            return save(name, data, **kwargs)

        with mock.patch.object(self.relay.store, 'save', side_effect=fail_one):
            with self.assertRaises(OSError):
                self.relay.poll_once()
        self.assertTrue(self.read()['active'])
        self.relay.poll_once()
        self.assertFalse(self.read()['active'])

    def test_legacy_retained_message_is_not_a_new_afk_start(self):
        with mock.patch.object(self.relay, '_queue_afk'):
            self.send('AFK mode')
        self.assertFalse(self.read()['active'])
        self.restart()
        self.relay.poll_once()
        self.assertFalse(self.read()['active'])

    def password_card(self):
        reply = self.relay.control_request({
            'v': 1, 'op': 'input.request', 'request_id': 'op-00000000000a', 'field_label': 'password',
            'account_label': 'Fixture account', 'service_label': 'Fixture service', 'expires_in_s': 60})
        self.assertTrue(reply['ok'])
        return self.fake.messages[(relay_fixtures.OWNER, reply['message_id'])]

    def test_even_verified_live_card_taps_leave_afk_active(self):
        self.send('AFK mode')
        expired = self.password_card()
        self.clock.advance(61)
        expired_data = expired['reply_markup']['inline_keyboard'][0][0]['callback_data']
        self.fake.callback(relay_fixtures.OWNER, expired, expired_data)
        self.relay.poll_once()
        self.assertTrue(self.read()['active'])
        reply = self.relay.control_request({
            'v': 1, 'op': 'input.request', 'request_id': 'op-00000000000b', 'field_label': 'password',
            'account_label': 'Fixture account', 'service_label': 'Fixture service', 'expires_in_s': 60})
        self.assertTrue(reply['ok'])
        live = self.fake.messages[(relay_fixtures.OWNER, reply['message_id'])]
        live_data = live['reply_markup']['inline_keyboard'][0][0]['callback_data']
        self.fake.callback(relay_fixtures.STRANGER, live, live_data)
        self.relay.poll_once()
        self.assertTrue(self.read()['active'])
        self.fake.callback(relay_fixtures.OWNER, live, live_data)
        self.relay.poll_once()
        self.assertTrue(self.read()['active'])

    def test_protected_return_shaped_reply_keeps_afk_active_across_interruption(self):
        self.send('AFK mode')
        card = self.password_card()
        self.fake.reply(relay_fixtures.OWNER, "I'm back", card)
        intercept = self.relay.intercept

        def interrupt_after_protection(*args, **kwargs):
            if intercept(*args, **kwargs):
                raise SystemExit()
            return False

        with mock.patch.object(self.relay, 'intercept', side_effect=interrupt_after_protection):
            with self.assertRaises(SystemExit):
                self.relay.poll_once()
        self.assertNotIn("I'm back", (self.state / 'pending.json').read_text())
        self.restart()
        self.relay.poll_once()
        self.assertTrue(self.read()['active'])

    def test_unclassified_start_replays_from_telegram_after_interruption(self):
        self.fake.message(relay_fixtures.OWNER, 'AFK mode')
        with mock.patch.object(self.relay, 'intercept', side_effect=SystemExit()):
            with self.assertRaises(SystemExit):
                self.relay.poll_once()
        self.assertNotIn('AFK mode', (self.state / 'pending.json').read_text())
        self.restart()
        self.relay.poll_once()
        self.relay.poll_once()  # Drain the observation that classification completed on replay.
        self.assertTrue(self.read()['active'])

    def test_empty_poll_retires_expired_unclassified_update_across_restart(self):
        lost = self.fake.message(relay_fixtures.OWNER, 'AFK mode')['update_id']
        with mock.patch.object(self.relay, 'intercept', side_effect=SystemExit()):
            with self.assertRaises(SystemExit):
                self.relay.poll_once()
        self.clock.advance(24 * 3600 + 1)
        self.restart()
        self.assertEqual(self.relay.poll_once(), 0)
        self.restart()
        pending = self.relay._custody_meta.get('afk_pending', {})
        self.assertFalse(pending.get(str(lost), {}).get('classify'))
        self.assertFalse(self.read()['active'])

    def test_poll_past_expired_unclassified_update_allows_later_return(self):
        lost = self.fake.message(relay_fixtures.OWNER, 'AFK mode')['update_id']
        with mock.patch.object(self.relay, 'intercept', side_effect=SystemExit()):
            with self.assertRaises(SystemExit):
                self.relay.poll_once()
        self.clock.advance(24 * 3600 + 1)
        afk.transition(self.store, now=self.clock, source='switch', words='AFK mode')
        self.clock.advance(2)
        self.restart()
        self.send("I'm back")
        self.relay.poll_once()
        self.assertFalse(self.read()['active'])
        self.assertGreater(self.fake.called('getUpdates')[-1].fields['offset'], lost)

    def test_repeat_start_keeps_the_original_interval(self):
        self.send('AFK mode')
        started = self.read()['started_at']
        self.clock.advance(2)
        self.send('AFK mode on')
        self.assertTrue(self.read()['active'])
        self.assertEqual(self.read()['started_at'], started)
        self.assertEqual(self.read()['words'], 'AFK mode')

    def test_explicit_return_before_start_in_same_batch_follows_telegram_order(self):
        self.send('AFK mode')
        self.clock.advance(2)
        self.fake.message(relay_fixtures.OWNER, "I'm back")
        self.fake.message(relay_fixtures.OWNER, 'AFK mode on')
        self.relay.poll_once()
        self.assertTrue(self.read()['active'])
        self.assertEqual(self.read()['words'], 'AFK mode on')

    def test_telegram_start_and_stop_phrases_and_near_miss_sentences(self):
        starts = ('afk mode', 'AFK mode', 'AFK MODE', '  afk mode!  ', 'afk mode.',
                  'afk mode on', 'AFK Mode ON', 'afk mode on.', 'afk mode on!')
        stops = ('im back', 'IM BACK', "i'm back", "I'm back!", 'i’m back', 'I’m back.',
                 'afk mode off', 'AFK MODE OFF', 'afk off', 'AFK off!')
        near_misses = (
            'going to sleep', 'good night', 'goodnight', 'gnite', 'AFK', 'afk', 'afk on',
            'back', 'i am back', 'enable afk mode', 'turn on afk mode', 'turn off afk mode',
            'disable afk mode', 'afk mode?', 'afk mode on?', "i'm back?", 'i’m back?', 'afk off?',
            'afk mode!!', 'afk mode..', "i'm back!!", 'afk off..',
            'if i enable afk mode ...?', 'what happens if I turn on afk mode?',
            'is afk mode on right now?', 'let us discuss afk mode tomorrow',
            "when i'm back we should ship", "don't turn afk mode off", 'please explain afk off',
        )
        for text in near_misses:
            with self.subTest(when='off', text=text):
                self.clock.advance(2)
                self.send(text)
                self.assertFalse(self.read()['active'])
        for start, stop in zip(starts, stops):
            with self.subTest(start=start, stop=stop):
                self.clock.advance(2)
                self.send(start)
                self.assertTrue(self.read()['active'])
                self.clock.advance(2)
                self.send(stop)
                self.assertFalse(self.read()['active'])
        # Check remaining stop phrase(s) and verify near-miss sentences never turn active AFK off.
        for stop in stops[len(starts):]:
            with self.subTest(extra_stop=stop):
                self.clock.advance(2)
                self.send('AFK mode')
                self.assertTrue(self.read()['active'])
                self.clock.advance(2)
                self.send(stop)
                self.assertFalse(self.read()['active'])
        self.clock.advance(2)
        self.send('AFK mode')
        self.assertTrue(self.read()['active'])
        for text in near_misses:
            with self.subTest(when='on', text=text):
                self.clock.advance(2)
                self.send(text)
                self.assertTrue(self.read()['active'])
        self.clock.advance(2)
        self.send('im back')
        self.assertFalse(self.read()['active'])

    def test_retired_pre_upgrade_queued_phrases_drop_without_wedging_later_switches(self):
        # Regression for a1.1: retired phrases persisted in pending.json before upgrade must be dropped
        # by _drain_afk instead of being permanently refused by admission and blocking later AFK switches.
        base_uid = 4900
        for offset, retired in enumerate(('good night', 'going to sleep', 'AFK', 'back')):
            self.relay._queue_afk(base_uid + offset, int(self.clock()) + offset, words=retired)
        self.restart()
        self.assertEqual(len(self.relay._custody_meta.get('afk_pending', {})), 4)
        self.clock.advance(10)
        with mock.patch.object(self.relay, '_long_poll', 5):
            self.fake.forwarded(relay_fixtures.OWNER, 'AFK mode')
            self.send('AFK mode')
            self.assertTrue(self.read()['active'])
            self.assertEqual(self.relay._custody_meta.get('afk_pending', {}), {})
            self.assertEqual(self.fake.called('getUpdates')[-1].fields['timeout'], 5)
            self.clock.advance(2)
            self.fake.forwarded(relay_fixtures.OWNER, "I'm back")
            self.relay.poll_once()
            self.assertTrue(self.read()['active'])
            self.clock.advance(2)
            self.send("I'm back")
            self.assertFalse(self.read()['active'])
            self.assertEqual(self.relay._custody_meta.get('afk_pending', {}), {})

    def test_pre_upgrade_unclassified_retired_phrase_replayed_via_route_clears_and_unblocks(self):
        # Regression for a2.1: a pre-upgrade classify=True entry for a now-retired switch phrase
        # (replayed through _route so uid enters _ingress/_held instead of _handled) must clear
        # classify=True and never wedge later Telegram AFK switches or long polling.
        prior = self.fake.message(relay_fixtures.OWNER, 'good night')['update_id']
        self.relay._queue_afk(prior, int(self.clock()), classify=True)
        self.restart()
        self.assertTrue(self.relay._custody_meta['afk_pending'][str(prior)].get('classify'))
        self.clock.advance(5)
        with mock.patch.object(self.relay, '_long_poll', 5), \
                mock.patch.object(self.relay, '_default_director_text', return_value=False):
            # Force the replayed message down the _route path (records in _ingress/_held, not _handled).
            self.fake.message(relay_fixtures.OWNER, 'AFK mode')
            self.relay.poll_once()
            self.assertIn(prior, self.relay._ingress)
            self.assertNotIn(prior, self.relay._handled)
            self.assertTrue(self.read()['active'])
            self.assertEqual(self.relay._custody_meta.get('afk_pending', {}), {})
            # Next poll uses full long-poll timeout and advances offset past the replayed update.
            self.relay.poll_once()
            last_poll = self.fake.called('getUpdates')[-1].fields
            self.assertEqual(last_poll['timeout'], 5)
            self.assertGreater(last_poll['offset'], prior)
        # Also verify an entry whose uid is already in _ingress/_held on restart drains cleanly.
        self.clock.advance(2)
        held_uid = self.fake.message(relay_fixtures.OWNER, 'going to sleep')['update_id']
        with mock.patch.object(self.relay, '_default_director_text', return_value=False):
            self.relay.poll_once()
        self.assertIn(held_uid, self.relay._ingress)
        self.assertNotIn(held_uid, self.relay._handled)
        self.relay._queue_afk(held_uid, int(self.clock()), classify=True)
        self.restart()
        self.clock.advance(2)
        self.send("I'm back")
        self.assertFalse(self.read()['active'])
        self.assertEqual(self.relay._custody_meta.get('afk_pending', {}), {})

    def test_inflight_recovery_keeps_long_polling_and_advances_the_offset(self):
        with (mock.patch.object(self.relay, '_long_poll', 5),
              mock.patch.object(self.relay, '_spawn') as spawn):
            self.fake.command(relay_fixtures.OWNER, '/os_recover')
            self.relay.poll_once()
            self.assertTrue(spawn.called)
            observed = self.relay._max_seen
            self.assertEqual(self.relay._recover_inflight, {observed})
            self.relay.poll_once()
        poll = self.fake.called('getUpdates')[-1].fields
        self.assertEqual(poll['timeout'], 5)
        self.assertEqual(poll['offset'], observed + 1)

    def _afk_prompt_sends(self):
        return [
            call for call in self.fake.called('sendMessage')
            if any(
                button.get('text') == 'Switch AFK mode on'
                for row in (call.fields.get('reply_markup') or {}).get('inline_keyboard', ())
                for button in row
            )
        ]

    def test_single_word_afk_prompts_with_button_and_owner_tap_starts_afk(self):
        for word in ('afk', 'AFK', 'Afk', '  afk  ', '\nAFK\n'):
            with self.subTest(word=word):
                before = len(self._afk_prompt_sends())
                self.clock.advance(2)
                with mock.patch.object(self.relay, '_route') as route:
                    uid = self.fake.message(relay_fixtures.OWNER, word)['update_id']
                    self.relay.poll_once()
                route.assert_not_called()
                self.assertIn(uid, self.relay._handled)
                self.assertNotIn(uid, self.relay._ingress)
                self.assertFalse(self.read()['active'])
                prompts = self._afk_prompt_sends()
                self.assertEqual(len(prompts), before + 1)
                keyboard = prompts[-1].fields['reply_markup']['inline_keyboard']
                self.assertEqual(keyboard, [[{'text': 'Switch AFK mode on', 'callback_data': 'ce2:afk:on'}]])
        last_prompt_id = max(mid for chat, mid in self.fake.messages if chat == relay_fixtures.OWNER)
        prompt_msg = self.fake.messages[(relay_fixtures.OWNER, last_prompt_id)]
        self.clock.advance(2)
        self.fake.callback(relay_fixtures.OWNER, prompt_msg, 'ce2:afk:on')
        self.relay.poll_once()
        self.assertTrue(self.read()['active'])
        self.assertEqual(self.read()['source'], 'telegram')
        edits = self.fake.called('editMessageText')
        self.assertTrue(edits)
        self.assertEqual(edits[-1].fields['message_id'], last_prompt_id)
        self.assertEqual(edits[-1].fields['reply_markup'], {'inline_keyboard': []})

    def test_longer_messages_containing_afk_do_not_prompt_or_start_afk(self):
        for text in ('going afk', 'afk now', 'i am afk', 'afk?', 'afk.', 'afk!', 'maybe afk later'):
            with self.subTest(text=text):
                self.clock.advance(2)
                self.send(text)
                self.assertFalse(self.read()['active'])
        self.assertEqual(self._afk_prompt_sends(), [])

    def test_only_verified_owner_can_prompt_or_start_afk_via_button(self):
        # Non-owner, forwarded and edited "afk" messages never prompt or start AFK.
        self.fake.message(relay_fixtures.STRANGER, 'afk')
        self.fake.forwarded(relay_fixtures.OWNER, 'afk')
        self.fake.message(relay_fixtures.OWNER, 'afk', kind='edited_message')
        self.relay.poll_once()
        self.assertEqual(self._afk_prompt_sends(), [])
        self.assertFalse(self.read()['active'])
        # Protected-input reply with "afk" stays protected and never sends an AFK button.
        card = self.password_card()
        self.fake.reply(relay_fixtures.OWNER, 'afk', card)
        self.relay.poll_once()
        self.assertEqual(self._afk_prompt_sends(), [])
        self.assertFalse(self.read()['active'])
        # Owner gets a real prompt message; unverified or forged callbacks cannot start AFK.
        self.clock.advance(2)
        self.send('afk')
        self.assertEqual(len(self._afk_prompt_sends()), 1)
        prompt_id = max(mid for chat, mid in self.fake.messages if chat == relay_fixtures.OWNER)
        prompt_msg = self.fake.messages[(relay_fixtures.OWNER, prompt_id)]
        wrong_chat = {**prompt_msg, 'chat': {'id': relay_fixtures.STRANGER, 'type': 'private'}}
        wrong_sender = {**prompt_msg, 'from': {'id': relay_fixtures.STRANGER, 'is_bot': True}}
        forwarded_msg = {**prompt_msg, 'forward_date': int(self.clock())}
        for label, actor, msg, data, extra in (
            ('stranger', relay_fixtures.STRANGER, prompt_msg, 'ce2:afk:on', {}),
            ('wrong_chat', relay_fixtures.OWNER, wrong_chat, 'ce2:afk:on', {}),
            ('wrong_sender', relay_fixtures.OWNER, wrong_sender, 'ce2:afk:on', {}),
            ('forwarded', relay_fixtures.OWNER, forwarded_msg, 'ce2:afk:on', {}),
            ('inline', relay_fixtures.OWNER, prompt_msg, 'ce2:afk:on', {'inline_message_id': 'im-1'}),
            ('wrong_action', relay_fixtures.OWNER, prompt_msg, 'ce2:afk:off', {}),
        ):
            with self.subTest(case=label):
                self.clock.advance(2)
                self.fake.callback(actor, msg, data, **extra)
                self.relay.poll_once()
                self.assertFalse(self.read()['active'])
        # Verified owner tapping the real button switches AFK mode on.
        self.clock.advance(2)
        self.fake.callback(relay_fixtures.OWNER, prompt_msg, 'ce2:afk:on')
        self.relay.poll_once()
        self.assertTrue(self.read()['active'])


if __name__ == '__main__':
    unittest.main()
